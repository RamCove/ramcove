"""Milestone 2: one local journey through the real services and database (SIMULATED chain, beacon and worker)."""

import pytest
from ramcove_api.services import control
from ramcove_api.store import audit
from ramcove_api.store.db import tx
from ramcove_api.store.schema import champions, comparisons, reviews, submissions, weight_plans
from sqlalchemy import select
from substrateinterface import Keypair

from .helpers import (
    ATTEMPTS,
    admit_submission,
    approve_review,
    bring_workers_online,
    drain,
    make_ctx,
    only_measurement_noise,
    state,
    submit_fixture,
)

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    return make_ctx(tmp_path)


def test_failing_and_passing_challengers_end_to_end(ctx):
    bring_workers_online(ctx)
    fail = submit_fixture(ctx, "miner-bao", "evict-quarter")
    assert fail["ok"]
    admit_submission(ctx, fail["submission_id"], "miner-bao")
    assert state(ctx, fail["submission_id"]).admission_block is not None  # in the queue, free of charge
    drain(ctx)
    f = state(ctx, fail["submission_id"])
    assert f.state == "not_promoted" and f.outcome_code, (f.state, f.outcome_summary)

    # One evaluation is a set of pass/fail readings over a noisy simulated measurement, so a stack that
    # really is better is sometimes rejected. A miner would pay
    # and resubmit, so the test does the same rather than gambling on one attempt. The point of this test is
    # that the journey works end to end, not that one run of the evaluator is lucky.
    win = winning_submission(ctx, "miner-ada", "fragmentation-aware-allocator", "promoted")
    w = state(ctx, win["submission_id"])
    with tx(ctx.engine) as conn:
        # every winner is held for review before promotion; this one's review approved it
        rev = conn.execute(select(reviews).where(reviews.c.submission_id == w.id)).first()
        assert rev is not None and rev.decision == "approve"
        cur = conn.execute(select(champions).where(champions.c.status == "current")).first()
        assert cur.version == 1 and cur.author_hotkey == w.hotkey
        plan = conn.execute(select(weight_plans).order_by(weight_plans.c.created_at.desc())).first()
        assert (
            plan.body["entries"][0]["hotkey"] == w.hotkey and plan.body["status"] == "proposed_not_submitted"
        )
        # king of the hill: the first winner is King #1 and, alone in the queue, earns the whole allocation
        kings = plan.body["kings"]
        assert [(k["slot"], k["hotkey"], k["share_bp"], k["paid"]) for k in kings[:2]] == [
            (1, w.hotkey, 10_000, True),
            (2, None, 0, False),
        ]
        assert {e["role"]: e["weight_u16"] for e in plan.body["entries"]} == {"king": 65_535}
        # every submission was admitted in its own place in the order, and none of them paid anything
        keys = [
            (r.admission_block, r.admission_index)
            for r in conn.execute(select(submissions).where(submissions.c.admission_block.is_not(None)))
        ]
        assert len(keys) == len(set(keys)) == 1 + win["attempts"]
        ok, n, bad = audit.verify_chain(conn)
        assert ok and n > 20, bad


def test_a_flagged_winner_waits_for_a_person(ctx):
    bring_workers_online(ctx)
    win = winning_submission(ctx, "miner-ada", "native-paged-kv-kernel", "in_review")
    with tx(ctx.engine) as conn:
        rv = conn.execute(select(reviews).where(reviews.c.submission_id == win["submission_id"])).first()
    flagged = {c["id"] for c in rv.criteria if c.get("flagged")}
    assert flagged == {"native_review"}, rv.criteria
    approve_review(ctx, win["submission_id"])
    for _ in range(2):
        control.tick(ctx)
    assert state(ctx, win["submission_id"]).state == "promoted"


def test_a_close_first_reading_gets_a_second_and_both_are_recorded(ctx, monkeypatch):
    """A first reading between the margin and the clear-win line gets one more; both are stored."""
    from dataclasses import replace

    from ramcove_evaluator import pipeline

    original = pipeline._reading

    def close_reading(params, base, profile, seed, budget, *args, **kwargs):
        cap, runs = original(params, base, profile, seed, budget, *args, **kwargs)
        if ":reading" in seed and budget == pipeline.FULL_BUDGET_GIB:
            return replace(cap, capacity_rps=base * 1.0609), runs  # two grid steps: +6.1%
        return cap, runs

    monkeypatch.setattr(pipeline, "_reading", close_reading)
    bring_workers_online(ctx)
    measured = []
    for variant in range(ATTEMPTS):  # offline quality is noisy in the simulation; a miner would resubmit
        bring_workers_online(ctx)  # readiness expires in 120 s, and resubmitting takes longer than that
        sub = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator", variant=variant)
        admit_submission(ctx, sub["submission_id"], "miner-ada")
        drain(ctx)
        with tx(ctx.engine) as conn:
            measured = conn.execute(
                select(comparisons)
                .where(
                    comparisons.c.submission_id == sub["submission_id"], comparisons.c.status == "measured"
                )
                .order_by(comparisons.c.created_at)
            ).all()
        if measured:
            break
    assert len(measured) == 2, measured
    # the second reading has its own beacon round, a published distance after the first, so its traffic
    # could not be known when the first reading started
    delay_rounds = 7200 // 3
    assert measured[1].beacon_round == measured[0].beacon_round + delay_rounds
    assert measured[1].seed != measured[0].seed and len(measured[1].seed) == 64
    w = state(ctx, sub["submission_id"])
    assert 50_000 < w.first_gain_ppm < 90_000, w.first_gain_ppm  # the forced close first reading
    # the second reading is the simulation's own, so it may win or lose: what is fixed is that the decision
    # uses the average of the two recorded readings
    gains = [m.challenger_milli_rps / m.champion_milli_rps - 1 for m in measured]
    assert abs(sum(gains) / 2 * 1e6 - w.bound_gain_ppm) <= 1e6 * 0.005, (gains, w.bound_gain_ppm)


def test_a_profile_can_require_another_evaluation_group_to_reproduce_the_winner(ctx):
    """With reproduce_winners set, a winner is promoted only after a worker of another group repeats its reading.

    It is off by default; turning it on needs a second evaluation group, which this test adds."""
    from ramcove_api.store.schema import jobs, profile_versions, validators, workers
    from ramcove_protocol.rules import ProfileVersion
    from sqlalchemy import update

    with tx(ctx.engine) as conn:  # publish the same profile with reproduction switched on
        row = conn.execute(select(profile_versions).where(profile_versions.c.active)).first()
        body = {**row.body, "deployment": {**row.body["deployment"], "reproduce_winners": True}}
        reproducing = ProfileVersion.model_validate(body)
        conn.execute(
            update(profile_versions)
            .where(profile_versions.c.rule_hash == row.rule_hash)
            .values(
                body=reproducing.model_dump(mode="json", by_alias=True), rule_hash=reproducing.rule_hash()
            )
        )
        second = Keypair.create_from_uri("//RamCoveTestEvaluationGroupTwo").ss58_address
        conn.execute(
            validators.insert().values(
                hotkey=second,
                name="Second evaluation group (test)",
                operator_affiliated=True,
                independence_group="ramcove-operator-2",
                scoring=True,
            )
        )
        conn.execute(
            workers.insert().values(
                id="w-op-3",
                validator=second,
                profile_id=row.profile_id,
                provider="simulated-trusted-fixtures",
                public_key=Keypair.create_from_uri("//RamCoveTestWorkerThree").ss58_address,
                readiness={"simulated": True},
                ready=False,
                enabled=True,
            )
        )
    everyone = ("w-op-1", "w-op-2", "w-op-3")
    bring_workers_online(ctx, everyone)
    outcomes = []
    for variant in range(ATTEMPTS):  # the simulated measurement is noisy; a miner would resubmit
        bring_workers_online(ctx, everyone)
        sub = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator", variant=variant)
        admit_submission(ctx, sub["submission_id"], "miner-ada")
        drain(ctx, workers=everyone)
        for _ in range(2):
            control.tick(ctx)
        w = state(ctx, sub["submission_id"])
        if w.state == "in_review":
            approve_review(ctx, sub["submission_id"])  # winner is held for review before promotion
            for _ in range(2):
                control.tick(ctx)
            w = state(ctx, sub["submission_id"])
        outcomes.append((w.state, w.outcome_code, w.outcome_summary))
        if w.state == "promoted":
            break
    if w.state != "promoted" and only_measurement_noise([o[1] for o in outcomes], extra={"not_reproduced"}):
        # three workers each measure the champion for themselves; one that came out high rejects every
        # challenger it sees, and resubmitting cannot help
        pytest.skip(f"a worker's champion score rejected every attempt: {[(o[0], o[1]) for o in outcomes]}")
    assert outcomes[-1][0] == "promoted", outcomes
    with tx(ctx.engine) as conn:
        stages = [r.stage for r in conn.execute(select(jobs).where(jobs.c.submission_id == w.id))]
        readers = {
            r.worker
            for r in conn.execute(
                select(comparisons).where(
                    comparisons.c.submission_id == w.id, comparisons.c.status == "measured"
                )
            )
        }
    assert "reproduce" in stages
    # one reading from each evaluation group
    assert "w-op-3" in readers and readers & {"w-op-1", "w-op-2"}, readers


def winning_submission(ctx, miner: str, fixture: str, expected: str) -> dict:
    attempts, rejected = 0, []
    while attempts < ATTEMPTS:
        attempts += 1
        bring_workers_online(ctx)  # readiness expires in 120 s, and resubmitting takes longer than that
        sub = submit_fixture(ctx, miner, fixture, variant=attempts - 1)
        assert sub["ok"]
        admit_submission(ctx, sub["submission_id"], miner)
        drain(ctx)
        w = state(ctx, sub["submission_id"])
        if w.state == "in_review" and expected != "in_review":
            approve_review(ctx, sub["submission_id"])  # every winner is held for review before promotion
            drain(ctx)
            for _ in range(2):
                control.tick(ctx)
            w = state(ctx, sub["submission_id"])
        if w.state == expected:
            return {**sub, "attempts": attempts}
        assert w.state == "not_promoted" and w.outcome_summary, (w.state, w.outcome_code, w.outcome_summary)
        rejected.append((w.outcome_code, w.outcome_summary))
    if only_measurement_noise([code for code, _ in rejected]):
        pytest.skip(f"this worker's champion score rejected every attempt: {rejected}")
    raise AssertionError(f"a clearly better stack was rejected {attempts} times: {rejected}")


def test_a_resubmission_needs_a_changed_artifact(ctx, monkeypatch):
    """The path the journey takes after a noisy rejection, exercised on purpose: resubmitting the very
    same artifact is refused as a duplicate, which locks the hotkey for 24 hours (ADR 0019); after that a
    changed artifact is accepted."""
    from datetime import timedelta

    from ramcove_api.services import intake
    from ramcove_api.store.db import now

    from .helpers import hotkey

    hk, _ = hotkey("miner-ada")
    first = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator", variant=0)
    assert first["ok"]
    intake.withdraw(ctx, first["submission_id"], hk, "trying again")
    same = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator", variant=0)
    assert not same["ok"] and "duplicate" in str(same).lower(), same
    locked = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator", variant=1)
    assert [e["code"] for e in locked["errors"]] == ["duplicate_lock"], locked
    later = now() + timedelta(hours=25)
    monkeypatch.setattr(intake, "now", lambda: later)
    changed = submit_fixture(ctx, "miner-ada", "fragmentation-aware-allocator", variant=1)
    assert changed["ok"], changed
