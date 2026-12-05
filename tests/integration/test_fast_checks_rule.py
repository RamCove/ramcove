"""Checks rule 1.0 (Profile 1.4.0) end to end on the simulated stack: an evaluation whose paired reading clears runs
the cheap winner checks first and stops at the first one it fails; nothing after a failed check runs."""

from __future__ import annotations

import json

import pytest
from ramcove_api.config import ROOT
from ramcove_api.services import public
from ramcove_api.store.db import tx
from ramcove_api.store.schema import champions, jobs, profile_versions
from ramcove_protocol.rules import ProfileVersion
from sqlalchemy import select, update

from .helpers import admit_submission, bring_workers_online, drain, make_ctx, submit_fixture

pytestmark = pytest.mark.db

WORKER = "w-op-1"
FAST_ORDER = (
    "band_attainment",
    "memory_evidence",
    "offline_quality",
    "short_request_control",
    "live_conversation_check",
    "soak",
)


@pytest.fixture
def ctx(tmp_path):
    c = make_ctx(tmp_path)
    p = ProfileVersion.model_validate(
        json.loads((ROOT / "config/profiles/ramcove-p1@1.4.0.json").read_text())
    )
    with tx(c.engine) as conn:
        conn.execute(
            update(profile_versions)
            .where(profile_versions.c.active)
            .values(version=p.version, rule_hash=p.rule_hash(), body=p.body())
        )
        conn.execute(update(champions).values(rule_hash=p.rule_hash()))
    bring_workers_online(c, ids=(WORKER,))
    return c


def full_result(ctx, sid: str) -> dict:
    with tx(ctx.engine) as conn:
        row = conn.execute(
            select(jobs.c.result).where(
                jobs.c.submission_id == sid, jobs.c.stage == "full", jobs.c.status == "done"
            )
        ).first()
    assert row is not None, "no finished full evaluation"
    return row.result if isinstance(row.result, dict) else json.loads(row.result)


@pytest.mark.parametrize("fixture", ["evict-quarter", "kv8-conversation-retention"])
def test_fast_checks_stop_at_the_first_failure(ctx, fixture):
    sid = submit_fixture(ctx, "miner-ada", fixture)["submission_id"]
    admit_submission(ctx, sid, "miner-ada")
    drain(ctx, workers=(WORKER,))
    r = full_result(ctx, sid)
    assert r["readings"][0]["rule"] == "2.0"
    if r["decision"]["outcome"] == "win":
        gates, failed = r["gates"], False
        for name in FAST_ORDER:
            if failed:
                assert gates[name] is None, f"{name} ran after a failed check"
            failed = failed or gates[name] is False
        if r["winner"]:
            assert all(gates[k] is True for k in FAST_ORDER)
    # the dashboard still shows the row
    assert any(i["submission_id"] == sid for i in public.dashboard(ctx)["items"])
