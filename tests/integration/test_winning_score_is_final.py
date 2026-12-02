"""A new champion's score is the score it won with: published when it is crowned and never measured again.

Its evaluation already compared it with the previous champion on the same worker under the same rules, and
its winner checks measured the baselines a calibration would (the tighter-budget score, the short-request
result, accuracy under load, its answers). The worker that judged it keeps them, so the queue goes on at once.
A champion whose winner checks never ran keeps its score too, and a calibration measures only its
baselines.
"""

from __future__ import annotations

import json

import pytest
from ramcove_api.services import public, queue, settlement
from ramcove_api.services.queue import current_champion
from ramcove_api.store.db import now, tx
from ramcove_api.store.schema import champions, jobs, submissions, workers
from ramcove_worker.runner import execute
from sqlalchemy import select, update

from .helpers import (
    ATTEMPTS,
    admit_submission,
    artifact_bytes,
    bring_workers_online,
    drain,
    make_ctx,
    profile,
    provider,
    state,
    submit_fixture,
)

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    return make_ctx(tmp_path)


def _crown(ctx, without_winner_checks: bool = False) -> tuple[str, dict, int]:
    """A winner judged on w-op-1, approved in review. Returns its id, its evaluation and its expected score."""
    bring_workers_online(ctx, ("w-op-1",))
    for variant in range(ATTEMPTS):
        sub = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator", variant=variant)
        sid = sub["submission_id"]
        admit_submission(ctx, sid, "miner-ada")
        drain(ctx, workers=("w-op-1",))
        if state(ctx, sid).state == "in_review":
            break
    else:
        pytest.skip(f"no winner in {ATTEMPTS} attempts; the simulated measurement is noisy")
    with tx(ctx.engine) as conn:
        job = conn.execute(
            select(jobs).where(jobs.c.submission_id == sid, jobs.c.stage == "full", jobs.c.status == "done")
        ).first()
        full = job.result
        if without_winner_checks:  # an evaluation whose winner checks recorded nothing
            stripped = {k: v for k, v in full.items() if k != "as_champion"}
            conn.execute(update(jobs).where(jobs.c.id == job.id).values(result=stripped))
        row = conn.execute(select(submissions).where(submissions.c.id == sid)).first()
        p = ctx.profile(conn, row.profile_id)
        champ = current_champion(conn, row.profile_id)
        score = int(champ.capacity_milli_rps * (1 + row.bound_gain_ppm / 1e6))
        queue.transition(
            conn,
            ctx,
            sid,
            "review_approve",
            ready_since=now(),
            bound_gain_ppm=row.bound_gain_ppm,
            compared_champion_version=champ.version,
            compared_rule_hash=p.rule_hash(),
        )
        fresh = conn.execute(select(submissions).where(submissions.c.id == sid)).first()
        assert settlement.promote(conn, ctx, p, fresh, champ.version)
    return sid, full, score


def _champion_and_worker(ctx, worker_id: str = "w-op-1"):
    with tx(ctx.engine) as conn:
        w = conn.execute(select(workers).where(workers.c.id == worker_id)).first()
        return current_champion(conn, w.profile_id), w


def test_a_winners_score_is_final_and_the_worker_that_judged_it_needs_no_calibration(ctx):
    _, full, score = _crown(ctx)
    champ, w = _champion_and_worker(ctx)
    # published at once as measured, not as an estimate
    assert champ.capacity_milli_rps == score and champ.capacity_measured
    # the judging worker keeps the winner's own baselines as the champion's
    own = full["as_champion"]
    cal = w.readiness["calibration"]
    assert w.calibrated_champion_version == champ.version
    assert cal["capacity_milli_rps"] == score and cal["flag"] == "winning_score"
    assert cal["tight_capacity_milli_rps"] == own["tight_capacity_milli_rps"] > 0
    assert cal["pctl"] == own["pctl"] and cal["under_load"] == own["under_load"]
    assert cal["answers"]["offline"] == full["candidate_answers"]["offline"] and cal["answers"]["screening"]
    # no calibration: the queue goes on at once
    nxt = queue.lease_next(ctx, "w-op-1")
    assert nxt is None or nxt["stage"] != "calibration"
    assert public.dashboard(ctx)["champion"]["capacity_milli_rps"] == score


def test_a_champion_without_winner_checks_keeps_its_score_and_measures_only_its_baselines(ctx):
    _, _, score = _crown(ctx, without_winner_checks=True)
    champ, w = _champion_and_worker(ctx)
    assert champ.capacity_milli_rps == score and champ.capacity_measured
    assert w.calibrated_champion_version != champ.version  # nothing to keep: its baselines are measured
    p = profile(ctx)
    payload = queue.lease_next(ctx, "w-op-1")
    assert payload["stage"] == "calibration" and payload["known_score_milli_rps"] == score

    seen: list[dict] = []

    def report(event: dict) -> None:
        seen.append(event)
        queue.progress(ctx, "w-op-1", payload["job_id"], event)
        if event["step"] == "short_request":
            row = next(r for r in public.dashboard(ctx)["running"] if r.get("kind") == "calibration")
            step1 = row["current_stage"]["timeline"]["plan"][0]
            assert step1["state"] == "done" and "final" in step1["what"]

    result = execute(payload, provider(), p, lambda sha: artifact_bytes(ctx, sha), report)
    assert not [e for e in seen if e["step"] == "champion_score"]  # the score is not searched again
    assert result["score_known"] and result["flag"] == "winning_score"
    assert result["capacity_milli_rps"] == score and result["tight_capacity_milli_rps"] > 0
    queue.complete(ctx, "w-op-1", payload["job_id"], json.loads(json.dumps(result, default=list)))
    champ, w = _champion_and_worker(ctx)
    assert champ.capacity_milli_rps == score  # the published score did not move
    assert w.calibrated_champion_version == champ.version
    assert w.readiness["calibration"]["capacity_milli_rps"] == score


def test_the_baseline_is_still_measured_once_on_the_gpu(ctx):
    """Version 0 has no winning score: its score is measured, a search confirmed by three fresh runs."""
    bring_workers_online(ctx, ("w-op-1",))
    payload = queue.lease_next(ctx, "w-op-1")
    assert payload["stage"] == "calibration" and "known_score_milli_rps" not in payload
    result = execute(payload, provider(), profile(ctx), lambda sha: artifact_bytes(ctx, sha))
    assert not result["score_known"] and result["capacity_milli_rps"] > 0
    with tx(ctx.engine) as conn:
        v0 = conn.execute(select(champions).where(champions.c.version == 0)).first()
    assert v0.submission_id is None
