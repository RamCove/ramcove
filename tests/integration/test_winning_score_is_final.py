"""A champion change never triggers a calibration: a new champion keeps the score it won with, and carries its
baselines.

Its evaluation already compared it with the previous champion on the same worker under the same rules, and
its winner checks measured the baselines a calibration would (the tighter-budget score, the short-request
result, accuracy under load, its answers). The champion carries them and every worker of the profile takes
them. A champion whose winner checks never ran carries the baselines of the champion it was compared
against, the tighter-budget score scaled by the same gain. Only the tuned baseline is measured,
once, when the profile is set up.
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


def _v0_baselines(ctx) -> dict:
    with tx(ctx.engine) as conn:
        return conn.execute(select(champions.c.baselines).where(champions.c.version == 0)).scalar()


def test_a_winners_score_is_final_and_no_worker_calibrates_it(ctx):
    _, full, score = _crown(ctx)
    champ, w = _champion_and_worker(ctx)
    # published at once as measured, not as an estimate
    assert champ.capacity_milli_rps == score and champ.capacity_measured
    # the champion carries the winner's own baselines, and the worker that judged it holds them
    own = full["as_champion"]
    cal = w.readiness["calibration"]
    assert champ.baselines == cal
    assert w.calibrated_champion_version == champ.version
    assert cal["capacity_milli_rps"] == score and cal["flag"] == "winning_score"
    assert cal["tight_capacity_milli_rps"] == own["tight_capacity_milli_rps"] > 0
    assert cal["pctl"] == own["pctl"] and cal["under_load"] == own["under_load"]
    assert cal["answers"]["offline"] == full["candidate_answers"]["offline"] and cal["answers"]["screening"]
    # no calibration: the queue goes on at once
    nxt = queue.lease_next(ctx, "w-op-1")
    assert nxt is None or nxt["stage"] != "calibration"
    assert public.dashboard(ctx)["champion"]["capacity_milli_rps"] == score
    # a worker that comes online later takes the same baselines and is ready at once
    bring_workers_online(ctx, ("w-op-2",))
    nxt = queue.lease_next(ctx, "w-op-2")
    assert nxt is None or nxt["stage"] != "calibration"
    _, w2 = _champion_and_worker(ctx, "w-op-2")
    assert w2.calibrated_champion_version == champ.version and w2.readiness["calibration"] == champ.baselines


def test_a_champion_without_winner_checks_carries_the_previous_champions_baselines(ctx):
    sid, full, score = _crown(ctx, without_winner_checks=True)
    v0 = _v0_baselines(ctx)
    champ, w = _champion_and_worker(ctx)
    assert champ.capacity_milli_rps == score and champ.capacity_measured
    b = champ.baselines
    assert b["flag"] == "carried" and b["carried_from_version"] == 0
    assert b["capacity_milli_rps"] == score
    # the tighter-budget score moves with its gain; the rest is the previous champion's
    assert b["tight_capacity_milli_rps"] == int(
        v0["tight_capacity_milli_rps"] * score / v0["capacity_milli_rps"]
    )
    assert b["pctl"] == v0["pctl"] and b["under_load"] == v0["under_load"]
    # its answers are its own, from its screening and evaluation, never the previous champion's
    assert b["answers"]["offline"] == full["candidate_answers"]["offline"]
    # every worker holds them, and none calibrates
    assert w.calibrated_champion_version == champ.version and w.readiness["calibration"] == b
    bring_workers_online(ctx, ("w-op-2",))
    for wid in ("w-op-1", "w-op-2"):
        nxt = queue.lease_next(ctx, wid)
        assert nxt is None or nxt["stage"] != "calibration"
    with tx(ctx.engine) as conn:
        assert not conn.execute(
            select(jobs).where(jobs.c.stage == "calibration", jobs.c.champion_version == champ.version)
        ).first()


def test_only_the_baseline_is_measured_once_on_the_gpu_and_every_worker_takes_it(ctx):
    """Version 0 has no winning score: its score and baselines are measured once, when the profile is set up."""
    bring_workers_online(ctx, ("w-op-1",))
    payload = queue.lease_next(ctx, "w-op-1")
    assert payload["stage"] == "calibration" and "known_score_milli_rps" not in payload
    result = execute(payload, provider(), profile(ctx), lambda sha: artifact_bytes(ctx, sha))
    assert not result["score_known"] and result["capacity_milli_rps"] > 0
    queue.complete(ctx, "w-op-1", payload["job_id"], json.loads(json.dumps(result, default=list)))
    v0 = _v0_baselines(ctx)
    assert v0 and v0["capacity_milli_rps"] == result["capacity_milli_rps"]
    with tx(ctx.engine) as conn:
        row = conn.execute(select(champions).where(champions.c.version == 0)).first()
    assert row.submission_id is None
    bring_workers_online(ctx, ("w-op-2",))
    nxt = queue.lease_next(ctx, "w-op-2")
    assert nxt is None or nxt["stage"] != "calibration"
    _, w2 = _champion_and_worker(ctx, "w-op-2")
    assert w2.calibrated_champion_version == 0 and w2.readiness["calibration"] == v0


def test_a_challenge_after_a_champion_without_winner_checks_runs_against_the_carried_numbers(ctx):
    """The next challenger is measured in full on the GPU, and set against the champion's score and the
    numbers it carries; nothing on the champion's side is measured, and no calibration ever runs."""
    _, _, score = _crown(ctx, without_winner_checks=True)
    champ, _ = _champion_and_worker(ctx)
    carried = champ.baselines
    seen_winner_checks = False
    for variant in range(ATTEMPTS):
        sub = submit_fixture(
            ctx, "miner-bao", "native-paged-kv-kernel", parent_version=champ.version, variant=variant
        )
        sid = sub["submission_id"]
        admit_submission(ctx, sid, "miner-bao")
        drain(ctx, workers=("w-op-1",))
        with tx(ctx.engine) as conn:
            full = conn.execute(
                select(jobs).where(
                    jobs.c.submission_id == sid, jobs.c.stage == "full", jobs.c.status == "done"
                )
            ).first()
        assert full is not None, f"the evaluation did not finish: {state(ctx, sid).state}"
        assert full.champion_version == champ.version
        r = full.result
        # the challenger was measured; the champion's side is its published score
        assert r["readings"] and all(x["champion_milli_rps"] == score for x in r["readings"])
        if "memory_evidence" in r:
            seen_winner_checks = True
            me = r["memory_evidence"]
            assert (
                me["tight_capacity_milli_rps"]["champion_fixed_score"] == carried["tight_capacity_milli_rps"]
            )
            assert r["p_ctl"]["champion_attainment_bp"] == carried["pctl"]["attainment_bp"]
            assert r["p_ctl"]["rate_milli_rps"] == carried["pctl"]["rate_milli_rps"]
            break
    with tx(ctx.engine) as conn:
        assert not conn.execute(
            select(jobs).where(jobs.c.stage == "calibration", jobs.c.champion_version == champ.version)
        ).first()
    if not seen_winner_checks:
        pytest.skip(
            f"no challenger reached the winner checks in {ATTEMPTS} attempts; the simulation is noisy"
        )
