"""Reading rule 2.0, paired traffic: the champion and the challenger run the very same requests; the challenger runs
them 6.09% faster and must hold the champion's share of requests within the limits on every schedule."""

from __future__ import annotations

import json
import types

import pytest
from ramcove_api.services.public import below_bound
from ramcove_evaluator import pipeline
from ramcove_evaluator.loadgen import (
    BURST_STARTS,
    READING_WINDOW_S,
    RunGates,
    paired_schedule,
    pmem_schedule,
)
from ramcove_protocol.rules import ProfileVersion

from tests.conftest import ROOT

BASE = 0.394
FACTOR = 1.03**2


@pytest.fixture
def profile2() -> ProfileVersion:
    raw = json.loads((ROOT / "config/profiles/ramcove-p1@1.2.0.json").read_text())
    return ProfileVersion.model_validate({**raw, "reading": {"version": "2.0"}})


BANK = types.SimpleNamespace(traffic_seed="secret-traffic", bank_id="bank-7")


def gates(att_bp: int, errors: int = 0, offered: int = 200, drained: bool = True) -> RunGates:
    return RunGates(True, offered, offered * att_bp // 10_000, errors, att_bp, True, True, (), True, drained)


class Fake:
    """Stands in for _run: results by (stack, schedule seed); records every call."""

    def __init__(self, champion: dict[str, int], challenger: dict[str, RunGates]):
        self.champion, self.challenger, self.calls = champion, challenger, []

    def __call__(self, stack, seed, rps, gates_, budget_gib=32.0, window_s=None, speedup=1.0, **_):
        self.calls.append((stack, seed, round(rps, 4), budget_gib, window_s, round(speedup, 6)))
        if stack == "champion":
            return [], gates(self.champion[seed])
        return [], self.challenger[seed]


def seeds(n=3):
    return [f"secret-traffic:paired:{j}" for j in range(n)]


def test_the_challenger_gets_the_champions_requests_faster():
    champ = paired_schedule("s", BASE, READING_WINDOW_S * FACTOR)
    chal = paired_schedule("s", BASE, READING_WINDOW_S, FACTOR)
    assert champ == pmem_schedule("s", BASE, READING_WINDOW_S * FACTOR)
    assert len(chal) == len(champ) > 100
    for (ta, ia, ca, fa), (tb, ib, cb, fb) in zip(champ, chal, strict=True):
        assert (ia, ca, fa) == (ib, cb, fb) and abs(tb - ta / FACTOR) < 1e-9
    assert max(t for t, *_ in chal) <= READING_WINDOW_S
    # the bursts sit at the same share of either window
    in_burst = [
        t
        for t, *_ in champ
        if any(b * READING_WINDOW_S * FACTOR <= t < b * READING_WINDOW_S * FACTOR + 60 for b in BURST_STARTS)
    ]
    assert in_burst and all(
        any(b * READING_WINDOW_S <= t / FACTOR < b * READING_WINDOW_S + 60 for b in BURST_STARTS)
        for t in in_burst
    )


def test_holding_the_champions_share_on_every_schedule_wins(profile2, monkeypatch):
    fake = Fake(dict.fromkeys(seeds(), 9600), {s: gates(9600 + i) for i, s in enumerate(seeds())})
    monkeypatch.setattr(pipeline, "_run", fake)
    cap, runs, record, fresh = pipeline._paired_reading("challenger", "champion", BASE, profile2, BANK, None)
    # the champion ran each schedule once at its score over the longer window; the challenger 6.09% faster
    champ_calls = [c for c in fake.calls if c[0] == "champion"]
    chal_calls = [c for c in fake.calls if c[0] == "challenger"]
    assert [c[1] for c in champ_calls] == seeds() and all(c[2] == BASE and c[5] == 1.0 for c in champ_calls)
    assert all(abs(c[4] - READING_WINDOW_S * FACTOR) < 1e-9 for c in champ_calls)
    assert [c[1] for c in chal_calls] == seeds() and all(c[5] == round(FACTOR, 6) for c in chal_calls)
    assert cap.index == 2 and cap.flag == "paired" and abs(cap.capacity_rps - BASE * FACTOR) < 1e-12
    assert record["rule"] == "2.0" and record["challenger_milli_rps"] == round(BASE * FACTOR * 1000) == 418
    assert [d["held"] for d in record["paired"]] == [True, True, True]
    assert fresh["bank_id"] == "bank-7" and fresh["base_milli_rps"] == 394 and len(fresh["schedules"]) == 3
    assert len(runs) == 3


def test_losing_one_schedule_ends_the_reading_below_six_percent(profile2, monkeypatch):
    fake = Fake(dict.fromkeys(seeds(), 9600), {s: gates(9599) for s in seeds()})
    monkeypatch.setattr(pipeline, "_run", fake)
    cap, _, record, _ = pipeline._paired_reading("challenger", "champion", BASE, profile2, BANK, None)
    assert cap.index is None and cap.capacity_rps == 0 and cap.flag == "paired_not_held"
    assert len([c for c in fake.calls if c[0] == "challenger"]) == 1  # stopped at the first schedule
    # shown as "below +6.1%": the load it was tried at
    assert below_bound(record, profile2.replacement.grid_step_ppm) == (int(round(394 * FACTOR)), 60_900)


def test_extra_errors_or_unfinished_requests_do_not_hold(profile2, monkeypatch):
    for bad in (gates(9800, errors=5), gates(9800, drained=False)):
        fake = Fake(dict.fromkeys(seeds(), 9600), dict.fromkeys(seeds(), bad))
        monkeypatch.setattr(pipeline, "_run", fake)
        cap, *_ = pipeline._paired_reading("challenger", "champion", BASE, profile2, BANK, None)
        assert cap.index is None


def test_the_champions_runs_are_reused_for_the_rest_of_the_period(profile2, monkeypatch):
    fake = Fake({}, dict.fromkeys(seeds(), gates(9700)))
    monkeypatch.setattr(pipeline, "_run", fake)
    ref = {
        "bank_id": "bank-7",
        "base_milli_rps": 394,
        "load_steps": 2,
        "schedules": [pipeline._run_summary(gates(9600))] * 3,
    }
    calibration = {"paired": ref}
    cached = pipeline._cached_reference(calibration, "paired", BANK, BASE, profile2)
    cap, _, _, fresh = pipeline._paired_reading("challenger", "champion", BASE, profile2, BANK, cached)
    assert cap.index == 2 and fresh is None and not [c for c in fake.calls if c[0] == "champion"]
    # another period, another score or a different load step: measured again
    other = types.SimpleNamespace(traffic_seed="x", bank_id="bank-8")
    assert pipeline._cached_reference(calibration, "paired", other, BASE, profile2) is None
    assert pipeline._cached_reference(calibration, "paired", BANK, 0.406, profile2) is None
    assert pipeline._cached_reference(calibration, "paired_tight", BANK, BASE, profile2) is None
