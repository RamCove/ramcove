"""An emergency rollback restores a stack that was already measured: no calibration.

The restored version carries the baselines of the version it restores, and every worker of the profile takes
them, so the queue goes on at once. A champion from before champions carried their baselines falls back on the
latest calibration of the same stack; a calibration still running at the rollback is cancelled, and its
worker is told to stop.
"""

from __future__ import annotations

import pytest
from ramcove_api.services import queue, settlement
from ramcove_api.services.context import ServiceError
from ramcove_api.services.queue import current_champion
from ramcove_api.store.db import now, tx
from ramcove_api.store.schema import champions, jobs, submissions, workers
from sqlalchemy import select, update

from .helpers import (
    ATTEMPTS,
    admit_submission,
    bring_workers_online,
    drain,
    make_ctx,
    state,
    submit_fixture,
)

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    return make_ctx(tmp_path)


def _crown_a_winner(ctx) -> None:
    """v0 is calibrated on w-op-1 on the way; a winner is approved in review and becomes v1."""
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


def _v0_calibration(ctx) -> dict:
    with tx(ctx.engine) as conn:
        return conn.execute(
            select(jobs.c.result).where(
                jobs.c.stage == "calibration",
                jobs.c.status == "done",
                jobs.c.champion_version == 0,
                jobs.c.lease_worker == "w-op-1",
            )
        ).scalar()


def _rollback(ctx) -> dict:
    with tx(ctx.engine) as conn:
        pid = conn.execute(select(workers.c.profile_id).where(workers.c.id == "w-op-1")).scalar()
        return settlement.suspend_and_rollback(conn, ctx, pid, "owner", "a flaw found in version 1", False)


def test_a_rollback_restores_the_baselines_and_no_worker_calibrates(ctx):
    _crown_a_winner(ctx)
    v0 = _v0_calibration(ctx)
    assert v0 and v0["capacity_milli_rps"]
    bring_workers_online(ctx, ("w-op-2",))
    out = _rollback(ctx)
    assert out["current_version"] == 2 and {"w-op-1", "w-op-2"} <= set(out["calibration_reused_on"])
    with tx(ctx.engine) as conn:
        pid = conn.execute(select(workers.c.profile_id).where(workers.c.id == "w-op-1")).scalar()
        champ = current_champion(conn, pid)
        v0_row = conn.execute(select(champions).where(champions.c.version == 0)).first()
    # the restored version is v0's stack with v0's measured score and baselines
    assert champ.version == 2 and champ.capacity_milli_rps == v0["capacity_milli_rps"]
    assert champ.capacity_measured and champ.baselines == v0_row.baselines
    for wid in ("w-op-1", "w-op-2"):
        nxt = queue.lease_next(ctx, wid)
        assert nxt is None or nxt["stage"] != "calibration"
        with tx(ctx.engine) as conn:
            w = conn.execute(select(workers).where(workers.c.id == wid)).first()
        assert w.calibrated_champion_version == 2
        assert w.readiness["calibration"]["capacity_milli_rps"] == v0["capacity_milli_rps"]
        assert w.readiness["calibration"]["tight_capacity_milli_rps"] == v0["tight_capacity_milli_rps"]


def test_a_rollback_of_a_champion_without_baselines_stops_its_running_calibration(ctx):
    """A champion from before champions carried their baselines: a worker is still measuring it at the rollback.
    The restored stack falls back on its earlier calibration, and the running one is cancelled."""
    _crown_a_winner(ctx)
    v0 = _v0_calibration(ctx)
    with tx(ctx.engine) as conn:
        conn.execute(update(champions).values(baselines=None))
        conn.execute(update(workers).where(workers.c.id == "w-op-2").values(calibrated_champion_version=None))
    bring_workers_online(ctx, ("w-op-2",))
    running = queue.lease_next(ctx, "w-op-2")
    assert running["stage"] == "calibration" and running["champion"]["version"] == 1

    out = _rollback(ctx)
    assert out["current_version"] == 2 and "w-op-1" in out["calibration_reused_on"]
    with tx(ctx.engine) as conn:
        champ = conn.execute(select(champions).where(champions.c.version == 2)).first()
        v1_cal = conn.execute(select(jobs.c.status).where(jobs.c.id == running["job_id"])).scalar()
    assert champ.baselines["capacity_milli_rps"] == v0["capacity_milli_rps"]
    assert champ.baselines["tight_capacity_milli_rps"] == v0["tight_capacity_milli_rps"]
    # v1's calibration is cancelled, and its worker is told to stop at its next report
    assert v1_cal == "cancelled"
    with pytest.raises(ServiceError) as e:
        queue.progress(ctx, "w-op-2", running["job_id"], {"step": "champion_tight_score", "run": 2})
    assert (e.value.code, e.value.status) == ("job_cancelled", 410)
    # its late result changes nothing
    queue.complete(ctx, "w-op-2", running["job_id"], {"stage": "calibration", "capacity_milli_rps": 1})
    for wid in ("w-op-1", "w-op-2"):
        nxt = queue.lease_next(ctx, wid)
        assert nxt is None or nxt["stage"] != "calibration"
        with tx(ctx.engine) as conn:
            w = conn.execute(select(workers).where(workers.c.id == wid)).first()
        assert w.calibrated_champion_version == 2
        assert w.readiness["calibration"]["capacity_milli_rps"] == v0["capacity_milli_rps"]
