"""How a running job reads on the dashboard: which step of how many, what it is doing now, how long it has run
and roughly when it ends. Display only; these pin the wording and the arithmetic of the estimate."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from ramcove_api.services import running
from ramcove_api.services.running import (
    CAPACITY_STEP_S,
    CONFIRM_RUN_S,
    CTL_RUN_S,
    MIN_LEFT_S,
    SEARCH_RUN_S,
    SECONDS_PER_QUESTION,
    SMOKE_S,
    running_view,
)

T0 = datetime(2026, 12, 1, 12, 24, 41, tzinfo=UTC)


def view(profile, stage, progress, *, event_min=None, now_min=0.0):
    event_at = None if event_min is None else T0 + timedelta(minutes=event_min)
    return running_view(stage, progress, event_at, T0, T0 + timedelta(minutes=now_min), profile)


def states(v):
    return [s["state"] for s in v["plan"]]


def test_a_calibration_in_its_confirmation_runs(profile):
    p = {"step": "champion_score", "run": 9, "rate_milli_rps": 394, "confirm": True, "window_s": 1200}
    v = view(profile, "calibration", p, event_min=106, now_min=110)
    assert (v["step"], v["steps"]) == (1, 4)
    assert [s["name"] for s in v["plan"]] == [
        "Full-memory score",
        "Tighter-memory score",
        "Short-request check",
        "Question-bank answers",
    ]
    assert states(v) == ["current", "next", "next", "next"]
    assert v["now"] == "Confirmation run at 0.394 req/s (run 9 of this step)"
    assert v["activity"] == {"seconds": 1212.0, "started_at": T0 + timedelta(minutes=106)}
    assert v["started_at"] == T0 and v["step_started_at"] == T0  # the first step began with the job
    # this run's rest, one more confirmation (the worker did not say which one this is), then the later steps
    answers = (200 + 4000) * SECONDS_PER_QUESTION
    left = (CONFIRM_RUN_S - 240) + CONFIRM_RUN_S + CAPACITY_STEP_S + CTL_RUN_S + answers
    assert v["remaining_s"] == int(left)
    assert v["finish_at"] == T0 + timedelta(minutes=110, seconds=left)
    assert v["if_winner_s"] is None


def test_the_worker_can_say_which_confirmation_it_is(profile):
    p = {"step": "champion_score", "run": 8, "rate_milli_rps": 394, "confirm": True, "window_s": 1200}
    last = view(profile, "calibration", {**p, "confirm_index": 3, "confirm_of": 3}, event_min=0)
    first = view(profile, "calibration", {**p, "confirm_index": 1, "confirm_of": 3}, event_min=0)
    assert last["now"] == "Confirmation run 3 of 3 at 0.394 req/s"
    assert first["remaining_s"] - last["remaining_s"] == int(2 * CONFIRM_RUN_S)


def test_a_search_run_and_the_engine_start(profile):
    search = view(
        profile, "calibration", {"step": "champion_score", "run": 4, "rate_milli_rps": 458}, event_min=0
    )
    assert search["now"] == "Search run 4 at 0.458 req/s"
    start = view(profile, "calibration", {"step": "champion_score", "rate_milli_rps": 500}, event_min=0)
    assert start["now"] == "Starting the engine, then the first run at 0.500 req/s"
    # starting adds the engine start and one more search run to what a run-4 search has left
    assert start["remaining_s"] > search["remaining_s"]


def test_later_calibration_steps(profile):
    ctl = view(profile, "calibration", {"step": "short_request", "rate_milli_rps": 788}, event_min=0)
    assert (ctl["step"], states(ctl)) == (3, ["done", "done", "current", "next"])
    assert ctl["step_started_at"] is None  # not the first step, and the API did not stamp it
    answers = {"step": "champion_answers", "done": 1200, "total": 4000, "step_started_at": T0.isoformat()}
    a = view(profile, "calibration", answers, event_min=0)
    assert (a["step"], states(a)) == (4, ["done", "done", "done", "current"])
    assert a["now"] == "The champion answers this period's questions"
    assert a["activity"] == {"done": 1200, "total": 4000}
    assert a["remaining_s"] == int(2800 * SECONDS_PER_QUESTION)
    assert a["step_started_at"] == T0


def test_a_run_past_its_usual_length_never_shows_zero(profile):
    p = {"step": "champion_tight_score", "run": 3, "rate_milli_rps": 300}
    v = view(profile, "calibration", p, event_min=0, now_min=60)
    assert v["remaining_s"] >= MIN_LEFT_S


def test_screening_steps(profile):
    start = view(profile, "screen", None)
    assert (start["step"], start["steps"]) == (1, 3)
    assert start["now"] == "Building the patch and starting the engine"
    q = view(profile, "screen", {"step": "screen_questions", "done": 100, "total": 200}, event_min=0)
    assert (q["step"], q["now"]) == (2, "Answering the smoke questions")
    assert q["remaining_s"] == int(100 * SECONDS_PER_QUESTION + SMOKE_S)
    smoke = view(profile, "screen", {"step": "screen_questions", "done": 200, "total": 200}, event_min=0)
    assert (smoke["step"], states(smoke)) == (3, ["done", "done", "current"])
    assert smoke["now"].startswith("Smoke load")


def test_an_evaluation_reads_capacity_first_and_names_the_rest_as_conditional(profile):
    r = view(
        profile,
        "full",
        {"step": "reading", "reading": 1, "run": 2, "rate_milli_rps": 410, "over_champion_ppm": 30000},
        event_min=0,
    )
    assert (r["step"], r["steps"]) == (1, 3)
    assert [s["key"] for s in r["plan"]] == ["reading", "quality", "winner_checks"]
    assert [s["conditional"] for s in r["plan"]] == [False, True, True]
    assert (
        r["if_winner_s"] and r["if_winner_s"] > 3600
    )  # quality and the winner checks follow a winning reading
    q = view(profile, "full", {"step": "quality", "done": 2300, "total": 4000}, event_min=0)
    assert q["step"] == 2
    assert q["if_winner_s"] and q["if_winner_s"] > 3600  # the winner checks follow if quality passes
    assert r["now"] == "Reading 1, run 2 at the champion's score +3.0% (0.410 req/s)"
    soak = view(profile, "full", {"step": "soak", "rate_milli_rps": 360, "minutes": 60}, event_min=0)
    assert (soak["step"], soak["if_winner_s"]) == (3, None)
    assert soak["now"] == "Soak: 60 minutes at 0.360 req/s"


def test_a_reproduction_is_one_step(profile):
    v = view(
        profile, "reproduce", {"step": "reading", "reading": 1, "run": 1, "rate_milli_rps": 400}, event_min=0
    )
    assert (v["step"], v["steps"]) == (1, 1)
    assert v["remaining_s"] == int(SEARCH_RUN_S + SEARCH_RUN_S)


@pytest.mark.parametrize("stage", list(running.PLANS))
def test_every_stage_reads_before_its_first_report(profile, stage):
    v = view(profile, stage, None)
    assert v["step"] == 1 and v["now"] and v["remaining_s"] > 0
    assert v["finish_at"] > T0


def test_a_calibration_that_reuses_the_champions_answers_asks_only_the_screening_questions(profile):
    p = {"step": "short_request", "rate_milli_rps": 788}
    full = view(profile, "calibration", p, event_min=0, now_min=1)
    reused = view(profile, "calibration", {**p, "answers_reused": 1}, event_min=0, now_min=1)
    offline = profile.question_bank.offline_long + profile.question_bank.offline_general
    assert full["remaining_s"] - reused["remaining_s"] == pytest.approx(offline * SECONDS_PER_QUESTION, abs=1)
    assert [s["name"] for s in reused["plan"]] == [s["name"] for s in full["plan"]]
    assert "reused from its own evaluation" in reused["plan"][3]["what"]
    assert "reused" not in full["plan"][3]["what"]


def test_a_calibration_that_keeps_the_winning_score_says_so(profile):
    p = {"step": "champion_tight_score", "run": 1, "rate_milli_rps": 315, "score_known": 1}
    v = view(profile, "calibration", p, event_min=0, now_min=1)
    assert states(v)[0] == "done" and "final" in v["plan"][0]["what"]
