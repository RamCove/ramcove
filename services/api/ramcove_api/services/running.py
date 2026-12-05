"""What a running job is doing, for people watching the dashboard: which step of how many, how long it has
run, what it is doing this minute and roughly when it should finish.

Display only. It is built from the worker's last progress event and the time the job was leased; nothing here
feeds a decision, and a dropped or late event only makes the picture a little stale.

The finish time is an estimate from typical step lengths, measured on the H100 PCIe worker on 2026-12-01 under
Profile 1.2.0. A capacity search sometimes needs more runs than usual, so the estimate can move while the job
runs, and the dashboard says so next to it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ramcove_evaluator.loadgen import CONFIRM_WINDOW_S, CTL_WINDOW_S, READING_WINDOW_S, SOAK_WINDOW_S
from ramcove_evaluator.pipeline import SCREEN_WINDOW_S
from ramcove_protocol.rules import ProfileVersion

# typical lengths (seconds)
ENGINE_START_S = 270.0  # container start, model load and warm-up
RUN_TAIL_S = 12.0  # building the prompts before a run, the last answers after its window closes
SEARCH_RUN_S = READING_WINDOW_S + RUN_TAIL_S
CONFIRM_RUN_S = CONFIRM_WINDOW_S + RUN_TAIL_S
CTL_RUN_S = ENGINE_START_S + CTL_WINDOW_S + RUN_TAIL_S  # the engine restarts at the full budget first
LIVE_RUN_S = CONFIRM_WINDOW_S + RUN_TAIL_S
SOAK_RUN_S = SOAK_WINDOW_S + RUN_TAIL_S
TYPICAL_SEARCH_RUNS = 5  # the champion's search before its confirmations
CONFIRM_RUNS = 3  # a fixed score must pass three fresh 20-minute runs
SECONDS_PER_QUESTION = 1.25  # 64 questions in flight: 100 answered in about 125 s
BUILD_AND_START_S = 420.0  # screening: the patch's isolated build, then the engine start
SMOKE_S = SCREEN_WINDOW_S + 60.0  # the smoke load, its drain and the memory check
CAPACITY_STEP_S = ENGINE_START_S + TYPICAL_SEARCH_RUNS * SEARCH_RUN_S + CONFIRM_RUNS * CONFIRM_RUN_S
MIN_LEFT_S = 30.0  # a step that runs past its typical length is still running: never show zero

WINNER_STEPS = ("memory", "short_request", "live_conversations", "soak")
FINAL_STEPS = ("short_request", "live_conversations", "soak")


def check_runs_s(profile: ProfileVersion) -> tuple[float, float, float]:
    """Typical lengths of the short-request run, the real-conversations run and the soak under this profile."""
    ctl_w, live_w, soak_w = profile.check_windows_s()
    return ENGINE_START_S + ctl_w + RUN_TAIL_S, live_w + RUN_TAIL_S, soak_w + RUN_TAIL_S


def memory_check_s(profile: ProfileVersion) -> float:
    """The memory check: an engine start at the tighter budget and the tighter-budget runs."""
    runs = profile.reading.schedules if profile.reading else 1
    return ENGINE_START_S + runs * SEARCH_RUN_S


def full_plan(profile: ProfileVersion) -> list[dict[str, Any]]:
    """The full evaluation's steps. With fast checks the cheap checks come first and it stops at a failure."""
    soak_min = round(profile.check_windows_s()[2] / 60)
    if not profile.fast_checks:
        plan = [dict(s) for s in PLANS["full"]]
        plan[2]["what"] = (
            "Only for a patch that beats the champion: memory, short requests, real conversations and a "
            f"{soak_min}-minute soak."
        )
        return plan
    ctl_min, live_min = (round(w / 60) for w in profile.check_windows_s()[:2])
    return [
        dict(PLANS["full"][0]),
        {
            "key": "memory",
            "name": "Memory check",
            "what": "Only for a patch whose reading clears the champion's score (and whose context bands hold): "
            "the same test with a 25% smaller cache. It stops here if the patch does not gain there too.",
            "conditional": True,
        },
        {
            "key": "quality",
            "name": "Question quality",
            "what": f"It answers this period's {_questions(profile)[1]:,} questions, graded against the champion.",
            "conditional": True,
        },
        {
            "key": "winner_checks",
            "name": "Final checks",
            "what": f"Short requests ({ctl_min} min), real conversations ({live_min} min) and a "
            f"{soak_min}-minute soak at 90% of its capacity.",
            "conditional": True,
        },
    ]


PLANS: dict[str, list[dict[str, Any]]] = {
    "calibration": [
        {
            "key": "champion_score",
            "name": "Full-memory score",
            "what": "The highest request rate the champion serves within the speed rule, "
            "confirmed on three fresh 20-minute runs.",
        },
        {
            "key": "champion_tight_score",
            "name": "Tighter-memory score",
            "what": "The same measurement with 75% of the cache memory.",
        },
        {
            "key": "short_request",
            "name": "Short-request check",
            "what": "Ten minutes of short requests: the baseline for the regression check.",
        },
        {
            "key": "champion_answers",
            "name": "Question-bank answers",
            "what": "The champion answers this period's questions, so every challenger is graded on the same ones.",
        },
    ],
    "screen": [
        {
            "key": "start",
            "name": "Build and start",
            "what": "The patch is built in isolation and the engine starts.",
        },
        {
            "key": "screen_questions",
            "name": "Smoke questions",
            "what": "Questions answered and graded against the champion.",
        },
        {
            "key": "smoke_load",
            "name": "Smoke load",
            "what": "Two minutes of traffic: crashes, errors, the output contract and peak memory.",
        },
    ],
    "full": [
        {
            "key": "reading",
            "name": "Capacity reading",
            "what": "The request rate steps up from the champion's score until a run misses the speed rule; "
            "if the first run misses, one run a step below measures how far below it is.",
        },
        {
            "key": "quality",
            "name": "Question quality",
            "what": "Only for a patch whose reading clears the champion's score: it answers this period's "
            "questions, graded against the champion.",
            "conditional": True,
        },
        {
            "key": "winner_checks",
            "name": "Winner checks",
            "what": "Only for a patch that beats the champion: memory, short requests, "
            "real conversations and a 60-minute soak.",
            "conditional": True,
        },
    ],
    "reproduce": [
        {
            "key": "reading",
            "name": "Capacity reading",
            "what": "A second evaluation group repeats the reading on its own worker.",
        },
    ],
}


def _questions(profile: ProfileVersion) -> tuple[int, int]:
    b = profile.question_bank
    return b.screening_long + b.screening_general, b.offline_long + b.offline_general


def step_index(stage: str, p: dict, fast: bool = False) -> int:
    """Where in its stage's plan a job is, from the step the worker last reported (0-based). ``fast``: the
    profile's fast checks order (memory, quality, final checks)."""
    step = p.get("step")
    if stage == "calibration":
        keys = [s["key"] for s in PLANS["calibration"]]
        return keys.index(step) if step in keys else 0
    if stage == "screen":
        if step != "screen_questions":
            return 0
        done, total = p.get("done"), p.get("total")
        return 2 if total and done is not None and done >= total else 1
    if stage == "full":
        if fast:
            order = {"memory": 1, "paired_reference": 1 if p.get("budget") == "tight" else 0}
            if step in order:
                return order[step]
            if step in ("quality", "champion_answers"):
                return 2
            if step in FINAL_STEPS:
                return 3
            return 0
        if step in ("quality", "champion_answers"):
            return 1
        if step in WINNER_STEPS:
            return 2
    return 0


def paired_reading_text(profile: ProfileVersion) -> str:
    """What a capacity reading does under reading rule 2.0, with the profile's own numbers."""
    rule = profile.reading
    assert rule is not None
    more = ((1 + profile.replacement.grid_step_ppm / 1e6) ** rule.load_steps - 1) * 100
    return (
        f"Paired traffic: on this period's {rule.schedules} secret schedules the patch serves the champion's own "
        f"requests {more:.1f}% faster and must keep at least the champion's share within the speed rule on every "
        "one. The champion's runs are measured once per period."
    )


def _rate(p: dict) -> str:
    return f"{(p.get('rate_milli_rps') or 0) / 1000:.3f} req/s"


def activity(stage: str, p: dict, profile: ProfileVersion) -> tuple[str, dict[str, Any]]:
    """One plain sentence for what the worker is doing this minute, and how far that activity is:
    ``{"seconds": n}`` for a timed run (it started at the last progress event) or ``{"done", "total"}``.
    The sentence leaves out what the dashboard draws as a bar (a run's length, a count of questions)."""
    step = p.get("step")
    rate = _rate(p)
    run = p.get("run")
    if step in ("champion_score", "champion_tight_score"):
        if run is None:
            return (
                f"Starting the engine, then the first run at {rate}",
                {"seconds": ENGINE_START_S + SEARCH_RUN_S},
            )
        if p.get("confirm"):
            window = p.get("window_s") or CONFIRM_WINDOW_S
            idx, of = p.get("confirm_index"), p.get("confirm_of")
            sentence = (
                f"Confirmation run {idx} of {of} at {rate}"
                if idx and of
                else f"Confirmation run at {rate} (run {run} of this step)"
            )
            return sentence, {"seconds": window + RUN_TAIL_S}
        window = p.get("window_s") or READING_WINDOW_S
        return f"Search run {run} at {rate}", {"seconds": window + RUN_TAIL_S}
    if step in ("screen_questions", "quality", "champion_answers") and p.get("total"):
        done, total = p.get("done") or 0, p["total"]
        if stage == "screen" and done >= total:
            return "Smoke load: two minutes of traffic, then the memory check", {"seconds": SMOKE_S}
        sentence = {
            "screen_questions": "Answering the smoke questions",
            "quality": "Answering this period's questions",
            "champion_answers": "The champion answers this period's questions",
        }[step]
        return sentence, {"done": done, "total": total}
    if step == "paired_reference":
        budget = " with the tighter cache budget" if p.get("budget") == "tight" else ""
        window = READING_WINDOW_S * (1 + profile.replacement.grid_step_ppm / 1e6) ** (
            profile.reading.load_steps if profile.reading else 0
        )
        return (
            f"The champion runs this period's paired schedule {run} of {p.get('runs')}{budget} at {rate}",
            {"seconds": window + RUN_TAIL_S},
        )
    if step == "reading" and p.get("runs"):
        over = p.get("over_champion_ppm") or 0
        return (
            f"Paired schedule {run} of {p['runs']} at the champion's score {over / 1e4:+.1f}% ({rate})",
            {"seconds": SEARCH_RUN_S},
        )
    if step == "reading":
        over = p.get("over_champion_ppm")
        at = "the champion's score" if not over else f"the champion's score {over / 1e4:+.1f}%"
        return (
            f"Reading {p.get('reading', 1)}, run {run} at {at} ({rate})",
            {"seconds": SEARCH_RUN_S},
        )
    if step == "memory":
        return (
            f"Memory check: tighter-memory reading, run {run} at {rate}",
            {"seconds": SEARCH_RUN_S},
        )
    ctl_run_s, live_run_s, _ = check_runs_s(profile)
    if step == "short_request":
        return f"Short-request check at {rate}", {"seconds": ctl_run_s}
    if step == "live_conversations":
        return f"Real conversations at {rate}", {"seconds": live_run_s}
    if step == "soak":
        minutes = p.get("minutes") or round(SOAK_WINDOW_S / 60)
        return f"Soak: {minutes} minutes at {rate}", {"seconds": minutes * 60 + RUN_TAIL_S}
    # nothing reported yet: the engine is starting
    if stage == "screen":
        return "Building the patch and starting the engine", {"seconds": BUILD_AND_START_S}
    return "Starting the engine", {"seconds": ENGINE_START_S}


def _left(act: dict, since_event: float) -> float:
    if "seconds" in act:
        return max(MIN_LEFT_S, act["seconds"] - since_event)
    return max(MIN_LEFT_S, (act["total"] - act["done"]) * SECONDS_PER_QUESTION)


def remaining_s(
    stage: str, p: dict, since_event: float, profile: ProfileVersion
) -> tuple[float, float | None]:
    """Seconds left (estimate) and, for an evaluation still before its winner checks, how much longer it runs
    if it wins. The current activity's own remainder plus the typical length of everything after it."""
    screening, offline = _questions(profile)
    _, act = activity(stage, p, profile)
    now_left = _left(act, since_event)
    step = p.get("step")
    fast = profile.fast_checks
    i = step_index(stage, p, fast)
    ctl_run_s, live_run_s, soak_run_s = check_runs_s(profile)
    final_s = ctl_run_s + live_run_s + soak_run_s
    winner_s = SEARCH_RUN_S + final_s
    if stage == "calibration":
        # the typical length of each step in the plan, in order
        # a new champion's answers to the offline questions are reused from its own evaluation
        asked = screening if p.get("answers_reused") else screening + offline
        lengths = [CAPACITY_STEP_S, CAPACITY_STEP_S, ctl_run_s, asked * SECONDS_PER_QUESTION]
        rest = 0.0  # what is left of the current step after the current activity
        if step in ("champion_score", "champion_tight_score"):
            run = p.get("run")
            if run is None:
                rest = (TYPICAL_SEARCH_RUNS - 1) * SEARCH_RUN_S + CONFIRM_RUNS * CONFIRM_RUN_S
            elif not p.get("confirm"):
                rest = max(0, TYPICAL_SEARCH_RUNS - run) * SEARCH_RUN_S + CONFIRM_RUNS * CONFIRM_RUN_S
            else:
                # which of the three confirmations this is, when the worker says; otherwise the middle one
                idx = p.get("confirm_index") or 2
                rest = max(0, CONFIRM_RUNS - idx) * CONFIRM_RUN_S
        elif not step:
            # nothing reported yet: the whole first step is ahead
            rest = CAPACITY_STEP_S - now_left
        return now_left + max(0.0, rest) + sum(lengths[i + 1 :]), None
    if stage == "screen":
        if i == 0:
            return now_left + screening * SECONDS_PER_QUESTION + SMOKE_S, None
        if i == 1:
            return now_left + SMOKE_S, None
        return now_left, None
    if stage == "full" and fast:
        # fast checks: memory, quality, then the final checks, each only if the one before passed; what follows
        # the current step counts toward "if it wins"
        quality_s = offline * SECONDS_PER_QUESTION
        if i == 0:
            reading_left = SEARCH_RUN_S if step else 2 * SEARCH_RUN_S
            return now_left + reading_left, memory_check_s(profile) + quality_s + final_s
        if i == 1:
            return now_left, quality_s + final_s
        if i == 2:
            return now_left, final_s
        after = {"short_request": live_run_s + soak_run_s, "live_conversations": soak_run_s}.get(
            step or "", 0.0
        )
        return now_left + after, None
    if stage == "full":
        # the reading comes first; the quality pass and the winner checks follow only a reading that clears
        # the rule, so they count toward "if it wins"
        if_cleared = offline * SECONDS_PER_QUESTION + winner_s
        if i == 0:
            if not step:
                return now_left + 2 * SEARCH_RUN_S, if_cleared
            return now_left + SEARCH_RUN_S, if_cleared
        if i == 1:
            return now_left, winner_s
        after = {
            "memory": SEARCH_RUN_S + final_s,
            "short_request": live_run_s + soak_run_s,
            "live_conversations": soak_run_s,
        }.get(step or "", 0.0)
        return now_left + after, None
    if stage == "reproduce":
        if not step:
            return now_left + 2 * SEARCH_RUN_S, None
        return now_left + SEARCH_RUN_S, None
    return now_left, None


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def running_view(
    stage: str,
    progress: dict | None,
    progress_at: datetime | None,
    started_at: datetime,
    now: datetime,
    profile: ProfileVersion,
) -> dict[str, Any]:
    """Everything the dashboard shows for one running job. ``started_at`` is when the worker leased it."""
    p = progress or {}
    plan = PLANS.get(stage) or [{"key": stage, "name": stage.replace("_", " ").capitalize(), "what": ""}]
    if stage == "full":
        plan = full_plan(profile)
    if stage == "full" and profile.reading is not None:
        plan = [{**plan[0], "what": paired_reading_text(profile)}, *plan[1:]]
    if stage == "calibration":
        screening, offline = _questions(profile)
        notes = {}
        if p.get("score_known"):
            notes["champion_score"] = "Its winning score is final: it is not measured again."
        if p.get("answers_reused"):
            notes["champion_answers"] = (
                f"Its answers to this period's {offline:,} questions are reused from its own evaluation "
                f"on this GPU; only the {screening} screening questions are asked."
            )
        plan = [{**s, "what": notes[s["key"]]} if s["key"] in notes else s for s in plan]
    i = min(step_index(stage, p, profile.fast_checks), len(plan) - 1)
    event_at = progress_at or started_at
    since_event = max(0.0, (now - event_at).total_seconds())
    sentence, act = activity(stage, p, profile)
    if "seconds" in act:
        act = {**act, "started_at": event_at}
    left, if_winner = remaining_s(stage, p, since_event, profile)
    step_started = _parse(p.get("step_started_at")) or (started_at if i == 0 else None)
    return {
        "started_at": started_at,
        "step": i + 1,
        "steps": len(plan),
        "plan": [
            {
                "key": s["key"],
                "name": s["name"],
                "what": s["what"],
                "conditional": bool(s.get("conditional")),
                "state": "done" if j < i else "current" if j == i else "next",
            }
            for j, s in enumerate(plan)
        ],
        "step_started_at": step_started,
        "now": sentence,
        "activity": act,
        "last_report_at": progress_at,
        "remaining_s": int(left),
        "finish_at": now + timedelta(seconds=left),
        "if_winner_s": int(if_winner) if if_winner else None,
    }
