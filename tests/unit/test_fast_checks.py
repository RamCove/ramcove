"""Checks rule 1.0 (Profile 1.4.0): shorter winner-check runs, 1,000 quality questions, and the cheap checks first.
A challenger whose reading clears stops at the first winner check it fails; a winner still passes every one."""

from __future__ import annotations

import json
import types

import pytest
from ramcove_api.services import running
from ramcove_evaluator import pipeline
from ramcove_evaluator.bank import build_bank, pack_outcomes
from ramcove_evaluator.target import StackParams
from ramcove_protocol.rules import ProfileVersion

from tests.conftest import ROOT


def profile(version: str) -> ProfileVersion:
    return ProfileVersion.model_validate(
        json.loads((ROOT / f"config/profiles/ramcove-p1@{version}.json").read_text())
    )


P14 = profile("1.4.0")
CAL = {
    "capacity_milli_rps": 394,
    "pctl": {"rate_milli_rps": 788, "attainment_bp": 10_000, "errored_or_rejected": 0},
    "under_load": {"correct": 4000, "offered": 4000},
}


def test_profile_1_4_is_its_own_version_and_older_hashes_stay():
    assert profile("1.2.0").rule_hash().startswith("f833431dbc7b")
    assert profile("1.3.0").rule_hash().startswith("e442efd66bc8")
    assert P14.rule_hash() not in (profile("1.2.0").rule_hash(), profile("1.3.0").rule_hash())
    assert "checks" not in profile("1.3.0").body() and P14.body()["checks"]["soak_minutes"] == 20
    assert P14.fast_checks and not profile("1.3.0").fast_checks
    assert P14.check_windows_s() == (300.0, 600.0, 1200.0)
    assert profile("1.3.0").check_windows_s() == (600.0, 1200.0, 3600.0)
    bank = build_bank("b", "seed", P14.question_bank)
    assert len(bank.offline) == 1000 and len(bank.screening) == 200


class Runs:
    """Stands in for _run: records each check run and its window; every run passes unless told otherwise."""

    def __init__(self, fail: str | None = None):
        self.calls, self.fail = [], fail

    def __call__(self, stack, seed, rps, gates_, budget_gib=32.0, window_s=None, ctl=False, live=False, **_):
        kind = "ctl" if ctl else "live" if live else seed.rsplit(":", 1)[-1]
        self.calls.append((kind, window_s))
        ok = kind != self.fail
        g = types.SimpleNamespace(
            passed=ok,
            reasons=() if ok else (f"{kind} failed",),
            attainment_bp=10_000 if ok else 5_000,
            errored_or_rejected=0,
            offered=100,
            qualified=100 if ok else 10,
        )
        return [], g


@pytest.fixture
def setup(monkeypatch):
    """A challenger whose paired reading clears; everything after it is controlled by the test."""
    cap = types.SimpleNamespace(index=2, capacity_rps=0.418, runs=3, trace=[[2, True]] * 3, flag="paired")
    record = {
        "rule": "2.0",
        "paired": [{"held": True}] * 3,
        "champion_milli_rps": 394,
        "challenger_milli_rps": 418,
    }
    monkeypatch.setattr(pipeline, "_paired_reading", lambda *a, **k: (cap, {"r": ["log"]}, record, None))
    state = {"bands": True, "memory": True, "quality": True, "called": []}

    def bands(runs, latency):
        state["called"].append("bands")
        return state["bands"], ([] if state["bands"] else ["context band 3 attainment 89.7% below 90.0%"])

    def memory(*a, **k):
        state["called"].append("memory")
        return {
            "passed": state["memory"],
            "tight_measured": True,
            "tight_budget_gain_ppm": -1_000_000,
            "margin_ppm": 50_000,
            "external_resident_capacity_gain_ppm": 0,
            "tight_capacity_milli_rps": {"challenger": 300},
        }, 40

    def quality(result, *a, **k):
        state["called"].append("quality")
        result["quality"] = {"passed": state["quality"], "reasons": [], "details": {}, "accuracy_bp": {}}
        return types.SimpleNamespace(passed=state["quality"], reasons=()), 75

    monkeypatch.setattr(pipeline, "pooled_gates", bands)
    monkeypatch.setattr(pipeline, "_memory_evidence", memory)
    monkeypatch.setattr(pipeline, "_quality", quality)
    monkeypatch.setattr(pipeline, "accuracy_gate", lambda *a, **k: (True, [], {"difference_bp": 0}))
    monkeypatch.setattr(pipeline, "accuracy_under_load", lambda *a, **k: (100, 100))
    runs = Runs()
    monkeypatch.setattr(pipeline, "_run", runs)
    return state, runs


def evaluate(profile_: ProfileVersion = P14) -> dict:
    bank = build_bank("bank-1", "secret", profile_.question_bank)
    return pipeline.evaluate(StackParams("challenger"), StackParams("champion"), profile_, "seed", CAL, bank)


def test_a_winner_passes_every_check_with_the_short_runs(setup):
    state, runs = setup
    r = evaluate()
    assert r["winner"] and not r["failed_gates"]
    assert state["called"] == ["bands", "memory", "quality"]
    assert runs.calls == [("ctl", 300.0), ("live", 600.0), ("soak", 1200.0)]
    assert r["as_champion"]["tight_capacity_milli_rps"] == 300


def test_failed_bands_stop_before_any_gpu_check(setup):
    state, runs = setup
    state["bands"] = False
    r = evaluate()
    assert not r["winner"] and r["failed_gates"] == ["band_attainment"]
    assert state["called"] == ["bands"] and runs.calls == []
    assert r["gates"]["memory_evidence"] is None and r["quality"]["passed"] is None
    assert "memory_evidence" not in r and "soak" not in r
    assert "context band 3" in r["summary"] and "skipped" in r["summary"]


def test_failed_memory_evidence_skips_quality_and_the_final_checks(setup):
    state, runs = setup
    state["memory"] = False
    r = evaluate()
    assert r["failed_gates"] == ["memory_evidence"]
    assert state["called"] == ["bands", "memory"] and runs.calls == []
    assert r["gates"]["offline_quality"] is None


def test_failed_quality_skips_the_final_checks(setup):
    state, runs = setup
    state["quality"] = False
    r = evaluate()
    assert r["failed_gates"] == ["offline_quality"] and runs.calls == []


@pytest.mark.parametrize("fails,ran", [("ctl", ["ctl"]), ("plive", ["ctl", "live"])])
def test_a_failed_final_check_stops_the_rest(setup, monkeypatch, fails, ran):
    state, _ = setup
    runs = Runs(fail="live" if fails == "plive" else "ctl")
    monkeypatch.setattr(pipeline, "_run", runs)
    r = evaluate()
    assert not r["winner"] and [k for k, _ in runs.calls] == ran


def test_profiles_without_fast_checks_keep_the_old_order_and_lengths(setup):
    state, runs = setup
    state["bands"] = False  # under the old order a failed band does not stop the other checks
    r = evaluate(profile("1.3.0"))
    assert state["called"] == ["quality", "bands", "memory"]
    assert runs.calls == [("ctl", 600.0), ("live", 1200.0), ("soak", 3600.0)]
    assert "band_attainment" in r["failed_gates"]


def test_saved_champion_answers_must_fit_this_banks_questions():
    bank = build_bank("bank-1", "secret", P14.question_bank)
    fits = {
        "bank_id": "bank-1",
        "offline": pack_outcomes((1,) * 1000),
        "screening": pack_outcomes((1,) * 200),
    }
    assert pipeline._cached_answers({"answers": fits}, bank) == fits
    # answers to the 4,000-question bank of another profile version, same week, same bank id: asked again
    other = {**fits, "offline": pack_outcomes((1,) * 4000)}
    assert pipeline._cached_answers({"answers": other}, bank) is None


def test_the_dashboard_follows_the_fast_order():
    plan = running.full_plan(P14)
    assert [s["name"] for s in plan] == [
        "Capacity reading",
        "Memory check",
        "Question quality",
        "Final checks",
    ]
    assert "1,000 questions" in plan[2]["what"] and "20-minute soak" in plan[3]["what"]
    assert running.step_index("full", {"step": "memory"}, fast=True) == 1
    assert running.step_index("full", {"step": "quality"}, fast=True) == 2
    assert running.step_index("full", {"step": "soak"}, fast=True) == 3
    left, if_winner = running.remaining_s("full", {"step": "quality", "done": 500, "total": 1000}, 0.0, P14)
    ctl, live, soak = running.check_runs_s(P14)
    assert if_winner == ctl + live + soak and soak == 1200 + running.RUN_TAIL_S
    # the old order keeps its 60-minute soak in the text
    assert "60-minute soak" in running.full_plan(profile("1.3.0"))[2]["what"]


def test_profile_1_4_1_changes_only_the_isolation_wording():
    """1.4.1 is 1.4.0 with the isolation described in plain terms: same rules, its own hash."""
    a, b = P14.body(), profile("1.4.1").body()
    assert {k for k in a if a[k] != b[k]} == {"version", "hardware"}
    assert {k for k in a["hardware"] if a["hardware"][k] != b["hardware"][k]} == {"isolation"}
    assert b["hardware"]["isolation"].startswith("isolated:") and "VM" not in b["hardware"]["isolation"]
    assert profile("1.4.1").rule_hash() != P14.rule_hash()
