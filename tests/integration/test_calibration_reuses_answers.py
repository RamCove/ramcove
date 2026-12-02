"""A new champion's calibration reuses the answers it gave in its own evaluation.

Its evaluation answered this period's 4,000 offline questions with the same artifact, the same answer seed and
the same profile, so asking them again in its calibration (about an hour and a half on the GPU) measures
nothing new. The evaluation keeps them privately; the calibration asks only the 200 screening questions.
"""

from __future__ import annotations

import json

import pytest
from ramcove_api.services import public, queue, settlement
from ramcove_api.services.queue import current_champion
from ramcove_api.store.db import now, tx
from ramcove_api.store.schema import jobs, reports, submissions, workers
from ramcove_evaluator.bank import build_bank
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


def _evaluate_and_crown(ctx) -> tuple[str, dict]:
    """One evaluation on w-op-1 that wins and is approved in review. Its calibration is the next job on that
    worker."""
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
        full = conn.execute(
            select(jobs.c.result).where(
                jobs.c.submission_id == sid, jobs.c.stage == "full", jobs.c.status == "done"
            )
        ).scalar()
        row = conn.execute(select(submissions).where(submissions.c.id == sid)).first()
        p = ctx.profile(conn, row.profile_id)
        champ = current_champion(conn, row.profile_id)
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
    return sid, full


def test_an_evaluation_keeps_its_own_answers_privately(ctx):
    sid, full = _evaluate_and_crown(ctx)
    own = full["candidate_answers"]
    assert own["bank_id"] == full["seed_manifest"]["bank_id"] and own["offline"]
    with tx(ctx.engine) as conn:
        public_bodies = [
            r.public_body
            for r in conn.execute(
                select(reports).where(reports.c.submission_id == sid, reports.c.kind == "full")
            )
        ]
    assert public_bodies and all("candidate_answers" not in b for b in public_bodies)


def test_another_workers_calibration_of_the_new_champion_reuses_its_own_answers(ctx):
    """The worker that judged the winner needs no calibration (test_winning_score_is_final); another worker
    measures its baselines, and asks only the screening questions."""
    _, full = _evaluate_and_crown(ctx)
    own = full["candidate_answers"]
    p = profile(ctx)
    bring_workers_online(ctx, ("w-op-2",))
    payload = queue.lease_next(ctx, "w-op-2")
    assert payload["stage"] == "calibration"
    assert payload["known_answers"] == {"bank_id": own["bank_id"], "offline": own["offline"]}

    seen: list[dict] = []

    def report(event: dict) -> None:
        seen.append(event)
        queue.progress(ctx, "w-op-2", payload["job_id"], event)
        if event["step"] == "short_request":
            # step 4 now asks only the screening questions, and the time left says so
            row = next(r for r in public.dashboard(ctx)["running"] if r.get("kind") == "calibration")
            step4 = row["current_stage"]["timeline"]["plan"][3]
            assert "reused from its own evaluation" in step4["what"]

    result = execute(payload, provider(), p, lambda sha: artifact_bytes(ctx, sha), report)
    assert result["answers_reused"] is True
    assert result["answers"]["offline"] == own["offline"]
    asked = [e for e in seen if e["step"] == "champion_answers"]
    screening = p.question_bank.screening_long + p.question_bank.screening_general
    assert asked and {e["total"] for e in asked} == {screening}  # 200, not 4,200
    queue.complete(ctx, "w-op-2", payload["job_id"], json.loads(json.dumps(result, default=list)))
    with tx(ctx.engine) as conn:
        cal = conn.execute(select(workers.c.readiness).where(workers.c.id == "w-op-2")).scalar()[
            "calibration"
        ]
    assert cal["answers"]["offline"] == own["offline"]
    bank = build_bank(payload["bank"]["bank_id"], payload["bank"]["seed"], p.question_bank)
    assert cal["answers"]["bank_id"] == bank.bank_id and cal["answers"]["screening"]


def test_answers_from_another_bank_are_not_reused(ctx):
    sid, _ = _evaluate_and_crown(ctx)
    with tx(ctx.engine) as conn:
        job = conn.execute(
            select(jobs).where(jobs.c.submission_id == sid, jobs.c.stage == "full", jobs.c.status == "done")
        ).first()
        moved = {
            **job.result,
            "candidate_answers": {**job.result["candidate_answers"], "bank_id": "older-bank"},
        }
        conn.execute(update(jobs).where(jobs.c.id == job.id).values(result=moved))
    bring_workers_online(ctx, ("w-op-2",))
    payload = queue.lease_next(ctx, "w-op-2")
    assert payload["stage"] == "calibration" and "known_answers" not in payload
    result = execute(payload, provider(), profile(ctx), lambda sha: artifact_bytes(ctx, sha))
    assert result["answers_reused"] is False and result["answers"]["offline"]
