"""Evaluation stages executed by a worker inside an isolation provider.

With the simulated provider these stages run the protocol's real procedures (task generation, grading,
open-loop schedules, gates, grid readings against the champion's fixed score, quality and memory evidence)
against the coarse ``SimulatedStack`` model, and every result carries ``simulated: true``. With a real-engine
provider the same stages run against a running engine (``realengine.RealStack``) and results carry
``simulated: false``; ``_run`` and ``_outcomes`` choose the path from the stack.

GPU time is accounted in centi-GPU-hours with the planning run lengths of Appendix B: one rate of a reading
(engine start, warm-up, an 8-minute window, drain) is 0.36 h, the short-request control 0.31 h, the multi-turn
run 0.56 h, the soak 1 h. Screening is 10 minutes of GPU time.

Questions come from the operator's question bank for the period (``bank.py``): every evaluation in a period
answers the same screening and quality questions, the champion answers each bank once per worker, and each
capacity reading mixes the bank's traffic with its own drand seed.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import asdict

from ramcove_protocol.canonical import record_hash
from ramcove_protocol.rules import ProfileVersion
from ramcove_protocol.scoring import (
    Decision,
    GateSet,
    PairedQuality,
    QualityEvidence,
    Reading,
    quality_verdict,
    replacement_decision,
)

from .bank import Bank, pack_outcomes, unpack_outcomes
from .capacity import CONFIRM_RUNS, CapacityResult, confirmed_capacity, reading_capacity
from .loadgen import (
    CONFIRM_WINDOW_S,
    CTL_WINDOW_S,
    READING_WINDOW_S,
    SOAK_WINDOW_S,
    accuracy_gate,
    accuracy_under_load,
    pooled_gates,
    run_once,
)
from .progress import Reporter, send
from .realengine import EngineStartFailed
from .target import StackParams
from .taskgen import POSITIONS, grade, seed_manifest


class CalibrationMissing(RuntimeError):
    """Infrastructure-side failure: it never counts against the miner."""


REFERENCE = StackParams("ramcove-quality-reference-16bit", base_accuracy_bp=9100)


def _sim(stack) -> bool:
    """Simulated stacks are ``StackParams``; a real-engine stack says ``simulated = False``."""
    return getattr(stack, "simulated", True)


def _run(
    stack,
    seed: str,
    rps: float,
    gates,
    budget_gib: float = 32.0,
    window_s: float | None = None,
    live: bool = False,
    ctl: bool = False,
    speedup: float = 1.0,
):
    kw: dict = {} if window_s is None else {"window_s": window_s}
    if speedup != 1.0:
        kw["speedup"] = speedup
    if _sim(stack):
        return run_once(stack, seed, rps, gates, budget_gib=budget_gib, live=live, ctl=ctl, **kw)
    return stack.run(seed, rps, gates, budget_gib=budget_gib, live=live, ctl=ctl, **kw)


def _resident_gain(params, champion_calibration: dict) -> float:
    """External accounting of resumable idle conversations. Simulated: the stack's model. Real: the cache size
    (tokens) the candidate's engine reports at the full budget over the champion's, minus one."""
    if _sim(params):
        return (params.usable_factor / params.kv_factor) * (1 + params.retention_bonus) - 1
    champ = champion_calibration.get("kv_tokens") or 0
    return (params.kv_tokens / champ - 1) if (champ and params.kv_tokens) else 0.0


FULL_BUDGET_GIB, TIGHT_BUDGET_GIB = 32.0, 24.0
RUN_CENTI, CTL_CENTI, LIVE_CENTI, SOAK_CENTI = 36, 31, 56, 100  # a reading's rate, P-ctl, P-live, the soak
SCREEN_CENTI = 17  # engine start (at most 5 minutes), 200 questions sent in parallel, memory check
SCREEN_WINDOW_S = 120.0  # the smoke load that shows crashes, errors and a broken output contract
QUALITY_CENTI, CHECK_CENTI = (
    75,
    25,
)  # the challenger answers the bank's 4,000 questions; the GPU check and reset
CHAMPION_ANSWERS_CENTI = (
    75  # the champion answers a bank once per worker, when crowned or when the bank rotates
)
SCREENING_ANSWERS_CENTI = (
    4  # only the 200 screening questions, when a new champion's other answers are reused
)
BASELINES_CENTI = 288  # only the tighter-budget score and P-ctl: the champion's own score is known
CALIBRATION_CENTI = (
    576  # the champion's fixed score on one worker: search and confirmation, tight budget, P-ctl
)


def _answer(params: StackParams, item, seed: str) -> str | None:
    """Deterministic simulated answer: correct with the stack's group accuracy (item-level, reproducible)."""
    acc = params.base_accuracy_bp - params.accuracy_loss_bp.get(item.group, 0)
    h = int(hashlib.sha256(f"{seed}:{item.item_id}:{params.name}".encode()).hexdigest()[:8], 16) % 10_000
    # shared difficulty term makes stacks agree on most items, as real models do
    shared = int(hashlib.sha256(f"{seed}:{item.item_id}:difficulty".encode()).hexdigest()[:8], 16) % 10_000
    correct = shared < acc if h % 10 else h < acc
    return item.answer if correct else "wrong"


def _outcomes(
    params: StackParams,
    items,
    seed: str,
    on_progress: Reporter | None = None,
    step: str = "questions",
) -> tuple[int, ...]:
    if not _sim(params):
        return params.outcomes(items, on_progress, step)
    out = []
    for i, item in enumerate(items, 1):
        out.append(int(grade(item, _answer(params, item, seed))))
        if on_progress and (i % 100 == 0 or i == len(items)):
            send(on_progress, step, done=i, total=len(items))
    return tuple(out)


def champion_answers(
    champion: StackParams, bank: Bank, on_progress: Reporter | None = None, known_offline: str | None = None
) -> dict:
    """The champion's right/wrong per bank question, kept in the worker's calibration record for the period.
    ``known_offline``: its answers to the offline questions, already measured in its own evaluation (see
    ``reusable_offline``); then only the screening questions are asked, and they report the progress."""
    if known_offline:
        screening = _outcomes(champion, bank.screening, bank.answer_seed, on_progress, "champion_answers")
        return {"bank_id": bank.bank_id, "screening": pack_outcomes(screening), "offline": known_offline}
    return {
        "bank_id": bank.bank_id,
        "screening": pack_outcomes(_outcomes(champion, bank.screening, bank.answer_seed)),
        "offline": pack_outcomes(
            _outcomes(champion, bank.offline, bank.answer_seed, on_progress, "champion_answers")
        ),
    }


def reusable_offline(known: dict | None, bank: Bank) -> str | None:
    """A new champion's answers to this period's offline questions, from its own evaluation. They are the same
    questions with the same answer seed, from the same artifact under the same profile, so its calibration
    does not ask them again. Only for this bank: after a rotation the questions differ."""
    if not known or known.get("bank_id") != bank.bank_id or not known.get("offline"):
        return None
    try:
        size = len(base64.b64decode(known["offline"], validate=True))
    except (ValueError, TypeError):
        return None
    # exactly one bit per question of this bank, or it is not a packing of these answers: ask them
    return known["offline"] if size == (len(bank.offline) + 7) // 8 else None


def _packed_for(packed: str | None, count: int) -> bool:
    """One bit per question, exactly: a packing of ``count`` answers."""
    try:
        return bool(packed) and len(base64.b64decode(packed, validate=True)) == (count + 7) // 8
    except (ValueError, TypeError):
        return False


def _cached_answers(calibration: dict | None, bank: Bank) -> dict | None:
    """The champion's saved answers for this bank. Same bank id is not enough: a profile version with another
    number of questions builds another bank under the same id, so the packing must fit this bank's questions."""
    cached = (calibration or {}).get("answers")
    if not cached or cached.get("bank_id") != bank.bank_id:
        return None
    if not _packed_for(cached.get("offline"), len(bank.offline)):
        return None
    if "screening" in cached and not _packed_for(cached.get("screening"), len(bank.screening)):
        return None
    return cached


def _screening_answers(calibration: dict | None, bank: Bank) -> dict | None:
    """The champion's saved answers to this bank's screening questions: from its full answers or from an earlier
    screening in the period. The packing must fit this bank's screening questions."""
    for key in ("answers", "screening_answers"):
        c = (calibration or {}).get(key)
        if c and c.get("bank_id") == bank.bank_id and _packed_for(c.get("screening"), len(bank.screening)):
            return c
    return None


def screen(
    params: StackParams,
    champion: StackParams,
    profile: ProfileVersion,
    seed: str,
    bank: Bank,
    calibration: dict | None = None,
    on_progress: Reporter | None = None,
) -> dict:
    """Screening. The champion answers the period's screening questions once per worker per period, before the
    candidate's engine starts, so the candidate's answers and its load check share one engine start; the result
    carries the champion's answers back so later screenings in the period reuse them."""
    fresh = None
    if _screening_answers(calibration, bank) is None and not params.screen_failure:
        answered = _outcomes(champion, bank.screening, bank.answer_seed, on_progress, "champion_answers")
        fresh = {"bank_id": bank.bank_id, "screening": pack_outcomes(answered)}
        calibration = {**(calibration or {}), "screening_answers": fresh}
    out = _screen(params, champion, profile, seed, bank, calibration, on_progress)
    if fresh:
        out["champion_screening_answers"] = fresh
    return out


def _screen(
    params: StackParams,
    champion: StackParams,
    profile: ProfileVersion,
    seed: str,
    bank: Bank,
    calibration: dict | None = None,
    on_progress: Reporter | None = None,
) -> dict:
    checks = []
    if params.screen_failure:
        return {
            "stage": "screen",
            "decisive_failure": params.screen_failure,
            "simulated": _sim(params),
            "explanation": {
                "build_failure": "The patch did not build on two clean isolated builds.",
                "no_start": "The engine did not start within 5 minutes.",
            }.get(params.screen_failure, params.screen_failure),
            "checks": ["isolated build"],
            "gpu_centi": 10,
        }
    checks.append("isolated build: ok")
    if params.exceeds_memory_ceiling:
        return {
            "stage": "screen",
            "decisive_failure": "memory_ceiling",
            "simulated": _sim(params),
            "gpu_centi": 20,
            "explanation": "Peak GPU memory exceeded the profile ceiling at low load.",
            "checks": checks,
        }
    items = bank.screening
    try:
        cand_each = _outcomes(params, items, bank.answer_seed, on_progress, "screen_questions")
    except EngineStartFailed as e:
        return {
            "stage": "screen",
            "decisive_failure": "no_start",
            "simulated": False,
            "explanation": f"The engine did not start: {str(e)[:300]}",
            "checks": checks,
            "gpu_centi": 10,
        }
    cached = _screening_answers(calibration, bank)
    champ_each = (
        unpack_outcomes(cached["screening"], len(items))
        if cached
        else _outcomes(champion, items, bank.answer_seed)
    )
    cand, champ = sum(cand_each), sum(champ_each)
    gap_bp = (champ - cand) * 10_000 // len(items)
    # a paired gap on 200 items is noisy, so screening rejects only a gap that is also four standard
    # errors wide: the discordant pairs are what carry the information
    worse = sum(1 for c, h in zip(cand_each, champ_each, strict=True) if h and not c)
    better = sum(1 for c, h in zip(cand_each, champ_each, strict=True) if c and not h)
    se_wide = (worse - better) >= 4 * ((worse + better) ** 0.5)
    checks.append(
        f"smoke accuracy: {cand}/{len(items)} (champion {champ}/{len(items)}; "
        f"{worse} worse and {better} better of the pairs that differ)"
    )
    if gap_bp > 1500 and se_wide:
        return {
            "stage": "screen",
            "decisive_failure": "gross_accuracy",
            "simulated": _sim(params),
            "gpu_centi": SCREEN_CENTI,
            "explanation": f"Smoke accuracy is {gap_bp / 100:.1f} points below the champion (decisive limit 15).",
            "checks": checks,
        }
    # the questions are sent as load, not only graded: this is where a crash, a flood of errors or a
    # broken output contract shows up. Speed is still not judged.
    smoke_rate = max(0.1, (calibration or {}).get("capacity_milli_rps", 500) / 1000 * 0.5)
    logs, _ = _run(params, f"{seed}:smoke", smoke_rate, profile.latency, window_s=SCREEN_WINDOW_S)
    offered = max(1, len(logs))
    bad = sum(1 for x in logs if x.status in ("errored", "rejected", "timed_out"))
    finished = [x for x in logs if x.e2e_ms is not None]
    broken = sum(1 for x in finished if not x.contract_ok)
    for failure, count, total, what in (
        ("errors", bad, offered, "errored, were rejected or timed out"),
        ("output_contract", broken, max(1, len(finished)), "did not meet the output contract"),
    ):
        if count * 100 > 5 * total:
            return {
                "stage": "screen",
                "decisive_failure": failure,
                "simulated": _sim(params),
                "gpu_centi": SCREEN_CENTI,
                "explanation": f"{count} of {total} requests {what} (decisive limit 5%).",
                "checks": checks,
            }
    checks.append(
        f"under load: {offered - bad}/{offered} completed, {len(finished) - broken} met the output contract"
    )
    if params.exceeds_memory_ceiling:  # a real engine's peak is only known once it has served load
        return {
            "stage": "screen",
            "decisive_failure": "memory_ceiling",
            "simulated": _sim(params),
            "gpu_centi": SCREEN_CENTI,
            "explanation": "Peak GPU memory exceeded the profile ceiling under the screening load.",
            "checks": checks,
        }
    checks.append("memory ceiling: ok (speed is not judged here)")
    return {
        "stage": "screen",
        "decisive_failure": None,
        "simulated": _sim(params),
        "gpu_centi": SCREEN_CENTI,
        "checks": checks,
        # private: if it is crowned, these become its screening answers for this bank
        "candidate_answers": {"bank_id": bank.bank_id, "screening": pack_outcomes(cand_each)},
    }


def _capacity(
    params: StackParams,
    base_rps: float,
    profile: ProfileVersion,
    seed: str,
    budget: float,
    on_progress: Reporter | None = None,
    step: str | None = None,
):
    runs: dict[str, object] = {}

    def run(rate: float, label: str) -> bool:
        # the champion's score is confirmed on full 20-minute windows; the search itself uses reading windows
        window = CONFIRM_WINDOW_S if label.startswith("confirm") else None
        if step:
            # which of the confirmation runs at this rate, for people watching ("confirmation 2 of 3")
            which = (
                {"confirm_index": int(label.rsplit("-", 1)[1]) + 1, "confirm_of": CONFIRM_RUNS}
                if window
                else {}
            )
            send(
                on_progress,
                step,
                run=len(runs) + 1,
                rate_milli_rps=int(rate * 1000),
                confirm=window is not None,
                window_s=int(window or READING_WINDOW_S),
                **which,
            )
        logs, g = _run(
            params,
            f"{seed}:{label}",
            rate,
            profile.latency,
            budget_gib=budget,
            **({"window_s": window} if window else {}),
        )
        runs[f"{label}@{rate:.4f}"] = logs
        return g.passed

    return confirmed_capacity(base_rps, profile.replacement, run), runs


def _confirmation_accuracy(runs: dict) -> dict:
    """What the champion answered under load while its score was confirmed. A challenger's runs are set
    against this, so neither side is graded on questions the other never saw."""
    confirmed = [logs for label, logs in runs.items() if label.startswith("confirm")]
    correct, offered = accuracy_under_load(confirmed)
    return {"correct": correct, "offered": offered}


def _fixed_score(
    champion: StackParams,
    start_rps: float,
    profile: ProfileVersion,
    seed: str,
    budget: float,
    on_progress: Reporter | None = None,
    step: str | None = None,
):
    """The champion's score is recorded once and every challenger is compared with it, so it must not come back
    empty. The grid reaches only about 22% below its starting rate; if nothing confirms, search again from a
    quarter lower, twice at most."""
    runs: dict = {}
    for attempt in range(3):
        start = start_rps * 0.75**attempt
        cap, runs = _capacity(
            champion,
            start,
            profile,
            seed + (f":retry{attempt}" if attempt else ""),
            budget,
            on_progress,
            step,
        )
        if cap.capacity_rps:
            break
    return cap, runs


def calibrate(
    champion: StackParams,
    profile: ProfileVersion,
    seed: str,
    base_rps: float,
    bank: Bank,
    on_progress: Reporter | None = None,
    known_answers: dict | None = None,
    known_score_rps: float | None = None,
) -> dict:
    """The champion's baselines on this worker: its score at the full and the tighter cache budget, its
    short-request baseline and its answers to the current bank (refreshed when the bank rotates).

    Only version 0, the tuned baseline, has its full-budget score measured here (a search confirmed by three
    fresh runs): every later champion's score is the score it won with, final. ``known_score_rps`` is that
    score; then the full-budget search is skipped, and only the baselines its own evaluation did not measure
    are measured (the worker that judged a winner gets them from its winner checks and needs no calibration).
    ``known_answers``: the answers it gave in its own evaluation (``{"bank_id", "offline"}``), reused for this
    bank instead of asking the questions again."""
    seed = f"{bank.traffic_seed}:{seed}"
    known_offline = reusable_offline(known_answers, bank)
    # the dashboard leaves the reused questions (and a skipped search) out of the time left
    flags = {"answers_reused": 1} if known_offline else {}
    cap_runs: dict = {}
    if known_score_rps:
        cap = CapacityResult(known_score_rps, 0, "winning_score", 0, ())
        flags["score_known"] = 1
    else:
        send(on_progress, "champion_score", rate_milli_rps=int(base_rps * 1000), **flags)
        cap, cap_runs = _fixed_score(
            champion, base_rps, profile, seed, FULL_BUDGET_GIB, on_progress, "champion_score"
        )
    send(
        on_progress,
        "champion_tight_score",
        rate_milli_rps=int((cap.capacity_rps or base_rps) * 800),
        **flags,
    )
    # the smaller cache budget can only lower capacity, so search just below the full-budget score
    tight, _ = _fixed_score(
        champion,
        (cap.capacity_rps or base_rps) * 0.8,
        profile,
        seed + ":tight",
        TIGHT_BUDGET_GIB,
        on_progress,
        "champion_tight_score",
    )
    ctl_rate = max(0.2, cap.capacity_rps * 2.0)
    send(on_progress, "short_request", rate_milli_rps=int(ctl_rate * 1000))
    _, ctl = _run(champion, seed + ":pctl", ctl_rate, profile.latency, ctl=True, window_s=CTL_WINDOW_S)
    return {
        "stage": "calibration",
        "simulated": _sim(champion),
        "champion": champion.name,
        "capacity_milli_rps": int(cap.capacity_rps * 1000),
        "flag": cap.flag,
        "tight_capacity_milli_rps": int(tight.capacity_rps * 1000),
        "pctl": {
            "rate_milli_rps": int(ctl_rate * 1000),
            "attainment_bp": ctl.attainment_bp,
            "errored_or_rejected": ctl.errored_or_rejected,
        },
        "answers": champion_answers(champion, bank, on_progress, known_offline),
        "answers_reused": bool(known_offline),
        "score_known": bool(known_score_rps),
        # what it answered under load while its score was confirmed; a known score has no confirmation runs
        **({"under_load": _confirmation_accuracy(cap_runs)} if cap_runs else {}),
        **(
            {}
            if _sim(champion)
            else {
                "kv_tokens": champion.kv_tokens,
                "peak_gpu_mib": champion.peak_seen_mib,
                "start_peak_gpu_mib": champion.start_peak_mib,
            }
        ),
        "gpu_centi": (BASELINES_CENTI if known_score_rps else CALIBRATION_CENTI)
        + (SCREENING_ANSWERS_CENTI if known_offline else CHAMPION_ANSWERS_CENTI),
    }


def _reading(
    params: StackParams,
    base: float,
    profile: ProfileVersion,
    seed: str,
    budget: float,
    on_progress: Reporter | None = None,
    step: str = "reading",
    reading: int = 1,
    down_steps: int = 0,
):
    runs: dict[str, list] = {}

    def run(rate: float, label: str) -> bool:
        send(
            on_progress,
            step,
            reading=reading,
            run=len(runs) + 1,
            rate_milli_rps=int(rate * 1000),
            over_champion_ppm=int(round((rate / base - 1) * 1e6)) if base > 0 else None,
        )
        logs, g = _run(params, f"{seed}:{label}", rate, profile.latency, budget_gib=budget)
        runs[label] = logs
        return g.passed

    cap = reading_capacity(base, profile.replacement, run, down_steps)
    return cap, runs


# After a first run that fails at the champion's own score, one more run 3% lower (about 8 minutes) gives a
# challenger close to the champion a measured score instead of "below champion"; further down is not measured.
READING_DOWN_STEPS = 1


def _reading_record(cap, base: float) -> dict:
    return {
        "challenger_milli_rps": int(cap.capacity_rps * 1000),
        "champion_milli_rps": int(base * 1000),
        "grid_index": cap.index,
        "flag": cap.flag,
        "runs": cap.runs,
        "trace": cap.trace,
    }


# ------------------------------------------------------------------ reading rule 2.0: paired traffic


def _run_summary(g) -> dict:
    return {
        "attainment_bp": g.attainment_bp,
        "offered": g.offered,
        "errored_or_rejected": g.errored_or_rejected,
        "drained_ok": g.drained_ok,
        "ceiling_ok": g.ceiling_ok,
    }


def _cached_reference(
    calibration: dict | None, key: str, bank: Bank, base: float, profile: ProfileVersion
) -> dict | None:
    """The champion's runs on this period's paired schedules at ``base`` (kept under ``key`` with this worker's
    calibration: "paired" at the full cache budget, "paired_tight" at the tighter one), if already measured."""
    ref = (calibration or {}).get(key)
    rule = profile.reading
    if not ref or rule is None:
        return None
    same = (
        ref.get("bank_id") == bank.bank_id
        and ref.get("base_milli_rps") == int(base * 1000)
        and ref.get("load_steps") == rule.load_steps
        and len(ref.get("schedules") or []) >= rule.schedules
    )
    return ref if same else None


def _holds(ch: dict, champ: dict, gates) -> bool:
    """The challenger, at the higher load, keeps at least the champion's share of requests within the limits on
    the same requests, leaves nothing unfinished, stays under the memory ceiling, and has no more errored,
    rejected or timed-out requests than the run's limit allows (or than the champion had)."""
    errors_ok = (
        ch["errored_or_rejected"] * 10_000 <= gates.max_error_bp * max(1, ch["offered"])
        or ch["errored_or_rejected"] <= champ["errored_or_rejected"]
    )
    return (
        ch["attainment_bp"] >= champ["attainment_bp"] and ch["drained_ok"] and ch["ceiling_ok"] and errors_ok
    )


def _paired_reading(
    params: StackParams,
    champion: StackParams,
    base: float,
    profile: ProfileVersion,
    bank: Bank,
    reference: dict | None,
    budget_gib: float = FULL_BUDGET_GIB,
    on_progress: Reporter | None = None,
    step: str = "reading",
):
    """Reading rule 2.0. The period's paired schedules come from the bank's secret traffic seed, so every
    challenger in the period, and the champion, run the very same requests. The champion runs each schedule once
    at ``base`` (its fixed score at this cache budget), kept with this worker's calibration for the rest of the
    period; the challenger runs it ``load_steps`` grid steps faster and must hold the champion's share on every
    schedule. It stops at the first schedule it does not hold.

    Returns (CapacityResult, run logs by label, the reading record, the champion's reference if measured now)."""
    rule = profile.reading
    assert rule is not None
    factor = (1 + profile.replacement.grid_step_ppm / 1e6) ** rule.load_steps
    seeds = [f"{bank.traffic_seed}:paired:{j}" for j in range(rule.schedules)]
    ref, fresh = reference, None
    if ref is None:
        schedules = []
        for j, s in enumerate(seeds):
            send(
                on_progress,
                "paired_reference",
                run=j + 1,
                runs=len(seeds),
                rate_milli_rps=int(base * 1000),
                budget="tight" if budget_gib < FULL_BUDGET_GIB else "full",
            )
            _, g = _run(
                champion, s, base, profile.latency, budget_gib=budget_gib, window_s=READING_WINDOW_S * factor
            )
            schedules.append(_run_summary(g))
        ref = fresh = {
            "bank_id": bank.bank_id,
            "base_milli_rps": int(base * 1000),
            "load_steps": rule.load_steps,
            "schedules": schedules,
        }
    runs: dict[str, list] = {}
    trace: list[tuple[int, bool]] = []
    details = []
    held_all = True
    for j, s in enumerate(seeds):
        send(
            on_progress,
            step,
            reading=1,
            run=j + 1,
            runs=len(seeds),
            rate_milli_rps=int(base * factor * 1000),
            over_champion_ppm=int(round((factor - 1) * 1e6)),
        )
        logs, g = _run(params, s, base, profile.latency, budget_gib=budget_gib, speedup=factor)
        label = f"reading-run{j}"
        runs[label] = logs
        ch, champ = _run_summary(g), ref["schedules"][j]
        held = _holds(ch, champ, profile.latency)
        trace.append((rule.load_steps, held))
        details.append(
            {
                "schedule": j + 1,
                "champion_attainment_bp": champ["attainment_bp"],
                "challenger_attainment_bp": ch["attainment_bp"],
                "challenger_errored_or_rejected": ch["errored_or_rejected"],
                "held": held,
            }
        )
        if not held:
            held_all = False
            break
    cap = CapacityResult(
        base * factor if held_all else 0.0,
        rule.load_steps if held_all else None,
        "paired" if held_all else "paired_not_held",
        len(trace),
        tuple(trace),
        "reading-run" if held_all else None,
    )
    record = {**_reading_record(cap, base), "rule": "2.0", "paired": details}
    if held_all:  # the load it held, to the nearest milli-req/s (not truncated, so +6.09% reads as such)
        record["challenger_milli_rps"] = round(base * factor * 1000)
    return cap, runs, record, fresh


def _memory_evidence(
    params: StackParams,
    cap_rps: float,
    profile: ProfileVersion,
    seed: str,
    champion_calibration: dict,
    on_progress: Reporter | None = None,
    champion: StackParams | None = None,
    bank: Bank | None = None,
) -> tuple[dict, int]:
    """Winner check. The challenger's reading under a 25% smaller cache budget, set against the champion's
    fixed score at that budget: the gain must still exceed the replacement margin (ADR 0007). A reading that
    does not clear it gets one more with fresh traffic, because one run failing on noise must not decide a
    winner's fate; either reading may pass. External accounting of resumable idle conversations must also
    improve by the margin, and that probe, not the tighter reading, is what rejects compute-only speedups."""
    tight_base = champion_calibration.get("tight_capacity_milli_rps", 0) / 1000
    delta_ppm = profile.replacement.delta_ppm
    if tight_base <= 0:
        return {"passed": False, "tight_measured": False, "margin_ppm": delta_ppm}, 0
    readings, runs = [], 0
    paired_extra: dict = {}
    if profile.reading_rule == "2.0" and champion is not None and bank is not None:
        # rule 2.0: the tighter budget is judged on the same paired schedules as the reading
        tight, _, record, fresh = _paired_reading(
            params,
            champion,
            tight_base,
            profile,
            bank,
            _cached_reference(champion_calibration, "paired_tight", bank, tight_base, profile),
            TIGHT_BUDGET_GIB,
            on_progress,
            step="memory",
        )
        runs += tight.runs + (len(fresh["schedules"]) if fresh else 0)
        readings.append(
            Reading("tight", 0, record["challenger_milli_rps"], record["champion_milli_rps"], "").gain_ppm()
        )
        paired_extra = {"tight_paired": record["paired"], "champion_paired_tight": fresh}
    for n in range(0 if paired_extra else 2):
        tight, _ = _reading(
            params,
            tight_base,
            profile,
            f"{seed}:tight{n or ''}",
            TIGHT_BUDGET_GIB,
            on_progress,
            step="memory",
            reading=n + 1,
        )
        runs += tight.runs
        record = _reading_record(tight, tight_base)
        readings.append(
            Reading("tight", 0, record["challenger_milli_rps"], record["champion_milli_rps"], "").gain_ppm()
        )
        if readings[-1] > delta_ppm:
            break
    tight_gain_ppm = max(readings)
    resident_gain = _resident_gain(params, champion_calibration)
    accounting_ok = resident_gain * 1e6 >= delta_ppm
    tight_ok = tight_gain_ppm > delta_ppm
    rate = max(cap_rps * 0.8, 0.1)
    logs, _ = _run(params, seed + ":acct", rate, profile.latency)
    q = [x for x in logs if x.status == "qualified"]
    recompute = sum(x.recomputed_prefill_tokens for x in logs) / max(1, len(q))
    return {
        "tight_budget_gain_ppm": tight_gain_ppm,
        "tight_readings_ppm": readings,
        "tight_measured": True,
        "tight_ok": tight_ok,
        "margin_ppm": delta_ppm,
        "tight_capacity_milli_rps": {
            "challenger": int(tight_base * (1 + tight_gain_ppm / 1e6) * 1000) if tight_gain_ppm > -1e6 else 0,
            "champion_fixed_score": int(tight_base * 1000),
        },
        "external_resident_capacity_gain_ppm": int(resident_gain * 1e6),
        "recomputed_prefill_tokens_per_qualified": round(recompute),
        "accounting_ok": accounting_ok,
        "passed": tight_ok and accounting_ok,
        **paired_extra,
        "limits": "Diagnostic evidence only; it does not prove that the gain was caused by memory. "
        "Validate the diagnostics against known memory and compute-only methods before trusting them.",
    }, RUN_CENTI * (runs + 1)


def _quality(
    result: dict,
    params: StackParams,
    champion: StackParams,
    profile: ProfileVersion,
    champion_calibration: dict,
    bank: Bank,
    on_progress: Reporter | None,
):
    """Question quality: the challenger answers this period's questions, graded against the champion's answers
    to the same questions and the frozen reference. Writes ``quality``, ``candidate_answers`` and (when they had
    to be asked now) ``champion_answers`` into ``result``; returns the verdict and the GPU time used."""
    items = bank.offline
    cand = _outcomes(params, items, bank.answer_seed, on_progress, "quality")
    cached = _cached_answers(champion_calibration, bank)
    fresh_answers = None if cached else champion_answers(champion, bank, on_progress)
    champ = unpack_outcomes((cached or fresh_answers)["offline"], len(items))
    # the frozen reference's answers ship with the bank: the operator computes them once per period
    # real engines: the frozen reference is the tuned baseline itself (16-bit cache), so its answers are
    # the champion v0's; the simulator keeps its own reference model
    ref = _outcomes(REFERENCE, items, bank.answer_seed) if _sim(params) else champ
    groups = POSITIONS + ["general"]
    vs_ch, vs_ref, acc = [], [], {}
    for g in ["overall"] + groups:
        idx = [i for i, it in enumerate(items) if g == "overall" or it.group == g]
        vs_ch.append(PairedQuality(g, tuple(cand[i] for i in idx), tuple(champ[i] for i in idx)))
        vs_ref.append(PairedQuality(g, tuple(cand[i] for i in idx), tuple(ref[i] for i in idx)))
        acc[g] = sum(cand[i] for i in idx) * 10_000 // len(idx)
    qv = quality_verdict(QualityEvidence(vs_ch, vs_ref, acc, params.length_ratio_bp), profile.quality)
    result["quality"] = {
        "passed": qv.passed,
        "reasons": list(qv.reasons),
        "details": qv.details,
        "accuracy_bp": acc,
    }
    if fresh_answers:
        result["champion_answers"] = fresh_answers
    # this submission's own answers, private: if it is crowned, its calibration reuses them
    result["candidate_answers"] = {"bank_id": bank.bank_id, "offline": pack_outcomes(cand)}
    return qv, QUALITY_CENTI + (CHAMPION_ANSWERS_CENTI if fresh_answers else 0)


def _scaled(centi: int, window_s: float, default_s: float) -> int:
    """GPU time of a check run whose length the profile shortened."""
    return max(1, round(centi * window_s / default_s))


def evaluate(
    params: StackParams,
    champion: StackParams,
    profile: ProfileVersion,
    seed: str,
    champion_calibration: dict,
    bank: Bank,
    on_progress: Reporter | None = None,
    second_seed: str | None = None,
) -> dict:
    """One evaluation: a capacity reading against the champion's fixed score first (a second reading only
    when the first lands between the margin and the clear-win line); then, only for a challenger whose readings
    clear the rule, quality on fresh questions and the memory, short-request, multi-turn and soak checks. A
    challenger below the champion's score cannot win whatever its answers are, so its quality pass is not run."""
    base = champion_calibration["capacity_milli_rps"] / 1000
    if base <= 0:
        raise CalibrationMissing("champion calibration has no confirmed capacity; evaluation cannot run")
    items = bank.offline
    gpu = CHECK_CENTI
    result: dict = {
        "stage": "full",
        "simulated": _sim(params),
        "seed_manifest": {**seed_manifest(seed, list(items), None, True), "bank_id": bank.bank_id},
        "review_flags": [params.review_flag] if params.review_flag else [],
    }
    # the bank's traffic scripts, varied by each reading's own drand round
    reading_seeds = [
        f"{bank.traffic_seed}:{seed}:reading0",
        f"{bank.traffic_seed}:{second_seed}" if second_seed else f"{bank.traffic_seed}:{seed}:reading1",
    ]
    seed = f"{bank.traffic_seed}:{seed}"
    readings, reading_runs, decision, cap = [], [], None, None
    if profile.reading_rule == "2.0":
        cap, runs, record, fresh = _paired_reading(
            params,
            champion,
            base,
            profile,
            bank,
            _cached_reference(champion_calibration, "paired", bank, base, profile),
            FULL_BUDGET_GIB,
            on_progress,
        )
        gpu += RUN_CENTI * (cap.runs + (len(fresh["schedules"]) if fresh else 0))
        if fresh:
            result["champion_paired"] = fresh
        readings.append(record)
        reading_runs.extend(logs for label, logs in runs.items() if cap.index is not None)
        # a win is exactly the extra load the rule asks for; a loss is below it
        gain = (
            round(((1 + profile.replacement.grid_step_ppm / 1e6) ** profile.reading.load_steps - 1) * 1e6)
            if cap.index is not None
            else Reading("r0", 0, 0, record["champion_milli_rps"], "").gain_ppm()
        )
        held = sum(1 for d in record["paired"] if d["held"])
        decision = Decision(
            "win" if cap.index is not None else "lose",
            gain,
            1,
            (
                f"paired traffic: held the champion's share on {held} of {len(record['paired'])} schedules run",
            ),
        )
    for n in range(0 if profile.reading_rule == "2.0" else 2):
        cap, runs = _reading(
            params,
            base,
            profile,
            reading_seeds[n],
            FULL_BUDGET_GIB,
            on_progress,
            reading=n + 1,
            down_steps=READING_DOWN_STEPS,
        )
        gpu += RUN_CENTI * cap.runs
        readings.append(_reading_record(cap, base))
        # the gate pools the bands "across the passing runs", so every run that passed counts, not
        # only the highest one: a band that fails lower down is evidence too.
        passed = [f"reading-run{i}" for i, (_, ok) in enumerate(cap.trace) if ok]
        reading_runs.extend(runs[label] for label in passed if label in runs)
        decision = replacement_decision(
            [
                Reading(f"r{i}", 0, r["challenger_milli_rps"], r["champion_milli_rps"], "")
                for i, r in enumerate(readings)
            ],
            profile.replacement,
            0,
        )
        if decision.outcome != "another_reading":
            break
    clears = decision.outcome == "win"
    if clears and profile.fast_checks:
        return _fast_checks(
            result,
            params,
            champion,
            profile,
            seed,
            champion_calibration,
            bank,
            cap,
            readings,
            reading_runs,
            decision,
            gpu,
            on_progress,
        )
    if not clears:
        result["quality"] = {
            "passed": None,
            "reasons": ["not measured: the reading did not clear the champion's score"],
            "details": {},
            "accuracy_bp": {},
        }
    else:
        qv, q_gpu = _quality(result, params, champion, profile, champion_calibration, bank, on_progress)
        gpu += q_gpu
        if not qv.passed:
            gates = GateSet(
                offline_quality=False,
                capacity_reading=True,
                resource_ceilings=not params.exceeds_memory_ceiling,
            )
            result.update(
                {
                    "readings": readings,
                    "decision": {
                        "outcome": decision.outcome,
                        "gain_ppm": decision.gain_ppm,
                        "readings": decision.readings,
                        "reasons": list(decision.reasons),
                    },
                    "gain_ppm": decision.gain_ppm,
                    "gates": asdict(gates),
                    "failed_gates": gates.failed(),
                    "winner": False,
                    "gpu_centi": gpu,
                    "summary": "The reading cleared the champion's score, but offline quality failed: "
                    + "; ".join(qv.reasons)[:400],
                }
            )
            return result
    gates = GateSet(
        offline_quality=True if clears else None,
        capacity_reading=cap.index is not None,
        resource_ceilings=not params.exceeds_memory_ceiling,
    )
    winner = clears
    extra: dict = {}
    if winner:
        band_ok, band_reasons = pooled_gates(reading_runs, profile.latency)
        mem, mem_gpu = _memory_evidence(
            params, cap.capacity_rps, profile, seed, champion_calibration, on_progress, champion, bank
        )
        fresh_tight = mem.pop("champion_paired_tight", None)
        if fresh_tight:
            result["champion_paired_tight"] = fresh_tight
        base_ctl = champion_calibration.get("pctl") or {}
        ctl_rate = base_ctl.get("rate_milli_rps", int(base * 2000)) / 1000
        send(on_progress, "short_request", rate_milli_rps=int(ctl_rate * 1000))
        ctl_w, live_w, soak_w = profile.check_windows_s()
        _, ctl = _run(params, seed + ":pctl", ctl_rate, profile.latency, ctl=True, window_s=ctl_w)
        ctl_ok = ctl.attainment_bp >= base_ctl.get("attainment_bp", 0) - 200 and (
            ctl.errored_or_rejected <= base_ctl.get("errored_or_rejected", 0) + 2
        )
        live_rate = max(0.1, cap.capacity_rps * profile.plive_rate_bp / 10_000)
        send(on_progress, "live_conversations", rate_milli_rps=int(live_rate * 1000))
        _, live = _run(params, seed + ":plive", live_rate, profile.latency, live=True, window_s=live_w)
        send(on_progress, "soak", rate_milli_rps=int(cap.capacity_rps * 900), minutes=int(soak_w / 60))
        soak_logs, soak = _run(
            params, seed + ":soak", cap.capacity_rps * 0.9, profile.latency, window_s=soak_w
        )
        # the soak is what makes the accuracy sample large enough to bound: an 8-minute run is not
        acc_ok, acc_reasons, acc_detail = accuracy_gate(
            [*reading_runs, soak_logs], profile.quality, champion_calibration.get("under_load")
        )
        gpu += mem_gpu + CTL_CENTI + LIVE_CENTI + SOAK_CENTI
        gates = GateSet(
            offline_quality=True,
            capacity_reading=True,
            band_attainment=band_ok,
            accuracy_under_load=acc_ok,
            memory_evidence=mem["passed"],
            short_request_control=ctl_ok,
            live_conversation_check=live.passed,
            soak=soak.passed,
            resource_ceilings=not params.exceeds_memory_ceiling,
        )
        winner = not gates.failed()
        load_correct, load_offered = accuracy_under_load([*reading_runs, soak_logs])
        extra = {
            # what this stack becomes as champion: its winner checks measured the baselines a calibration
            # would, under the same rules on the same worker, so its crowning needs no calibration
            "as_champion": {
                "tight_capacity_milli_rps": mem["tight_capacity_milli_rps"]["challenger"]
                if mem.get("tight_measured")
                else 0,
                "pctl": {
                    "rate_milli_rps": int(ctl_rate * 1000),
                    "attainment_bp": ctl.attainment_bp,
                    "errored_or_rejected": ctl.errored_or_rejected,
                },
                "under_load": {"correct": load_correct, "offered": load_offered},
                **(
                    {}
                    if _sim(params)
                    else {
                        "kv_tokens": params.kv_tokens,
                        "peak_gpu_mib": getattr(params, "peak_seen_mib", None),
                    }
                ),
            },
            "band_attainment_reasons": band_reasons,
            "accuracy_under_load": {**acc_detail, "passed": acc_ok, "reasons": acc_reasons},
            "memory_evidence": mem,
            "p_ctl": {
                "passed": ctl_ok,
                "attainment_bp": ctl.attainment_bp,
                "champion_attainment_bp": base_ctl.get("attainment_bp"),
                "rate_milli_rps": int(ctl_rate * 1000),
                "rule": "one run: not more than 2 points below the champion's calibrated short-request result",
            },
            "p_live": {
                "passed": live.passed,
                "offered": live.offered,
                "qualified": live.qualified,
                "conversations_per_s_milli": int(live_rate / 2.57 * 1000),
                "reasons": list(live.reasons),
            },
            "soak": {"passed": soak.passed, "reasons": list(soak.reasons), "load_share_bp": 9000},
        }
    elif cap.index is not None:
        gates = GateSet(
            offline_quality=None, capacity_reading=True, resource_ceilings=not params.exceeds_memory_ceiling
        )
    result.update(extra)
    result.update(
        {
            "readings": readings,
            "decision": {
                "outcome": decision.outcome,
                "gain_ppm": decision.gain_ppm,
                "readings": decision.readings,
                "reasons": list(decision.reasons),
            },
            "gain_ppm": decision.gain_ppm,
            "gates": asdict(gates),
            "failed_gates": gates.failed(),
            "winner": winner,
            "gpu_centi": gpu,
            "summary": _summary(decision, gates, extra, winner),
        }
    )
    return result


FAST_ORDER = (
    "band_attainment",
    "memory_evidence",
    "offline_quality",
    "short_request_control",
    "live_conversation_check",
    "soak",
)


def _fast_checks(
    result: dict,
    params: StackParams,
    champion: StackParams,
    profile: ProfileVersion,
    seed: str,
    champion_calibration: dict,
    bank: Bank,
    cap,
    readings: list,
    reading_runs: list,
    decision,
    gpu: int,
    on_progress: Reporter | None,
) -> dict:
    """Checks rule 1.0: a challenger whose reading clears runs the cheap checks first and stops at the first it
    fails. Order: the context bands (from the reading's own runs, no GPU time), the memory evidence, question
    quality, short requests, real conversations, the soak. A winner still passes every check."""
    ctl_w, live_w, soak_w = profile.check_windows_s()
    base = champion_calibration["capacity_milli_rps"] / 1000
    checks: dict = {}
    extra: dict = {}

    def finish(winner: bool) -> dict:
        gates = GateSet(
            offline_quality=checks.get("offline_quality"),
            capacity_reading=True,
            band_attainment=checks.get("band_attainment"),
            accuracy_under_load=checks.get("accuracy_under_load"),
            memory_evidence=checks.get("memory_evidence"),
            short_request_control=checks.get("short_request_control"),
            live_conversation_check=checks.get("live_conversation_check"),
            soak=checks.get("soak"),
            resource_ceilings=not params.exceeds_memory_ceiling,
        )
        winner = winner and not gates.failed()
        result.setdefault(
            "quality",
            {
                "passed": None,
                "reasons": ["not measured: an earlier winner check failed, so it could no longer win"],
                "details": {},
                "accuracy_bp": {},
            },
        )
        result.update(extra)
        result.update(
            {
                "readings": readings,
                "decision": {
                    "outcome": decision.outcome,
                    "gain_ppm": decision.gain_ppm,
                    "readings": decision.readings,
                    "reasons": list(decision.reasons),
                },
                "gain_ppm": decision.gain_ppm,
                "gates": asdict(gates),
                "failed_gates": gates.failed(),
                "winner": winner,
                "gpu_centi": gpu,
                "summary": _summary(decision, gates, extra, winner),
            }
        )
        return result

    band_ok, band_reasons = pooled_gates(reading_runs, profile.latency)
    checks["band_attainment"] = band_ok
    extra["band_attainment_reasons"] = band_reasons
    if not band_ok:
        return finish(False)

    mem, mem_gpu = _memory_evidence(
        params, cap.capacity_rps, profile, seed, champion_calibration, on_progress, champion, bank
    )
    gpu += mem_gpu
    fresh_tight = mem.pop("champion_paired_tight", None)
    if fresh_tight:
        result["champion_paired_tight"] = fresh_tight
    extra["memory_evidence"] = mem
    checks["memory_evidence"] = mem["passed"]
    if not mem["passed"]:
        return finish(False)

    qv, q_gpu = _quality(result, params, champion, profile, champion_calibration, bank, on_progress)
    gpu += q_gpu
    checks["offline_quality"] = qv.passed
    if not qv.passed:
        return finish(False)

    base_ctl = champion_calibration.get("pctl") or {}
    ctl_rate = base_ctl.get("rate_milli_rps", int(base * 2000)) / 1000
    send(on_progress, "short_request", rate_milli_rps=int(ctl_rate * 1000), minutes=round(ctl_w / 60))
    _, ctl = _run(params, seed + ":pctl", ctl_rate, profile.latency, ctl=True, window_s=ctl_w)
    gpu += _scaled(CTL_CENTI, ctl_w, CTL_WINDOW_S)
    ctl_ok = ctl.attainment_bp >= base_ctl.get("attainment_bp", 0) - 200 and (
        ctl.errored_or_rejected <= base_ctl.get("errored_or_rejected", 0) + 2
    )
    extra["p_ctl"] = {
        "passed": ctl_ok,
        "attainment_bp": ctl.attainment_bp,
        "champion_attainment_bp": base_ctl.get("attainment_bp"),
        "rate_milli_rps": int(ctl_rate * 1000),
        "rule": "one run: not more than 2 points below the champion's calibrated short-request result",
    }
    checks["short_request_control"] = ctl_ok
    if not ctl_ok:
        return finish(False)

    live_rate = max(0.1, cap.capacity_rps * profile.plive_rate_bp / 10_000)
    send(on_progress, "live_conversations", rate_milli_rps=int(live_rate * 1000), minutes=round(live_w / 60))
    _, live = _run(params, seed + ":plive", live_rate, profile.latency, live=True, window_s=live_w)
    gpu += _scaled(LIVE_CENTI, live_w, CONFIRM_WINDOW_S)
    extra["p_live"] = {
        "passed": live.passed,
        "offered": live.offered,
        "qualified": live.qualified,
        "conversations_per_s_milli": int(live_rate / 2.57 * 1000),
        "reasons": list(live.reasons),
    }
    checks["live_conversation_check"] = live.passed
    if not live.passed:
        return finish(False)

    send(on_progress, "soak", rate_milli_rps=int(cap.capacity_rps * 900), minutes=int(soak_w / 60))
    soak_logs, soak = _run(params, seed + ":soak", cap.capacity_rps * 0.9, profile.latency, window_s=soak_w)
    gpu += _scaled(SOAK_CENTI, soak_w, SOAK_WINDOW_S)
    acc_ok, acc_reasons, acc_detail = accuracy_gate(
        [*reading_runs, soak_logs], profile.quality, champion_calibration.get("under_load")
    )
    extra["soak"] = {"passed": soak.passed, "reasons": list(soak.reasons), "load_share_bp": 9000}
    extra["accuracy_under_load"] = {**acc_detail, "passed": acc_ok, "reasons": acc_reasons}
    checks["soak"] = soak.passed
    checks["accuracy_under_load"] = acc_ok
    if soak.passed and acc_ok:
        load_correct, load_offered = accuracy_under_load([*reading_runs, soak_logs])
        extra["as_champion"] = {
            "tight_capacity_milli_rps": mem["tight_capacity_milli_rps"]["challenger"]
            if mem.get("tight_measured")
            else 0,
            "pctl": {
                "rate_milli_rps": int(ctl_rate * 1000),
                "attainment_bp": ctl.attainment_bp,
                "errored_or_rejected": ctl.errored_or_rejected,
            },
            "under_load": {"correct": load_correct, "offered": load_offered},
            **(
                {}
                if _sim(params)
                else {"kv_tokens": params.kv_tokens, "peak_gpu_mib": getattr(params, "peak_seen_mib", None)}
            ),
        }
    return finish(soak.passed and acc_ok)


def _summary(decision, gates: GateSet, extra: dict, winner: bool) -> str:
    gain = f"{decision.gain_ppm / 1e4:.1f}%" if decision.gain_ppm is not None else "n/a"
    if winner:
        return f"Winner: {gain} over the champion's score, and every winner check passed."
    if decision.outcome != "win":
        return "Not a winner: " + "; ".join(decision.reasons)
    text = f"Cleared the margin ({gain}) but a winner check failed: " + _why(gates, extra)
    skipped = [k for k in FAST_ORDER if getattr(gates, k) is None]
    if skipped and gates.failed():
        text += (
            " (it could no longer win, so these checks were skipped: "
            + ", ".join(k.replace("_", " ") for k in skipped)
            + ")"
        )
    return text


def _why(gates: GateSet, extra: dict) -> str:
    parts = []
    for name in gates.failed():
        if name == "memory_evidence":
            mem = extra.get("memory_evidence", {})
            if not mem.get("tight_measured", True):
                parts.append("memory evidence: the champion has no tighter-budget score on this worker")
            else:
                parts.append(
                    f"memory evidence: gain under a 25% smaller cache budget was "
                    f"{mem['tight_budget_gain_ppm'] / 1e4:.1f}% (needs more than "
                    f"{mem['margin_ppm'] / 1e4:.1f}%), resumable idle capacity "
                    f"{mem['external_resident_capacity_gain_ppm'] / 1e4:.1f}%"
                )
        elif name == "band_attainment":
            parts.append(
                "attainment in a context band fell below 90%: "
                + "; ".join(extra.get("band_attainment_reasons", []))
            )
        elif name == "short_request_control":
            parts.append("short requests regressed against the champion's calibrated result")
        elif name == "live_conversation_check":
            parts.append(
                "multi-turn check with real answers failed: " + "; ".join(extra["p_live"]["reasons"])
            )
        elif name == "soak":
            parts.append(
                "soak at 90% of the measured capacity failed: " + "; ".join(extra["soak"]["reasons"])
            )
        else:
            parts.append(name.replace("_", " "))
    return "; ".join(parts)


def reproduce(
    params: StackParams,
    champion: StackParams,
    profile: ProfileVersion,
    seed: str,
    champion_calibration: dict,
    bank: Bank,
    on_progress: Reporter | None = None,
) -> dict:
    """When the profile sets reproduce_winners: another evaluation group repeats one reading against its own
    worker's fixed score."""
    seed = f"{bank.traffic_seed}:{seed}"
    base = champion_calibration["capacity_milli_rps"] / 1000
    if base <= 0:
        raise CalibrationMissing("champion calibration has no confirmed capacity; reproduction cannot run")
    cap, _ = _reading(params, base, profile, f"{seed}:reproduce", FULL_BUDGET_GIB, on_progress)
    reading = _reading_record(cap, base)
    gain = Reading(
        "reproduce", 0, reading["challenger_milli_rps"], reading["champion_milli_rps"], ""
    ).gain_ppm()
    body = {
        "stage": "reproduce",
        "simulated": _sim(params),
        "readings": [reading],
        "gain_ppm": gain,
        "passed": gain > profile.replacement.delta_ppm,
        "gpu_centi": CHECK_CENTI + RUN_CENTI * cap.runs,
    }
    body["report_hash"] = record_hash({k: v for k, v in body.items() if k != "readings"})
    return body
