"""Reading rule 2.0 (paired traffic) end to end on the simulated stack: the first evaluation in a question-bank
period has the champion run the period's paired schedules, the worker keeps those runs for the rest of the period,
and every result reads as a test of 6.09% more load on the champion's own requests."""

from __future__ import annotations

import json

import pytest
from ramcove_api.config import ROOT
from ramcove_api.services import public
from ramcove_api.store.db import tx
from ramcove_api.store.schema import champions, jobs, profile_versions, workers
from ramcove_protocol.rules import ProfileVersion
from sqlalchemy import select, update

from .helpers import admit_submission, bring_workers_online, drain, make_ctx, submit_fixture

pytestmark = pytest.mark.db

WORKER = "w-op-1"


@pytest.fixture
def ctx(tmp_path):
    c = make_ctx(tmp_path)
    p = ProfileVersion.model_validate(
        json.loads((ROOT / "config/profiles/ramcove-p1@1.3.0.json").read_text())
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


def calibration(ctx) -> dict:
    with tx(ctx.engine) as conn:
        return conn.execute(select(workers.c.readiness).where(workers.c.id == WORKER)).scalar()["calibration"]


def evaluate(ctx, miner: str, fixture: str) -> str:
    sid = submit_fixture(ctx, miner, fixture)["submission_id"]
    admit_submission(ctx, sid, miner)
    drain(ctx, workers=(WORKER,))
    return sid


def test_paired_traffic_measures_the_champion_once_per_period_and_judges_six_percent_more_load(ctx):
    first = evaluate(ctx, "miner-ada", "evict-quarter")
    r = full_result(ctx, first)
    reading = r["readings"][0]
    assert reading["rule"] == "2.0" and 1 <= len(reading["paired"]) <= 3
    assert all(d["champion_attainment_bp"] >= 0 for d in reading["paired"])
    # the champion ran the period's schedules in this evaluation, and the worker kept them
    ref = r["champion_paired"]
    assert len(ref["schedules"]) == 3 and ref["load_steps"] == 2
    assert calibration(ctx)["paired"] == ref

    if r["decision"]["outcome"] == "win":
        # it held every schedule: the reading's gain is exactly the extra load it carried
        assert [d["held"] for d in reading["paired"]] == [True, True, True]
        assert r["decision"]["gain_ppm"] == 60_900
        assert abs(reading["challenger_milli_rps"] / reading["champion_milli_rps"] - 1.0609) < 0.003
    else:
        # it stopped at the first schedule it did not hold
        assert [d["held"] for d in reading["paired"]][-1] is False
        assert sum(d["held"] for d in reading["paired"]) == len(reading["paired"]) - 1
        row = next(i for i in public.dashboard(ctx)["items"] if i["submission_id"] == first)
        assert row["bound_gain_ppm"] == -1_000_000 and row["gain_below_ppm"] == 60_900  # "< +6.1%"

    # a second evaluation in the same period reuses the champion's runs
    second = evaluate(ctx, "miner-bao", "kv8-conversation-retention")
    r2 = full_result(ctx, second)
    assert r2["readings"][0]["rule"] == "2.0" and "champion_paired" not in r2
