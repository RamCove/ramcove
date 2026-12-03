"""What a running submission shows while it runs.

A stage can take hours on real hardware, so a worker says where it is and the public views repeat it.
It is display only: it never decides an outcome, and only the worker holding the lease may write it.
"""

from __future__ import annotations

import json

import pytest
from ramcove_api.services import public, queue
from ramcove_api.services.context import ServiceError
from ramcove_api.store.db import tx
from ramcove_api.store.schema import jobs
from ramcove_evaluator import pipeline
from ramcove_worker.runner import execute
from sqlalchemy import select

from .helpers import (
    admit_submission,
    artifact_bytes,
    bring_workers_online,
    make_ctx,
    profile,
    provider,
    submit_fixture,
)

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    return make_ctx(tmp_path)


def _lease_until(ctx, stage: str) -> dict:
    """Work through whatever the worker owes first (the champion's fixed score) until the wanted stage."""
    for _ in range(10):
        payload = queue.lease_next(ctx, "w-op-1")
        assert payload, "nothing to lease"
        if payload["stage"] == stage:
            return payload
        result = execute(payload, provider(), profile(ctx), lambda sha: artifact_bytes(ctx, sha))
        queue.complete(ctx, "w-op-1", payload["job_id"], json.loads(json.dumps(result, default=list)))
    raise AssertionError(f"no {stage} job appeared")


def test_a_running_stage_says_where_it_is(ctx):
    bring_workers_online(ctx)
    sub = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator")
    admit_submission(ctx, sub["submission_id"], "miner-ada")
    payload = _lease_until(ctx, "screen")

    seen = []

    def report(event: dict) -> None:
        seen.append(event)
        queue.progress(ctx, "w-op-1", payload["job_id"], event)

    result = execute(payload, provider(), profile(ctx), lambda sha: artifact_bytes(ctx, sha), report)
    assert [e["step"] for e in seen] == ["screen_questions"] * len(seen) and seen
    assert seen[-1]["done"] == seen[-1]["total"]

    # the dashboard and the queue say the same thing, in words
    row = next(i for i in public.dashboard(ctx)["items"] if i["submission_id"] == sub["submission_id"])
    assert row["current_stage"]["progress_label"] == (
        f"Screening: {seen[-1]['total']:,} of {seen[-1]['total']:,} smoke questions answered"
    )
    q = next(
        i
        for i in public.queue_page(ctx, kind="admitted")["items"]
        if i["submission_id"] == sub["submission_id"]
    )
    assert q["current_stage"]["progress_label"] == row["current_stage"]["progress_label"]
    queue.complete(ctx, "w-op-1", payload["job_id"], json.loads(json.dumps(result, default=list)))


def test_only_the_lease_holder_may_report_and_only_known_steps(ctx):
    bring_workers_online(ctx)
    sub = submit_fixture(ctx, "miner-ada", "kv8-conversation-retention")
    admit_submission(ctx, sub["submission_id"], "miner-ada")
    payload = _lease_until(ctx, "screen")
    with pytest.raises(ServiceError) as other:
        queue.progress(ctx, "w-op-2", payload["job_id"], {"step": "quality", "done": 1, "total": 4000})
    assert other.value.code == "not_lease_holder"
    with pytest.raises(ServiceError) as bad:
        queue.progress(ctx, "w-op-1", payload["job_id"], {"step": "whatever it likes"})
    assert bad.value.code == "bad_progress"
    # fields that are not part of the vocabulary are dropped rather than stored
    stored = queue.progress(
        ctx, "w-op-1", payload["job_id"], {"step": "quality", "done": 300, "total": 4000, "note": "<b>"}
    )
    started = stored["progress"].pop("step_started_at")  # stamped by the API, not taken from the worker
    assert stored["progress"] == {"step": "quality", "done": 300, "total": 4000}
    # the same step again keeps its start; a new step starts its own clock
    same = queue.progress(ctx, "w-op-1", payload["job_id"], {"step": "quality", "done": 400, "total": 4000})
    assert same["progress"]["step_started_at"] == started
    nxt = queue.progress(
        ctx, "w-op-1", payload["job_id"], {"step": "reading", "run": 1, "step_started_at": "x"}
    )
    assert nxt["progress"]["step_started_at"] not in (started, "x")


def test_an_evaluation_reports_every_part_of_the_workflow(ctx):
    """The evaluation itself emits the steps the dashboard shows, in order, without a worker or a database."""
    bring_workers_online(ctx)
    p = profile(ctx)
    from ramcove_evaluator.bank import build_bank
    from ramcove_evaluator.target import StackParams

    bank = build_bank("bank-test", "seed-test", p.question_bank)
    champion = StackParams("champion")
    calibration = pipeline.calibrate(champion, p, "cal", base_rps=0.5, bank=bank)
    seen: list[dict] = []
    pipeline.evaluate(
        StackParams("kv8", kv_factor=0.5),
        champion,
        p,
        "seed",
        calibration,
        bank,
        seen.append,
    )
    steps = [e["step"] for e in seen]
    # the reading comes first; quality follows only a reading that clears the rule
    assert steps[0] == "reading"
    reading = next(e for e in seen if e["step"] == "reading")
    assert reading["run"] == 1 and reading["over_champion_ppm"] == 0
    assert public.progress_label(reading).startswith("Capacity reading 1: run 1 at the champion's score")


def test_the_dashboard_shows_the_workflow_itself(ctx):
    d = public.dashboard(ctx)
    keys = [w["key"] for w in d["workflow"]]
    assert keys == [
        "preflight",
        "admission",
        "screen",
        "reading",
        "rule",
        "quality",
        "winner_checks",
        "promotion",
    ]
    booked = next(w for w in d["workflow"] if w["key"] == "admission")
    with_checks = next(w for w in d["workflow"] if w["key"] == "winner_checks")
    # what a miner books covers screening and one evaluation; the winner checks come from the reserve
    assert "2.41 GPU-hours" in booked["what"] and "reserve" in with_checks["what"]


def test_a_calibration_reports_every_run_and_shows_as_running(ctx):
    """A calibration measures the champion for hours and belongs to no submission; the dashboard still lists
    it as running, run by run, and drops it once it is done."""
    bring_workers_online(ctx)
    payload = queue.lease_next(ctx, "w-op-1")
    assert payload["stage"] == "calibration"
    running = public.dashboard(ctx)["running"]
    cal = next(r for r in running if r.get("kind") == "calibration")
    assert cal["submission_id"] is None and cal["worker"] == "w-op-1"
    assert cal["current_stage"]["stage"] == "calibration"

    seen: list[dict] = []

    def report(event: dict) -> None:
        seen.append(event)
        queue.progress(ctx, "w-op-1", payload["job_id"], event)
        first_run = event["step"] == "champion_score" and event.get("run") == 1
        # the first attempt's run 1 only: a calibration that confirms nothing searches again from a quarter
        # lower, and that retry's run 1 is at 0.375 req/s (the dev beacon's seed follows the clock)
        if first_run and not any(e["step"] == "champion_score" and e.get("run") == 1 for e in seen[:-1]):
            row = next(r for r in public.dashboard(ctx)["running"] if r.get("kind") == "calibration")
            assert row["current_stage"]["progress_label"] == (
                "Measuring the champion's fixed score: run 1 at 0.500 req/s (8-minute reading window)"
            )
            # and, for people watching: step 1 of 4, what is happening now, how long it has run, when it ends
            t = row["current_stage"]["timeline"]
            assert (t["step"], t["steps"]) == (1, 4)
            assert [s["state"] for s in t["plan"]] == ["current", "next", "next", "next"]
            assert t["now"] == "Search run 1 at 0.500 req/s"
            assert t["started_at"] <= t["activity"]["started_at"] < t["finish_at"]
        if event["step"] == "short_request":
            row = next(r for r in public.dashboard(ctx)["running"] if r.get("kind") == "calibration")
            t = row["current_stage"]["timeline"]
            assert t["step"] == 3 and [s["state"] for s in t["plan"]] == ["done", "done", "current", "next"]

    result = execute(payload, provider(), profile(ctx), lambda sha: artifact_bytes(ctx, sha), report)
    runs = [e for e in seen if e["step"] == "champion_score" and "run" in e]
    assert [e["run"] for e in runs[:3]] == [1, 2, 3]
    assert any(e["confirm"] and e["window_s"] == 1200 for e in runs)  # the score is confirmed on 20 minutes
    # each confirmation says which of the three it is
    confirms = [e for e in runs if e["confirm"]]
    assert confirms and all(e["confirm_of"] == 3 and 1 <= e["confirm_index"] <= 3 for e in confirms)
    assert confirms[0]["confirm_index"] == 1
    assert any(e["step"] == "champion_tight_score" and "run" in e for e in seen)
    queue.complete(ctx, "w-op-1", payload["job_id"], json.loads(json.dumps(result, default=list)))
    assert not [r for r in public.dashboard(ctx)["running"] if r.get("kind") == "calibration"]


def test_a_job_its_worker_abandoned_is_released_when_the_worker_asks_for_work(ctx):
    """A worker runs one job at a time. If it asks for work while holding a lease, it restarted or lost that
    job: the job is released and retried at once instead of sitting leased for up to a day."""
    bring_workers_online(ctx)
    first = queue.lease_next(ctx, "w-op-1")
    assert first["stage"] == "calibration"
    again = queue.lease_next(ctx, "w-op-1")  # the worker restarted mid-calibration
    assert again["job_id"] == first["job_id"]  # released, retried under the usual limit
    with tx(ctx.engine) as conn:
        assert conn.execute(select(jobs.c.attempts).where(jobs.c.id == first["job_id"])).scalar() == 2
    third = queue.lease_next(ctx, "w-op-1")  # past the retry limit: that job fails, a fresh one starts
    assert third["stage"] == "calibration" and third["job_id"] != first["job_id"]
    with tx(ctx.engine) as conn:
        assert conn.execute(select(jobs.c.status).where(jobs.c.id == first["job_id"])).scalar() == "failed"


def test_a_submission_shows_how_long_each_stage_ran(ctx):
    bring_workers_online(ctx)
    sub = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator")
    admit_submission(ctx, sub["submission_id"], "miner-ada")
    payload = _lease_until(ctx, "screen")
    with tx(ctx.engine) as conn:
        job = conn.execute(select(jobs).where(jobs.c.id == payload["job_id"])).first()
    # while it is leased, updated_at is the lease time: the start recovered from the lease expiry matches it
    started = queue.lease_started_at(job, profile(ctx))
    assert abs((started - job.updated_at).total_seconds()) < 1

    def row():
        return next(i for i in public.dashboard(ctx)["items"] if i["submission_id"] == sub["submission_id"])

    running = row()["run_time"]
    assert running["running"] and [s["stage"] for s in running["stages"]] == ["screen"]

    result = execute(payload, provider(), profile(ctx), lambda sha: artifact_bytes(ctx, sha))
    queue.complete(ctx, "w-op-1", payload["job_id"], json.loads(json.dumps(result, default=list)))
    done = row()["run_time"]["stages"][0]
    assert done["stage"] == "screen" and not done["running"] and done["seconds"] >= 0
    view = public.submission_view(ctx, sub["submission_id"], None, set())
    screen = next(t for t in view["timeline"] if t["stage"] == "screen")
    assert screen["run"]["started_at"] == started and screen["run"]["ended_at"] is not None
    assert view["run_time"]["stages"][0]["seconds"] == screen["run"]["seconds"]


def test_the_dashboard_shows_each_miner_uid_next_to_the_masked_hotkey(ctx):
    bring_workers_online(ctx)
    sub = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator")
    admit_submission(ctx, sub["submission_id"], "miner-ada")
    with tx(ctx.engine) as conn:
        _, uids = ctx.chain(conn).hotkey_uid_map(ctx.settings.netuid)
    d = public.dashboard(ctx)
    item = next(i for i in d["items"] if i["submission_id"] == sub["submission_id"])
    full = next(hk for hk in uids if public.mask_hotkey(hk) == item["hotkey"])
    assert item["uid"] == uids[full]
    assert next(m for m in d["miners"] if m["hotkey"] == item["hotkey"])["uid"] == uids[full]
    q = public.queue_page(ctx)
    assert next(i for i in q["items"] if i["submission_id"] == sub["submission_id"])["uid"] == uids[full]
