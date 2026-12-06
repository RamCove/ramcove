"""Read projections. Public views never expose private source, unrevealed tests or internal errors."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import threading
import time
from datetime import timedelta
from typing import Any

from ramcove_protocol.reservation import can_admit
from ramcove_protocol.state import ACTIVE, TERMINAL, S
from ramcove_protocol.weights import KING_SLOTS, slot_shares
from sqlalchemy import and_, case, false, func, or_, select

from ..config import ROOT
from ..store.db import now, tx
from ..store.schema import (
    appeals,
    artifacts,
    chain_observations,
    champions,
    comparisons,
    incidents,
    jobs,
    reports,
    reviews,
    submissions,
    validators,
    weight_plans,
    workers,
)
from . import banks
from .context import AppContext, ServiceError
from .queue import current_champion, king_queue, lease_started_at
from .running import running_view


def progress_label(p: dict | None) -> str | None:
    """One line for a stage that is still running. The numbers come from the worker; the wording is here,
    so the dashboard, the submission page and any other reader say the same thing."""
    if not p:
        return None
    step = p.get("step")
    done, total, run = p.get("done"), p.get("total"), p.get("run")
    over = p.get("over_champion_ppm")
    rate = f"{(p.get('rate_milli_rps') or 0) / 1000:.3f} req/s"
    at = "at the champion's score" if not over else f"at the champion's score {over / 1e4:+.1f}%"
    if step == "screen_questions":
        return f"Screening: {done:,} of {total:,} smoke questions answered"
    if step == "quality":
        return f"Question quality: {done:,} of {total:,} answered"
    if step == "champion_answers":
        return f"The champion answers this week's bank: {done:,} of {total:,}"
    runs = p.get("runs")  # set by reading rule 2.0 (paired traffic): run k of the period's schedules
    if step == "paired_reference":
        budget = " with the tighter cache budget" if p.get("budget") == "tight" else ""
        return f"Paired traffic: the champion runs this period's schedule {run} of {runs}{budget} ({rate})"
    if step == "reading":
        if runs:
            return f"Paired reading: schedule {run} of {runs} {at} ({rate})"
        return f"Capacity reading {p.get('reading', 1)}: run {run} {at} ({rate})"
    if step == "memory":
        if runs:
            return f"Winner check, memory: paired schedule {run} of {runs} with the tighter cache budget ({rate})"
        return f"Winner check, memory: tighter-budget reading {p.get('reading', 1)}, run {run} ({rate})"
    if step == "short_request":
        return f"Winner check: short-request control at {rate}"
    if step == "live_conversations":
        return f"Winner check: real conversations at {rate}"
    if step == "soak":
        return f"Winner check: {p.get('minutes', 60)}-minute soak at {rate}"
    if step in ("champion_score", "champion_tight_score"):
        what = (
            "the champion's fixed score"
            if step == "champion_score"
            else "the champion's score at the tighter cache budget"
        )
        if run is None:
            return f"Measuring {what}, from {rate}"
        window = p.get("window_s")
        kind = "confirmation" if p.get("confirm") else "reading"
        span = f" ({int(window) // 60}-minute {kind} window)" if window else ""
        return f"Measuring {what}: run {run} at {rate}{span}"
    return None


STAGE_LABEL = {
    "preflight_passed": "Checked, not yet in the queue",
    "waitlisted": "On the free waiting list",
    "invited": "Invited to join the queue",
    "admitted": "In the queue, waiting for screening",
    "screening": "Screening (build and smoke checks)",
    "eval_queued": "Waiting for evaluation",
    "evaluating": "Evaluation running",
    "reproduce_queued": "Won, waiting for a second evaluation group to reproduce it",
    "reproducing": "Reproduction by a second evaluation group running",
    "in_review": "Finalizing",
    "result_held": "Finalizing",
    "ready_for_promotion": "Cleared, waiting in admission order",
    "promoted": "Champion",
    "not_promoted": "Did not replace the champion",
    "rejected_preflight": "Rejected by free checks",
    "rejected_screen": "Rejected in screening",
    "review_rejected": "Rejected in review",
    "expired_unregistered": "Expired: hotkey not registered in time",
    "operator_failed": "Stopped by an operator-side failure",
    "withdrawn": "Withdrawn by the miner",
}


# A held result is not public yet: no gain, outcome, readings or report body while it waits. A
# winner's provisional gain stays unpublished if its review rejects it.
GAIN_HELD_STATES = {"in_review", "result_held", "review_rejected"}
HELD_STATES = {"in_review", "result_held"}


def encode_cursor(values: list[Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(values, default=str).encode()).decode()


def decode_cursor(cursor: str | None) -> list[Any] | None:
    if not cursor:
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
    except (ValueError, json.JSONDecodeError):
        return None


def mask_hotkey(hk: str | None) -> str | None:
    return None if not hk else f"{hk[:6]}…{hk[-4:]}"


# A challenger that misses the speed rule at every rate it is tried at has no measured capacity: it is stored as
# 0 req/s, a gain of -100%. What is known is an upper bound: its capacity is below the lowest rate it was tried at.
BELOW_CHAMPION_PPM = -1_000_000


def below_bound(reading: dict | None, grid_step_ppm: int) -> tuple[int, int] | None:
    """For a reading in which no rate passed: the lowest rate it was tried at (milli-req/s) and the gain that rate
    stands for against the champion's score. The challenger's capacity, and its gain, are below both."""
    if not reading or reading.get("challenger_milli_rps") or not reading.get("trace"):
        return None
    champion = reading.get("champion_milli_rps") or 0
    if champion <= 0:
        return None
    factor = (1 + grid_step_ppm / 1e6) ** min(int(step[0]) for step in reading["trace"])
    return int(round(champion * factor)), int(round((factor - 1) * 1e6))


def _result(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}


def _below_gains(conn, profile) -> dict[str, int]:
    """By submission id, the gain bound of each submission whose reading found no passing rate."""
    ids = [
        sid
        for (sid,) in conn.execute(
            select(submissions.c.id).where(
                submissions.c.profile_id == profile.profile_id,
                submissions.c.bound_gain_ppm <= BELOW_CHAMPION_PPM,
            )
        )
    ]
    if not ids:
        return {}
    out: dict[str, int] = {}
    for sid, raw in conn.execute(
        select(jobs.c.submission_id, jobs.c.result)
        .where(jobs.c.submission_id.in_(ids), jobs.c.stage == "full", jobs.c.status == "done")
        .order_by(jobs.c.created_at)
    ):
        readings = _result(raw).get("readings") or []
        bound = below_bound(readings[0], profile.replacement.grid_step_ppm) if readings else None
        if bound:
            out[sid] = bound[1]
    return out


# A network's hotkey -> UID map, read at most once a minute: the dashboard is polled, and a full map is one
# chain read. The development chain lives in this database and is read directly.
UID_CACHE_S = 60.0
_uid_cache: dict[tuple[str, int], tuple[float, dict[str, int]]] = {}
log = logging.getLogger(__name__)


def hotkey_uids(ctx: AppContext, conn) -> dict[str, int]:
    """Each registered hotkey's UID on the subnet, for display next to the masked hotkey. A request never waits
    on the chain for it, except the very first after a start: a map older than UID_CACHE_S is served as it is
    while one background read replaces it. A chain that cannot be read keeps the last map (or none)."""
    if ctx.settings.simulated_chain:
        return dict(ctx.chain(conn).hotkey_uid_map(ctx.settings.netuid)[1])
    key = (ctx.settings.network, ctx.settings.netuid)
    hit = _uid_cache.get(key)
    if hit is None:
        return _read_uids(ctx, key)
    if time.monotonic() - hit[0] >= UID_CACHE_S and key not in _uid_reading:
        with _uid_lock:
            start = key not in _uid_reading
            _uid_reading.add(key)
        if start:
            threading.Thread(target=_read_uids, args=(ctx, key), daemon=True, name="uid-map").start()
    return hit[1]


_uid_lock = threading.Lock()
_uid_reading: set[tuple[str, int]] = set()


def _read_uids(ctx: AppContext, key: tuple[str, int]) -> dict[str, int]:
    hit = _uid_cache.get(key)
    try:
        # the network chain needs no database connection, so this also runs off a request
        uids = dict(ctx.chain(None).hotkey_uid_map(ctx.settings.netuid)[1])
    except Exception as e:  # noqa: BLE001 - display only
        log.warning("hotkey UIDs could not be read: %s", e)
        uids = hit[1] if hit else {}
    finally:
        _uid_reading.discard(key)
    _uid_cache[key] = (time.monotonic(), uids)
    return uids


def job_run(job, profile, at) -> dict:
    """How long a job has run on its worker: from its lease to its result, or to now while it runs."""
    start = lease_started_at(job, profile) if job.status in ("leased", "done", "failed") else None
    end = job.updated_at if job.status in ("done", "failed") else None
    return {
        "started_at": start,
        "ended_at": end,
        "seconds": None if start is None else max(0, int(((end or at) - start).total_seconds())),
    }


def run_summary(runs: list[tuple[str, dict]]) -> dict | None:
    """A submission's time on GPU workers, stage by stage, for the jobs that have started."""
    stages = [{"stage": st, "seconds": r["seconds"], "running": r["ended_at"] is None} for st, r in runs]
    stages = [x for x in stages if x["seconds"] is not None]
    if not stages:
        return None
    return {
        "seconds": sum(x["seconds"] for x in stages),
        "running": any(x["running"] for x in stages),
        "stages": stages,
    }


def paired_result(raw, profile) -> dict | None:
    """Reading rule 2.0 (paired traffic): how the challenger did on each of the period's schedules, from the
    evaluation's signed readings: held or not, and both shares of requests within the limits (basis points).
    short_bp is how far the first schedule it lost fell short of the champion's share."""
    rd = next(
        (x for x in _result(raw).get("readings") or [] if x.get("rule") == "2.0" and x.get("paired")), None
    )
    if rd is None:
        return None
    rows = [
        {
            "schedule": x.get("schedule", i + 1),
            "held": bool(x.get("held")),
            "champion_bp": x.get("champion_attainment_bp"),
            "challenger_bp": x.get("challenger_attainment_bp"),
        }
        for i, x in enumerate(rd["paired"])
    ]
    lost = next((x for x in rows if not x["held"]), None)
    short = (
        lost["champion_bp"] - lost["challenger_bp"]
        if lost and lost["champion_bp"] is not None and lost["challenger_bp"] is not None
        else None
    )
    schedules = (
        profile.reading.schedules if profile is not None and profile.reading is not None else len(rows)
    )
    return {
        "schedules": schedules,
        "run": len(rows),
        "held": sum(x["held"] for x in rows),
        "lost_schedule": lost["schedule"] if lost else None,
        "short_bp": short if short is not None and short > 0 else None,
        "rows": rows,
    }


def run_mode_notice(
    simulated_chain: bool, gpu: dict, network: str = "ramcove-devchain", netuid: int = 0
) -> str:
    """One sentence that says what runs, from what is configured and enabled rather than a hand-kept label:
    the GPU side from the enabled workers. On a real network it does not name the network."""
    if not simulated_chain:
        # the public site does not name the network or the netuid: it reads the same on every network
        if gpu["real"] and not gpu["simulated"]:
            return (
                "Submissions are evaluated on H100 workers, and every score comes from that GPU. Miners register a "
                "hotkey on the subnet and sign with their own wallet hotkeys."
            )
        return "The services read the subnet's chain; miners sign with their own wallet hotkeys."
    if gpu["real"] and not gpu["simulated"]:
        return (
            "Submissions are evaluated on H100 workers, and every score comes from that GPU. The chain and the "
            "randomness beacon run as the RamCove dev chain, with development keys."
        )
    if gpu["real"]:
        return (
            "H100 workers and simulated workers both evaluate here, and every simulated number is labelled. "
            "The chain and the randomness beacon run as the RamCove dev chain."
        )
    return (
        "Simulation mode: the chain, beacon and GPU workers are simulated, and every number they "
        "produce is labelled."
    )


def meta(ctx: AppContext) -> dict:
    with tx(ctx.engine) as conn:
        gpu = gpu_workers(conn)
    return {
        "product": "RamCove",
        "tagline": "More AI. Same GPU.",
        "env": ctx.settings.env,
        "network": ctx.settings.network,
        "simulated_chain": ctx.settings.simulated_chain,
        "chain_writes_enabled": ctx.settings.chain_writes_enabled,
        "demo_features": ctx.settings.demo_features,
        "netuid": None if ctx.settings.simulated_chain else ctx.settings.netuid,
        "gpu_workers": gpu,
        "notice": run_mode_notice(
            ctx.settings.simulated_chain, gpu, ctx.settings.network, ctx.settings.netuid
        ),
    }


def overview(ctx: AppContext) -> dict:
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        champ = current_champion(conn, profile.profile_id)
        ready = ctx.ready_workers(conn, profile.profile_id)
        plan = ctx.capacity_plan(conn, profile, trusted_fixture=True)
        paused = bool(ctx.setting(conn, "intake_paused", {"paused": False}).get("paused"))
        committed = ctx.committed_centi(conn, profile.profile_id)
        check = can_admit(committed, profile.envelope, plan, paused)
        counts = dict(
            conn.execute(select(submissions.c.state, func.count()).group_by(submissions.c.state)).all()
        )
        obs = conn.execute(
            select(chain_observations).where(chain_observations.c.network == ctx.settings.network)
        ).first()
        kings, _ = king_slots_view(conn, ctx, profile.profile_id)
        history = [
            {
                "version": c.version,
                "author": mask_hotkey(c.author_hotkey),
                "author_uid": hotkey_uids(ctx, conn).get(c.author_hotkey) if c.author_hotkey else None,
                "status": c.status,
                "capacity_milli_rps": c.capacity_milli_rps,
                "capacity_measured": c.capacity_measured,
                "bound_gain_ppm": c.bound_gain_ppm,
                "promoted_at": c.promoted_at,
                "simulated": ctx.settings.simulated_chain,
            }
            for c in conn.execute(
                select(champions)
                .where(champions.c.profile_id == profile.profile_id)
                .order_by(champions.c.version)
            ).all()
        ]
        inc = [
            dict(
                id=i.id,
                severity=i.severity,
                title=i.title,
                summary=i.public_summary,
                started_at=i.started_at,
                resolved_at=i.resolved_at,
            )
            for i in conn.execute(select(incidents).where(incidents.c.resolved_at.is_(None))).all()
        ]
        return {
            "profile": {
                "id": profile.profile_id,
                "version": profile.version,
                "title": profile.title,
                "rule_hash": profile.rule_hash(),
                "measured": profile.measured,
                "deployment_mode": profile.deployment.mode,
            },
            "champion": {
                "version": champ.version,
                "author": mask_hotkey(champ.author_hotkey),
                "author_uid": hotkey_uids(ctx, conn).get(champ.author_hotkey)
                if champ.author_hotkey
                else None,
                "is_baseline": champ.submission_id is None,
                "status": champ.status,
                "capacity_milli_rps": champ.capacity_milli_rps,
                "capacity_measured": champ.capacity_measured,
                "capacity_simulated": _calibration_simulated(conn),
                "bound_gain_ppm": champ.bound_gain_ppm,
                **champion_measurement(conn, champ),
                "explain": (
                    "No miner holds the crown yet: version 0 is the tuned baseline and earns "
                    "nothing. Until a miner wins, the miner allocation goes to the operator UID (burn)."
                    if champ.submission_id is None
                    else "King of the hill: the champion is King #1. Each king below it earns 20% of this "
                    "profile's miner allocation while it stays eligible, and King #1 earns the rest: its own "
                    "20% plus the share of every empty slot."
                ),
            },
            "kings": kings,
            "king_slots": KING_SLOTS,
            "champion_history": history,
            "queue": {
                "counts_by_state": counts,
                "admitted_active": sum(counts.get(s.value, 0) for s in ACTIVE),
                "waiting_list": counts.get("waitlisted", 0) + counts.get("invited", 0),
            },
            "capacity": {
                "workers_ready": len(ready),
                "workers_total": len(ctx.ready_workers(conn, profile.profile_id, None)),
                "committed_centi_gpu_hours": committed,
                "capacity_centi_gpu_hours": check.capacity_centi,
                "envelope_per_admission_centi": profile.envelope.total(),
                "intake_paused": paused,
                "accepting_submissions": check.allowed,
                "reason": check.reason,
                "horizon_hours": plan.horizon_hours,
            },
            "submission_fee": None,  # submitting is free
            "chain": None
            if not obs
            else {
                "network": obs.network,
                "finalized_number": obs.finalized_number,
                "finalized_hash": obs.finalized_hash,
                "genesis_hash": obs.genesis_hash,
                "simulated": obs.simulated,
                "observed_at": obs.observed_at,
            },
            "incidents": inc,
            "gpu": gpu_workers(conn),
            "meta": meta(ctx),
        }


def public_weight_plan(body: dict) -> dict:
    """The weight plan as the public site shows it: its status and notes, not the weights. Weights by hotkey
    are in the operator's signed weight result, which is served only to validators."""
    keys = ("schema", "snapshot_block", "champion_version", "no_winner", "notes", "writer_enabled", "status")
    return {k: body.get(k) for k in keys} | {"simulated": body.get("simulated", True)}


def profile_detail(ctx: AppContext) -> dict:
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        champ = current_champion(conn, profile.profile_id)
        latest_plan = conn.execute(
            select(weight_plans).order_by(weight_plans.c.created_at.desc()).limit(1)
        ).first()
        return {
            "profile": profile.body(),
            "rule_hash": profile.rule_hash(),
            "champion": {
                "version": champ.version,
                "author": mask_hotkey(champ.author_hotkey),
                "artifact_sha256": champ.artifact_sha256,
                "attribution": champ.attribution,
                "status": champ.status,
                "capacity_milli_rps": champ.capacity_milli_rps,
                "capacity_measured": champ.capacity_measured,
                "capacity_simulated": _calibration_simulated(conn),
                "promoted_at": champ.promoted_at,
                "bound_gain_ppm": champ.bound_gain_ppm,
            },
            "weight_plan": None if latest_plan is None else public_weight_plan(latest_plan.body),
            "values_are": "provisional planning values until a calibration on the profile's hardware",
        }


def queue_page(ctx: AppContext, kind: str = "admitted", cursor: str | None = None, limit: int = 25) -> dict:
    with tx(ctx.engine) as conn:
        states = (
            [s.value for s in ACTIVE]
            if kind == "admitted"
            else ["waitlisted", "invited"]
            if kind == "waiting"
            else [s.value for s in TERMINAL]
        )
        q = select(submissions).where(submissions.c.state.in_(states))
        c = decode_cursor(cursor)
        if kind == "admitted":
            q = q.order_by(submissions.c.admission_block, submissions.c.admission_index)
            if c:
                q = q.where(
                    or_(
                        submissions.c.admission_block > c[0],
                        (submissions.c.admission_block == c[0]) & (submissions.c.admission_index > c[1]),
                    )
                )
        elif kind == "waiting":
            # the order invitations actually go out in (control.invite_from_waiting_list), oldest first
            q = q.order_by(submissions.c.waitlisted_at, submissions.c.id)
            if c:
                q = q.where(submissions.c.waitlisted_at > c[0])
        else:
            q = q.order_by(submissions.c.updated_at.desc(), submissions.c.id)
            if c:
                q = q.where(submissions.c.updated_at < c[0])
        rows = conn.execute(q.limit(limit + 1)).all()
        more = len(rows) > limit
        rows = rows[:limit]
        uids = hotkey_uids(ctx, conn)
        items = []
        for r in rows:
            job = conn.execute(
                select(jobs.c.stage, jobs.c.status, jobs.c.lease_worker, jobs.c.progress)
                .where(jobs.c.submission_id == r.id, jobs.c.status.in_(["queued", "leased"]))
                .order_by(jobs.c.created_at.desc())
                .limit(1)
            ).first()
            items.append(
                {
                    "submission_id": r.id,
                    "hotkey": mask_hotkey(r.hotkey),
                    "uid": uids.get(r.hotkey),
                    "lineage": r.lineage,
                    "state": r.state,
                    "state_label": STAGE_LABEL.get(r.state, r.state),
                    "admission_key": [r.admission_block, r.admission_index] if r.admission_block else None,
                    "admitted_at": r.admitted_at,
                    "updated_at": r.updated_at,
                    "current_stage": None
                    if not job
                    else {
                        "stage": job.stage,
                        "status": job.status,
                        "worker": job.lease_worker,
                        "progress_label": progress_label(job.progress),
                    },
                    "first_gain_ppm": None if r.state in GAIN_HELD_STATES else r.first_gain_ppm,
                    "bound_gain_ppm": None if r.state in GAIN_HELD_STATES else r.bound_gain_ppm,
                    "outcome": None
                    if r.state not in {s.value for s in TERMINAL}
                    else {"code": r.outcome_code, "summary": r.outcome_summary},
                }
            )
        nxt = None
        if more and rows:
            last = rows[-1]
            nxt = encode_cursor(
                [last.admission_block, last.admission_index]
                if kind == "admitted"
                else [last.waitlisted_at]
                if kind == "waiting"
                else [last.updated_at]
            )
        return {
            "kind": kind,
            "items": items,
            "next_cursor": nxt,
            "note": (
                "Admissions are ordered by their admission block and index. Workers may run different "
                "submissions at the same time; promotion still follows admission order, so a single "
                "rank across stages would be misleading."
            ),
        }


def submission_view(ctx: AppContext, sub_id: str, viewer: str | None, roles: set[str]) -> dict:
    with tx(ctx.engine) as conn:
        r = conn.execute(select(submissions).where(submissions.c.id == sub_id)).first()
        if r is None:
            return {}
        is_author = viewer == r.hotkey
        privileged = is_author or bool({"operator", "reviewer"} & roles)
        art = conn.execute(select(artifacts).where(artifacts.c.sha256 == r.artifact_sha256)).first()
        js = conn.execute(
            select(jobs).where(jobs.c.submission_id == sub_id).order_by(jobs.c.created_at)
        ).all()
        cmps = conn.execute(
            select(comparisons)
            .where(comparisons.c.submission_id == sub_id)
            .order_by(comparisons.c.created_at)
        ).all()
        revs = conn.execute(select(reviews).where(reviews.c.submission_id == sub_id)).all()
        aps = conn.execute(select(appeals).where(appeals.c.submission_id == sub_id)).all()
        reps = conn.execute(select(reports).where(reports.c.submission_id == sub_id)).all()
        profile = ctx.profile_by_hash(conn, r.rule_hash)
        champ = current_champion(conn, r.profile_id)
        # a reading that found no passing rate: the lowest rate it was tried at, from the job's signed readings
        readings_of = {j.id: _result(j.result).get("readings") or [] for j in js}
        seen: dict[str, int] = {}
        bounds: dict[str, tuple[int, int] | None] = {}
        for c in cmps:
            if c.status != "measured":
                continue
            i = seen.get(c.job_id, 0)
            seen[c.job_id] = i + 1
            rds = readings_of.get(c.job_id) or []
            bounds[c.id] = (
                below_bound(rds[i], profile.replacement.grid_step_ppm)
                if c.challenger_milli_rps == 0 and i < len(rds)
                else None
            )
        at = now()
        runs = {
            j.id: job_run(
                j,
                profile if j.rule_hash in (None, r.rule_hash) else ctx.profile_by_hash(conn, j.rule_hash),
                at,
            )
            for j in js
        }
        blocking = []
        if r.state == S.READY_FOR_PROMOTION:
            blocking = [
                x.id
                for x in conn.execute(
                    select(submissions.c.id).where(
                        submissions.c.profile_id == r.profile_id,
                        submissions.c.id != r.id,
                        submissions.c.state.in_([s.value for s in ACTIVE]),
                        or_(
                            submissions.c.admission_block < r.admission_block,
                            (submissions.c.admission_block == r.admission_block)
                            & (submissions.c.admission_index < r.admission_index),
                        ),
                    )
                ).all()
            ]
        shown = shown_state(r, rolled_back_versions(conn))
        paired = profile.reading is not None and profile.reading.version == "2.0"
        out = {
            "submission_id": r.id,
            "state": shown["state"],
            "state_label": shown["state_label"],
            "hotkey": r.hotkey if privileged else mask_hotkey(r.hotkey),
            "uid": hotkey_uids(ctx, conn).get(r.hotkey),
            "lineage": r.lineage,
            "profile_id": r.profile_id,
            "profile_version": r.profile_version,
            "rule_hash": r.rule_hash,
            "support_ref": r.support_ref,
            "created_at": r.created_at,
            "updated_at": r.updated_at,
            "admission_key": [r.admission_block, r.admission_index] if r.admission_block else None,
            "admitted_at": r.admitted_at,
            "compared_champion_version": r.compared_champion_version,
            "current_champion_version": champ.version,
            "first_gain_ppm": None if r.state in GAIN_HELD_STATES else r.first_gain_ppm,
            "bound_gain_ppm": None if r.state in GAIN_HELD_STATES else r.bound_gain_ppm,
            "gain_below_ppm": None
            if r.state in GAIN_HELD_STATES
            else next((b[1] for b in bounds.values() if b), None),
            "margin_ppm": profile.replacement.delta_ppm,
            "grid_step_ppm": profile.replacement.grid_step_ppm,
            "clear_win_ppm": profile.replacement.clear_win_ppm,
            # reading rule 2.0 (paired traffic): how many schedules, and how much faster than the champion's score
            "paired_schedules": profile.reading.schedules if paired else None,
            # each schedule of the paired reading: held or not, the champion's and the challenger's share
            "paired_detail": None
            if r.state in GAIN_HELD_STATES
            else next(
                (
                    pr
                    for j in reversed(js)
                    if j.stage == "full" and j.result and (pr := paired_result(j.result, profile))
                ),
                None,
            ),
            "paired_load_ppm": round(
                ((1 + profile.replacement.grid_step_ppm / 1e6) ** profile.reading.load_steps - 1) * 1e6
            )
            if paired
            else None,
            "outcome": shown["outcome"],
            # what a miner changed is the miner's until it wins: the description is shown to its author and,
            # once it is a champion (whose code is published), to everyone
            "method": art.manifest.get("method") if art and (privileged or r.state == "promoted") else None,
            "mechanism": art.manifest.get("mechanism")
            if art and (privileged or r.state == "promoted")
            else None,
            "trusted_fixture": art.trusted_fixture if art else None,
            "changed_paths": art.changed_paths if (privileged and art) else None,
            "artifact_sha256": r.artifact_sha256 if privileged else None,
            "blocking_submissions": blocking,
            # a winner must have its hotkey registered before this, or the submission expires unpromoted
            "registration_deadline": (
                r.ready_since + timedelta(seconds=profile.deadlines.registration_grace_s)
                if r.ready_since and r.state == S.READY_FOR_PROMOTION.value
                else None
            ),
            "timeline": [
                {
                    "stage": j.stage,
                    "status": j.status,
                    "worker": j.lease_worker,
                    "champion_version": j.champion_version,
                    "attempts": j.attempts,
                    "progress_label": progress_label(j.progress) if j.status == "leased" else None,
                    "created_at": j.created_at,
                    "updated_at": j.updated_at,
                    "lease_expires_at": j.lease_expires_at,
                    "gpu_centi_used": j.gpu_centi_used,
                    "run": runs[j.id],
                }
                for j in js
            ],
            "run_time": run_summary([(j.stage, runs[j.id]) for j in js]),
            "comparisons": [
                {
                    "id": c.id,
                    "champion_version": c.champion_version,
                    "status": c.status,
                    "validator": mask_hotkey(c.validator),
                    "worker": c.worker,
                    "anchor_block": c.anchor_block,
                    "beacon_round": c.beacon_round,
                    "beacon_simulated": c.beacon_simulated,
                    "void_reason": c.void_reason,
                    "challenger_milli_rps": None if r.state in GAIN_HELD_STATES else c.challenger_milli_rps,
                    "below_milli_rps": None
                    if r.state in GAIN_HELD_STATES or not bounds.get(c.id)
                    else bounds[c.id][0],
                    "below_gain_ppm": None
                    if r.state in GAIN_HELD_STATES or not bounds.get(c.id)
                    else bounds[c.id][1],
                    "champion_milli_rps": c.champion_milli_rps,
                }
                for c in cmps
            ],
            "reviews": [
                {
                    "id": v.id,
                    "reviewer": mask_hotkey(v.reviewer),
                    "decision": v.decision,
                    "criteria": v.criteria,
                    "reasons": v.reasons,
                    "due_at": v.due_at,
                    "decided_at": v.decided_at,
                }
                for v in revs
            ],
            "appeals": [
                {
                    "id": a.id,
                    "status": a.status,
                    "kind": a.kind,
                    "grounds": a.grounds,
                    "decided_by": mask_hotkey(a.decided_by),
                    "decision_reason": a.decision_reason,
                    "due_at": a.due_at,
                }
                for a in aps
            ],
            "reports": [
                {
                    "id": p.id,
                    "kind": p.kind,
                    "hash": p.hash,
                    "simulated": p.simulated,
                    "body": None
                    if (p.kind != "screen" and r.state in GAIN_HELD_STATES)
                    else p.public_body
                    if (privileged or p.kind != "screen")
                    else None,
                    "created_at": p.created_at,
                }
                for p in reps
            ],
            # evaluated on simulated workers (the local demo) or on GPU workers
            "simulated": any(bool(j.simulated) for j in js) if js else ctx.settings.simulated_chain,
        }
        return out


def my_submissions(ctx: AppContext, hotkey: str) -> dict:
    with tx(ctx.engine) as conn:
        rows = conn.execute(
            select(submissions)
            .where(submissions.c.hotkey == hotkey)
            .order_by(submissions.c.created_at.desc())
            .limit(100)
        ).all()
        rolled = rolled_back_versions(conn)
        shown = {r.id: shown_state(r, rolled) for r in rows}
        return {
            "items": [
                {
                    "submission_id": r.id,
                    "state": shown[r.id]["state"],
                    "state_label": shown[r.id]["state_label"],
                    "lineage": r.lineage,
                    "created_at": r.created_at,
                    "updated_at": r.updated_at,
                    "admission_key": [r.admission_block, r.admission_index] if r.admission_block else None,
                    "outcome": shown[r.id]["outcome"],
                    "support_ref": r.support_ref,
                    "first_gain_ppm": None if r.state in GAIN_HELD_STATES else r.first_gain_ppm,
                    "bound_gain_ppm": None if r.state in GAIN_HELD_STATES else r.bound_gain_ppm,
                }
                for r in rows
            ],
        }


def validator_workspace(ctx: AppContext, hotkey: str) -> dict:
    with tx(ctx.engine) as conn:
        v = conn.execute(select(validators).where(validators.c.hotkey == hotkey)).first()
        if v is None:
            return {"validator": None}
        ws = conn.execute(select(workers).where(workers.c.validator == hotkey)).all()
        obs = conn.execute(
            select(chain_observations).where(chain_observations.c.network == ctx.settings.network)
        ).first()
        profile = ctx.profile(conn)
        champ = current_champion(conn, profile.profile_id)
        pend = conn.execute(
            select(jobs)
            .where(jobs.c.status.in_(["queued", "leased"]))
            .order_by(jobs.c.priority_block, jobs.c.priority_index)
            .limit(50)
        ).all()
        cmps = conn.execute(
            select(comparisons)
            .where(comparisons.c.validator == hotkey)
            .order_by(comparisons.c.created_at.desc())
            .limit(20)
        ).all()
        return {
            "validator": {
                "hotkey": hotkey,
                "name": v.name,
                "scoring": v.scoring,
                "operator_affiliated": v.operator_affiliated,
                "independence_group": v.independence_group,
                "stake_share_bp": v.stake_share_bp,
            },
            "workers": [
                {
                    "id": w.id,
                    "provider": w.provider,
                    "online": bool(w.last_heartbeat and now() - w.last_heartbeat < timedelta(seconds=120)),
                    "safe_and_ready": w.ready,
                    "readiness": w.readiness,
                    "calibrated_champion_version": w.calibrated_champion_version,
                    "calibrated_at": w.calibrated_at,
                    "enabled": w.enabled,
                    "calibration_current": w.calibrated_champion_version == champ.version,
                }
                for w in ws
            ],
            "queue": [
                {
                    "job_id": j.id,
                    "stage": j.stage,
                    "status": j.status,
                    "submission_id": j.submission_id,
                    "priority": [j.priority_block, j.priority_index],
                    "lease_worker": j.lease_worker,
                    "lease_expires_at": j.lease_expires_at,
                }
                for j in pend
            ],
            "comparisons": [
                {
                    "id": c.id,
                    "submission_id": c.submission_id,
                    "status": c.status,
                    "champion_version": c.champion_version,
                    "beacon_round": c.beacon_round,
                    "worker": c.worker,
                    "challenger_milli_rps": c.challenger_milli_rps,
                    "champion_milli_rps": c.champion_milli_rps,
                }
                for c in cmps
            ],
            "chain": None
            if not obs
            else {
                "network": obs.network,
                "finalized_number": obs.finalized_number,
                "simulated": obs.simulated,
                "observed_at": obs.observed_at,
                "genesis_hash": obs.genesis_hash,
            },
            "reimbursement_note": (
                "Reproduction work is reimbursed per run at the published rate; this build "
                "records the policy but moves no funds."
            ),
        }


def question_banks(ctx: AppContext) -> dict:
    with tx(ctx.engine) as conn:
        return banks.public_banks(conn, ctx.profile(conn))


def status_page(ctx: AppContext) -> dict:
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        ws = conn.execute(select(workers)).all()
        obs = conn.execute(
            select(chain_observations).where(chain_observations.c.network == ctx.settings.network)
        ).first()
        inc = conn.execute(select(incidents).order_by(incidents.c.started_at.desc()).limit(20)).all()
        stuck = conn.execute(
            select(func.count())
            .select_from(jobs)
            .where(jobs.c.status == "leased", jobs.c.lease_expires_at < now())
        ).scalar()
        return {
            "profile": profile.profile_id,
            "workers": [
                {
                    "id": w.id,
                    "online": bool(w.last_heartbeat and now() - w.last_heartbeat < timedelta(seconds=120)),
                    "safe_and_ready": w.ready,
                    "provider": w.provider,
                    "untrusted_code_isolation": bool(w.readiness.get("untrusted_code_isolation")),
                }
                for w in ws
            ],
            "fixed_scores": worker_fixed_scores(ws, current_champion(conn, profile.profile_id).version),
            "expired_leases_waiting_for_sweep": stuck,
            "chain": None
            if not obs
            else {
                "network": obs.network,
                "finalized_number": obs.finalized_number,
                "simulated": obs.simulated,
                "observed_at": obs.observed_at,
            },
            "incidents": [
                {
                    "id": i.id,
                    "severity": i.severity,
                    "title": i.title,
                    "summary": i.public_summary,
                    "started_at": i.started_at,
                    "resolved_at": i.resolved_at,
                }
                for i in inc
            ],
            "meta": meta(ctx),
        }


def audit_page(ctx: AppContext, public_only: bool, cursor: str | None, limit: int = 50) -> dict:
    from ..store.schema import audit_events

    with tx(ctx.engine) as conn:
        q = select(audit_events).order_by(audit_events.c.id.desc()).limit(limit + 1)
        if public_only:
            q = q.where(audit_events.c.public)
        c = decode_cursor(cursor)
        if c:
            q = q.where(audit_events.c.id < c[0])
        rows = conn.execute(q).all()
        more = len(rows) > limit
        rows = rows[:limit]
        return {
            "items": [
                {
                    "id": r.id,
                    "at": r.at,
                    "actor": r.actor if not public_only else mask_hotkey(r.actor),
                    "action": r.action,
                    "subject_type": r.subject_type,
                    "subject_id": r.subject_id,
                    "data": r.data,
                    "hash": r.hash,
                }
                for r in rows
            ],
            "next_cursor": encode_cursor([rows[-1].id]) if more and rows else None,
        }


def verify_audit(ctx: AppContext) -> dict:
    from ..store import audit as audit_mod

    with tx(ctx.engine) as conn:
        ok, n, bad = audit_mod.verify_chain(conn)
        return {"ok": ok, "events_checked": n, "first_bad_event_id": bad}


# Status groups shown on the miners' dashboard. Every state belongs to exactly one group.
DASHBOARD_GROUPS: dict[str, frozenset[str]] = {
    "in_progress": frozenset(s.value for s in ACTIVE),
    "waiting": frozenset({S.PREFLIGHT_PASSED.value, S.WAITLISTED.value, S.INVITED.value}),
    "promoted": frozenset({S.PROMOTED.value}),
    "rejected": frozenset(
        {
            S.NOT_PROMOTED.value,
            S.REJECTED_PREFLIGHT.value,
            S.REJECTED_SCREEN.value,
            S.REVIEW_REJECTED.value,
            S.EXPIRED_UNREGISTERED.value,
        }
    ),
    "closed": frozenset({S.WITHDRAWN.value, S.OPERATOR_FAILED.value}),
}


def workflow(profile) -> list[dict]:
    """The whole path a submission takes, with the numbers taken from the rules that will run it, so the
    site cannot drift from the evaluator. GPU time is in centi-GPU-hours."""
    from ramcove_evaluator.pipeline import CHECK_CENTI, QUALITY_CENTI, RUN_CENTI

    q = profile.question_bank
    screening = q.screening_long + q.screening_general
    offline = q.offline_long + q.offline_general
    rep = profile.replacement
    env = profile.envelope
    step_pct = rep.grid_step_ppm / 1e4
    paired = profile.reading is not None and profile.reading.version == "2.0"
    faster_pct = ((1 + rep.grid_step_ppm / 1e6) ** profile.reading.load_steps - 1) * 100 if paired else 0.0
    ctl_s, live_s, soak_s = profile.check_windows_s()
    if paired:
        reading_what = (
            f"The champion's own traffic, {faster_pct:.2f}% faster: the {profile.reading.schedules} secret schedules "
            "of this bank period, which the champion ran at its fixed score. On each one the challenger must keep "
            "at least the champion's share of requests within the limits; it stops at the first schedule it does "
            "not hold."
        )
        rule_what = (
            f"Holding all {profile.reading.schedules} schedules clears the champion's score: a win counts as a gain "
            f"of exactly {faster_pct:.2f}%, above the {rep.delta_ppm / 1e4:.0f}% margin. A loss is shown as below "
            f"+{faster_pct:.1f}%."
        )
    else:
        reading_what = (
            f"Eight-minute runs, starting at the champion's fixed score and stepping up {step_pct:.0f}% "
            "after every run that passes the gates. The reading is the last rate that passed; it stops "
            "at the first run that fails."
        )
        rule_what = (
            f"A reading at or below {rep.delta_ppm / 1e4:.0f}% loses. One at or above "
            f"{rep.clear_win_ppm / 1e4:.0f}% wins. In between, one more reading is taken and the average "
            "of the two must clear the margin."
        )
    if profile.fast_checks:
        checks_what = (
            "Only for a winner, cheapest first, stopping at the first one it fails: attainment across context "
            "bands and memory evidence at a 25% smaller cache budget (both before question quality), then short "
            f"requests for {ctl_s / 60:.0f} minutes, real multi-turn conversations for {live_s / 60:.0f} minutes "
            f"and a {soak_s / 60:.0f}-minute soak at 90% of the measured capacity. Drawn from the reserve rather "
            "than the submission's booking."
        )
    else:
        checks_what = (
            "Only for a winner, and drawn from the reserve rather than the submission's booking: attainment "
            "across context bands, memory evidence at a 25% smaller cache budget, a short-request "
            "control, real multi-turn conversations, and an hour-long soak at 90% of the measured "
            "capacity."
        )
    return [
        {
            "key": "preflight",
            "name": "Free checks",
            "what": "Signature, manifest, patch scope and duplicate check. No GPU and no queue place yet.",
            "when": "Every submission",
            "gpu_centi": 0,
            "states": ["preflight_passed", "rejected_preflight"],
        },
        {
            "key": "admission",
            "name": "Queue place",
            "what": (
                f"Free. A hotkey registered on the subnet joins the queue, booking {env.total() / 100:.2f} "
                "GPU-hours: screening plus one evaluation. The admission block and index fix the order. "
                "While evaluation capacity is fully booked, the submission waits on the free waiting list."
            ),
            "when": "After the free checks, when capacity is free",
            "gpu_centi": 0,
            "states": ["waitlisted", "invited", "admitted"],
        },
        {
            "key": "screen",
            "name": "Screening",
            "what": (
                f"Build, engine start, {screening:,} questions from this week's operator bank and the memory "
                "ceiling. A failure here ends the submission."
            ),
            "when": "Once, before any measurement",
            "gpu_centi": env.screen,
            "states": ["screening", "rejected_screen"],
        },
        {
            "key": "reading",
            "name": "Capacity reading",
            "what": reading_what,
            "when": "First part of the evaluation",
            "gpu_centi": RUN_CENTI,
            "states": ["eval_queued", "evaluating"],
        },
        {
            "key": "rule",
            "name": "The rule",
            "what": rule_what,
            "when": "As soon as the reading is in",
            "gpu_centi": 0,
            "states": ["evaluating", "not_promoted"],
        },
        {
            "key": "quality",
            "name": "Question quality",
            "what": (
                f"Only for a challenger whose reading clears the champion's score: it answers all {offline:,} "
                "bank questions. Its answers are set against the champion's answers to the same questions and "
                "against a frozen reference. Failing ends the evaluation; a challenger below the champion's "
                "score cannot win whatever its answers are, so it skips this step."
            ),
            "when": "After a reading that clears the rule",
            "gpu_centi": QUALITY_CENTI + CHECK_CENTI,
            "states": ["evaluating"],
        },
        {
            "key": "winner_checks",
            "name": "Winner checks",
            "what": checks_what,
            "when": "Only after a winning reading",
            "gpu_centi": env.winner_checks,
            "states": ["evaluating"],
        },
        {
            "key": "promotion",
            "name": "Promotion",
            "what": (
                "The new champion's code is published and the weight plan is written. It keeps the score "
                "it won with and the baselines its evaluation measured: nothing is measured again."
            ),
            "when": "In admission order",
            "gpu_centi": 0,
            "states": ["in_review", "result_held", "ready_for_promotion", "promoted"],
        },
    ]


def king_slots_view(conn, ctx: AppContext, profile_id: str) -> tuple[list[dict], dict[int, str]]:
    """King of the hill, for public display: the five slots, who holds each (masked), its share of the miner
    allocation and whether it is paid. Also returns the full hotkey per occupied slot, for internal use."""
    excluded = set((ctx.setting(conn, "excluded_hotkeys", {}) or {}).get("hotkeys") or {})
    uids = hotkey_uids(ctx, conn)
    queue = king_queue(conn, profile_id)
    shares = slot_shares(10_000, range(1, len(queue) + 1))
    view: list[dict] = []
    holders: dict[int, str] = {}
    for slot in range(1, KING_SLOTS + 1):
        k = queue[slot - 1] if slot <= len(queue) else None
        if k is not None:
            holders[slot] = k.author_hotkey
        view.append(
            {
                "slot": slot,
                "version": k.version if k else None,
                "author": mask_hotkey(k.author_hotkey) if k else None,
                "author_uid": uids.get(k.author_hotkey) if k else None,
                "status": k.status if k else "empty",
                "share_bp": shares[slot],
                "eligible": k is not None
                and k.status in ("current", "superseded")
                and k.author_hotkey not in excluded,
                "promoted_at": k.promoted_at if k else None,
            }
        )
    return view, holders


def _calibration_simulated(conn) -> bool:
    """Whether the champion's fixed score came from a simulated worker. Without a calibration job in this
    database (a score carried over from an earlier deployment), the score is real when a GPU worker that is not
    simulated holds it; with neither, nothing real has been measured."""
    row = conn.execute(
        select(jobs.c.simulated)
        .where(jobs.c.stage == "calibration", jobs.c.status == "done")
        .order_by(jobs.c.updated_at.desc())
        .limit(1)
    ).first()
    if row is not None:
        return bool(row.simulated)
    held_by_real_gpu = conn.execute(
        select(workers.c.id).where(
            workers.c.enabled.is_(True),
            workers.c.calibrated_champion_version.is_not(None),
            ~workers.c.provider.startswith("simulated"),
        )
    ).first()
    return held_by_real_gpu is None


def gpu_workers(conn) -> dict:
    """Enabled workers by kind: real GPU workers versus the simulated provider."""
    rows = conn.execute(select(workers.c.provider).where(workers.c.enabled.is_(True))).all()
    sim = sum(1 for r in rows if r.provider.startswith("simulated"))
    return {"real": len(rows) - sim, "simulated": sim}


def champion_measurement(conn, champ) -> dict:
    """Capacity is measured per worker, so two numbers on this site have different baselines: the champion's
    capacity is one worker's measurement, and its gain was taken against the fixed score of the worker that
    judged it. Say both, or a reader cannot reconcile them.

    A first reading close to the margin gets a second one on the same job, and the gain is then the average of
    the two, so every reading of the decisive evaluation is listed."""
    out: dict = {
        "measured_against_milli_rps": None,
        "measured_on_worker": None,
        "reading_milli_rps": None,
        "readings": [],
    }
    if not champ or not champ.submission_id:
        return out
    row = conn.execute(
        select(comparisons)
        .where(comparisons.c.submission_id == champ.submission_id, comparisons.c.status == "measured")
        .order_by(comparisons.c.created_at.desc())
    ).first()
    if row:
        readings = conn.execute(
            select(comparisons)
            .where(comparisons.c.job_id == row.job_id, comparisons.c.status == "measured")
            .order_by(comparisons.c.created_at)
        ).all()
        out.update(
            measured_against_milli_rps=row.champion_milli_rps,
            measured_on_worker=row.worker,
            reading_milli_rps=row.challenger_milli_rps,
            readings=[
                {"reading_milli_rps": r.challenger_milli_rps, "against_milli_rps": r.champion_milli_rps}
                for r in readings
            ],
        )
    return out


def worker_fixed_scores(ws, champion_version: int | None) -> list[dict]:
    """Each worker's own fixed score for the champion it has calibrated. The spread between workers is real
    and is why a gain is never taken against another worker's number."""
    out = []
    for w in ws:
        cal = (w.readiness or {}).get("calibration") or {}
        if cal.get("capacity_milli_rps"):
            out.append(
                {
                    "worker": w.id,
                    "champion_version": w.calibrated_champion_version,
                    "current": w.calibrated_champion_version == champion_version,
                    "fixed_score_milli_rps": cal.get("capacity_milli_rps"),
                    "tight_fixed_score_milli_rps": cal.get("tight_capacity_milli_rps"),
                    "measured_at": w.calibrated_at,
                }
            )
    return sorted(out, key=lambda r: r["worker"])


def dashboard_group(state: str) -> str:
    for group, states in DASHBOARD_GROUPS.items():
        if state in states:
            return group
    if state == ROLLED_BACK:
        return "closed"
    return "in_progress"


ROLLED_BACK = "rolled_back"


def rolled_back_versions(conn) -> dict[str, int]:
    """Submissions whose latest crowning was rolled back, with that champion version. The submission
    itself stays promoted in the record; public views show it as rolled back, not as the champion. A stack
    restored by a later rollback is crowned again, so it is not in this map."""
    latest: dict[str, tuple[int, str]] = {}
    for sid, version, status in conn.execute(
        select(champions.c.submission_id, champions.c.version, champions.c.status).where(
            champions.c.submission_id.is_not(None)
        )
    ):
        if sid not in latest or version > latest[sid][0]:
            latest[sid] = (version, status)
    return {sid: v for sid, (v, status) in latest.items() if status == "rolled_back"}


def shown_state(r, rolled: dict[str, int]) -> dict:
    """The state, its label and the outcome a public view shows for one submission row."""
    if r.state == S.PROMOTED.value and r.id in rolled:
        return {
            "state": ROLLED_BACK,
            "state_label": "Rolled back",
            "outcome": {
                "code": ROLLED_BACK,
                "summary": f"Crowned as champion version {rolled[r.id]}, then rolled back; "
                "it holds no king slot.",
            },
        }
    return {
        "state": r.state,
        "state_label": STAGE_LABEL.get(r.state, r.state),
        "outcome": {"code": None, "summary": None}
        if r.state in HELD_STATES
        else {"code": r.outcome_code, "summary": r.outcome_summary},
    }


# ------------------------------------------------------------------ searchable lists
#
# The dashboard carries only the latest submissions and the leading miners. These lists cover every one of
# them, a page at a time, searched, filtered and sorted in the database.

# What each filter covers, by the state a row shows. In review and held results both show "Finalizing", so
# they always share a filter. A rolled-back champion is a promoted row shown as rolled back: it is filtered by
# id, out of "king" and into "closed".
LIST_STATUSES: dict[str, frozenset[str]] = {
    "queued": DASHBOARD_GROUPS["waiting"] | {S.ADMITTED.value},
    "screening": frozenset({S.SCREENING.value}),
    "evaluating": frozenset(
        {
            S.EVAL_QUEUED.value,
            S.EVALUATING.value,
            S.REPRODUCE_QUEUED.value,
            S.REPRODUCING.value,
            S.IN_REVIEW.value,
            S.RESULT_HELD.value,
            S.READY_FOR_PROMOTION.value,
        }
    ),
    "king": DASHBOARD_GROUPS["promoted"],
    "rejected": DASHBOARD_GROUPS["rejected"],
    "closed": DASHBOARD_GROUPS["closed"],
}
LIST_SORTS = ("updated", "newest", "oldest", "gain")
MINER_SORTS = ("rank", "sent", "won", "gain")
SEARCH_MAX = 120

# a gain that is not public yet sorts as no gain, so a row's place never hints at it
_PUBLIC_GAIN = case(
    (submissions.c.state.in_(sorted(GAIN_HELD_STATES)), None),
    else_=func.coalesce(submissions.c.bound_gain_ppm, submissions.c.first_gain_ppm),
)
_LIST_ORDER = {
    "updated": (submissions.c.updated_at.desc(), submissions.c.id),
    "newest": (submissions.c.created_at.desc(), submissions.c.id),
    "oldest": (submissions.c.created_at.asc(), submissions.c.id),
    "gain": (_PUBLIC_GAIN.desc().nulls_last(), submissions.c.updated_at.desc(), submissions.c.id),
}

_UID_QUERY = re.compile(r"^(?:uid\s*[:#]?\s*|#)(\d{1,5})$", re.IGNORECASE)
_SS58 = "1-9A-HJ-NP-Za-km-z"
# a masked hotkey as the site shows it, "5HGkkh…cgch" (or typed with three dots)
_MASKED_QUERY = re.compile(rf"^([{_SS58}]{{2,}})\s*(?:…|\.{{2,3}})\s*([{_SS58}]{{2,}})$")


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search(q: str) -> tuple[str, Any] | None:
    """What a search box query asks for: ("uid", n), ("masked", (head, tail)) or ("text", q)."""
    q = (q or "").strip()[:SEARCH_MAX]
    if not q:
        return None
    if m := _UID_QUERY.match(q):
        return "uid", int(m.group(1))
    if m := _MASKED_QUERY.match(q):
        return "masked", (m.group(1), m.group(2))
    return "text", q


def _hotkey_matches(hk: str | None, uid: int | None, query: tuple[str, Any]) -> bool:
    kind, v = query
    if kind == "uid":
        return uid == v
    if kind == "masked":
        return bool(hk) and hk.startswith(v[0]) and hk.endswith(v[1])
    return bool(hk) and len(v) >= 3 and hk.startswith(v) or (v.isdigit() and uid == int(v))


def _search_clause(query: tuple[str, Any] | None, uids: dict[str, int]):
    """Rows matching a search: by submission id or lineage (any part, any case), by hotkey (its start, the
    full key, or the masked form), or by UID ("uid 3", "#3", or a bare number)."""
    if query is None:
        return None
    kind, v = query
    col = submissions.c
    if kind == "uid":
        hks = [hk for hk, u in uids.items() if u == v]
        return col.hotkey.in_(hks) if hks else false()
    if kind == "masked":
        return and_(
            col.hotkey.like(_like(v[0]) + "%", escape="\\"), col.hotkey.like("%" + _like(v[1]), escape="\\")
        )
    pat = "%" + _like(v) + "%"
    parts = [col.id.ilike(pat, escape="\\"), col.lineage.ilike(pat, escape="\\")]
    if len(v) >= 3:
        parts.append(col.hotkey.like(_like(v) + "%", escape="\\"))
    if v.isdigit():
        hks = [hk for hk, u in uids.items() if u == int(v)]
        if hks:
            parts.append(col.hotkey.in_(hks))
    return or_(*parts)


def _status_clause(status: str, rolled: dict[str, int]):
    if status not in LIST_STATUSES:
        return None  # "all"
    clause = submissions.c.state.in_(sorted(LIST_STATUSES[status]))
    ids = list(rolled)
    if status == "king" and ids:
        clause = and_(clause, submissions.c.id.not_in(ids))
    if status == "closed" and ids:
        clause = or_(clause, and_(submissions.c.state == S.PROMOTED.value, submissions.c.id.in_(ids)))
    return clause


def _page(total: int, page: int, size: int) -> tuple[int, int]:
    pages = max(1, -(-total // size))
    return min(max(1, page), pages), pages


def submissions_page(
    ctx: AppContext, status: str = "all", q: str = "", sort: str = "updated", page: int = 1, size: int = 25
) -> dict:
    """One page of the public submission list, over every submission: filtered by status, searched, sorted.
    Rows are the dashboard's own list entries (public fields only, masked hotkeys)."""
    sort = sort if sort in LIST_SORTS else "updated"
    size = min(max(1, size), 100)
    query = _search(q)
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        uids = hotkey_uids(ctx, conn)
        rolled = rolled_back_versions(conn)
        where = [submissions.c.profile_id == profile.profile_id]
        where += [c for c in (_status_clause(status, rolled), _search_clause(query, uids)) if c is not None]
        total = conn.execute(select(func.count()).select_from(submissions).where(*where)).scalar() or 0
        page, pages = _page(total, page, size)
        rows = conn.execute(
            select(submissions)
            .where(*where)
            .order_by(*_LIST_ORDER[sort])
            .limit(size)
            .offset((page - 1) * size)
        ).all()
        items = _list_items(ctx, conn, profile, rows, uids, _below_gains(conn, profile), rolled, now())
    return {
        "items": items,
        "total": total,
        "page": page,
        "pages": pages,
        "size": size,
        "status": status if status in LIST_STATUSES else "all",
        "q": (q or "").strip()[:SEARCH_MAX],
        "sort": sort,
    }


def miners_page(ctx: AppContext, q: str = "", sort: str = "rank", page: int = 1, size: int = 25) -> dict:
    """One page of every miner's record, searched by hotkey or UID and sorted: by rank (king slots, wins, best
    gain), by submissions sent, by wins, or by best final gain."""
    sort = sort if sort in MINER_SORTS else "rank"
    size = min(max(1, size), 100)
    query = _search(q)
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        champ = current_champion(conn, profile.profile_id)
        uids = hotkey_uids(ctx, conn)
        _, holders = king_slots_view(conn, ctx, profile.profile_id)
        board = _miner_records(
            conn, profile, uids, _below_gains(conn, profile), rolled_back_versions(conn), champ, holders
        )
    if query is not None:
        board = [(hk, m) for hk, m in board if _hotkey_matches(hk, m["uid"], query)]
    records = [m for _, m in board]
    if sort == "sent":
        records.sort(key=lambda m: -m["submissions"])
    elif sort == "won":
        records.sort(key=lambda m: -m["promoted"])
    elif sort == "gain":
        records.sort(
            key=lambda m: -(m["best_bound_gain_ppm"] if m["best_bound_gain_ppm"] is not None else -(10**9))
        )
    page, pages = _page(len(records), page, size)
    return {
        "items": records[(page - 1) * size : page * size],
        "total": len(records),
        "page": page,
        "pages": pages,
        "size": size,
        "q": (q or "").strip()[:SEARCH_MAX],
        "sort": sort,
    }


def _list_items(ctx: AppContext, conn, profile, rows, uids, below, rolled, at) -> list[dict]:
    """The public list entry of each submission row: masked hotkey, public state, live stage, run time, and the
    gain only once it is final."""
    shas = {r.artifact_sha256 for r in rows if r.artifact_sha256}
    arts = (
        {a.sha256: a for a in conn.execute(select(artifacts).where(artifacts.c.sha256.in_(shas)))}
        if shas
        else {}
    )
    ids = [r.id for r in rows]
    live_jobs = {}
    runs: dict[str, list] = {}
    paired: dict[str, dict] = {}
    rule_profiles = {profile.rule_hash(): profile}
    if ids:
        for j in conn.execute(select(jobs).where(jobs.c.submission_id.in_(ids)).order_by(jobs.c.created_at)):
            if j.status in ("queued", "leased"):
                live_jobs.setdefault(j.submission_id, j)
            if j.rule_hash and j.rule_hash not in rule_profiles:
                rule_profiles[j.rule_hash] = ctx.profile_by_hash(conn, j.rule_hash)
            job_profile = rule_profiles.get(j.rule_hash or "", profile)
            runs.setdefault(j.submission_id, []).append((j.stage, job_run(j, job_profile, at)))
            if j.stage == "full" and j.result:
                pr = paired_result(j.result, job_profile)
                if pr:
                    paired[j.submission_id] = {k: v for k, v in pr.items() if k != "rows"}
    items = []
    for r in rows:
        art = arts.get(r.artifact_sha256)
        job = live_jobs.get(r.id)
        shown = shown_state(r, rolled)
        items.append(
            {
                "submission_id": r.id,
                "hotkey": mask_hotkey(r.hotkey),
                "uid": uids.get(r.hotkey),
                "lineage": r.lineage,
                # public lists name a submission by its lineage; a description only once it is a champion
                "method": (art.manifest.get("title") or art.manifest.get("method"))
                if art and r.state == "promoted"
                else None,
                "mechanism": art.manifest.get("mechanism") if art and r.state == "promoted" else None,
                "trusted_fixture": art.trusted_fixture if art else None,
                "state": shown["state"],
                "state_label": shown["state_label"],
                "group": dashboard_group(shown["state"]),
                "current_stage": None
                if job is None
                else {
                    "stage": job.stage,
                    "status": job.status,
                    "worker": job.lease_worker if job.status == "leased" else None,
                    "progress": job.progress,
                    "progress_label": progress_label(job.progress),
                    "progress_at": job.progress_at,
                    # while leased, updated_at is the lease time (progress events do not touch it)
                    "timeline": running_view(
                        job.stage, job.progress, job.progress_at, job.updated_at, at, profile
                    )
                    if job.status == "leased"
                    else None,
                },
                "first_gain_ppm": None if r.state in GAIN_HELD_STATES else r.first_gain_ppm,
                "bound_gain_ppm": None if r.state in GAIN_HELD_STATES else r.bound_gain_ppm,
                "gain_below_ppm": None if r.state in GAIN_HELD_STATES else below.get(r.id),
                # reading rule 2.0: schedules held, and how far the lost one fell short
                "paired": None if r.state in GAIN_HELD_STATES else paired.get(r.id),
                "run_time": run_summary(runs.get(r.id, [])),
                "outcome": shown["outcome"] if shown["outcome"]["code"] else None,
                "created_at": r.created_at,
                "updated_at": r.updated_at,
            }
        )
    return items


def _miner_records(conn, profile, uids, below, rolled, champ, holders) -> list[tuple[str | None, dict]]:
    """Every miner's record, by full hotkey, best first: king slots, then wins, then best gain. The records
    carry only public fields (masked hotkey, UID, counts, the best final gain)."""
    miners: dict[str, dict] = {}
    for r in conn.execute(
        select(
            submissions.c.id, submissions.c.hotkey, submissions.c.state, submissions.c.bound_gain_ppm
        ).where(submissions.c.profile_id == profile.profile_id)
    ):
        m = miners.setdefault(
            r.hotkey,
            {
                "hotkey": mask_hotkey(r.hotkey),
                "uid": uids.get(r.hotkey),
                "submissions": 0,
                "promoted": 0,
                "rejected": 0,
                "best_bound_gain_ppm": None,
                "best_gain_below_ppm": None,
            },
        )
        m["submissions"] += 1
        if r.id in rolled:  # rolled back: neither a promotion nor a gain that stands
            continue
        group = dashboard_group(r.state)
        if group in ("promoted", "rejected"):
            m[group] += 1
        if r.bound_gain_ppm is not None and r.state not in GAIN_HELD_STATES:
            best = m["best_bound_gain_ppm"]
            m["best_bound_gain_ppm"] = r.bound_gain_ppm if best is None else max(best, r.bound_gain_ppm)
            if r.id in below:
                bb = m["best_gain_below_ppm"]
                m["best_gain_below_ppm"] = below[r.id] if bb is None else max(bb, below[r.id])
    champ_hotkey = champ.author_hotkey if champ else None
    slots_of = {hk: sorted(s for s, h in holders.items() if h == hk) for hk in set(holders.values())}
    board = sorted(
        miners.items(),
        key=lambda kv: (
            min(slots_of.get(kv[0]) or [KING_SLOTS + 1]),
            -kv[1]["promoted"],
            # 0.00% is a gain like any other; only a miner without a final gain sorts last
            -(kv[1]["best_bound_gain_ppm"] if kv[1]["best_bound_gain_ppm"] is not None else -(10**9)),
        ),
    )
    return [
        (hk, {**m, "is_champion": hk == champ_hotkey, "king_slots": slots_of.get(hk, [])}) for hk, m in board
    ]


def dashboard(ctx: AppContext, limit: int = 80) -> dict:
    """Everything a miner needs at a glance: the champion, where every submission stands, why the
    rejected ones ended, and how each miner is doing. Public fields only; hotkeys are masked."""
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        champ = current_champion(conn, profile.profile_id)
        uids = hotkey_uids(ctx, conn)
        below = _below_gains(conn, profile)
        by_state = dict(
            conn.execute(
                select(submissions.c.state, func.count())
                .where(submissions.c.profile_id == profile.profile_id)
                .group_by(submissions.c.state)
            ).all()
        )
        counts = {g: 0 for g in DASHBOARD_GROUPS}
        for state, n in by_state.items():
            counts[dashboard_group(state)] += n
        rolled = rolled_back_versions(conn)
        n_rolled = 0
        if rolled:  # rolled back: no longer counted with the kings
            n_rolled = conn.execute(
                select(func.count()).where(
                    submissions.c.profile_id == profile.profile_id,
                    submissions.c.id.in_(list(rolled)),
                    submissions.c.state == S.PROMOTED.value,
                )
            ).scalar()
            counts["promoted"] -= n_rolled
            counts["closed"] += n_rolled
        list_counts = {k: sum(by_state.get(s, 0) for s in v) for k, v in LIST_STATUSES.items()}
        list_counts["king"] -= n_rolled
        list_counts["closed"] += n_rolled
        list_counts["all"] = sum(by_state.values())
        rows = conn.execute(
            select(submissions)
            .where(submissions.c.profile_id == profile.profile_id)
            .order_by(submissions.c.updated_at.desc(), submissions.c.id)
            .limit(limit)
        ).all()
        at = now()
        items = _list_items(ctx, conn, profile, rows, uids, below, rolled, at)
        # over every rejected submission, not only the latest ones listed
        reasons = [
            {"code": code, "count": n, "example": example}
            for code, n, example in conn.execute(
                select(submissions.c.outcome_code, func.count(), func.min(submissions.c.outcome_summary))
                .where(
                    submissions.c.profile_id == profile.profile_id,
                    submissions.c.state.in_(sorted(DASHBOARD_GROUPS["rejected"])),
                    submissions.c.outcome_code.is_not(None),
                )
                .group_by(submissions.c.outcome_code)
            )
        ]
        kings, holders = king_slots_view(conn, ctx, profile.profile_id)
        leaderboard = _miner_records(conn, profile, uids, below, rolled, champ, holders)
        return {
            "profile": {
                "id": profile.profile_id,
                "version": profile.version,
                "title": profile.title,
                "gpu": profile.hardware.gpu.split(" (")[0],
            },
            "champion": {
                "version": champ.version,
                "author": mask_hotkey(champ.author_hotkey),
                "author_uid": uids.get(champ.author_hotkey) if champ.author_hotkey else None,
                "is_baseline": champ.author_hotkey is None,
                "capacity_milli_rps": champ.capacity_milli_rps,
                "bound_gain_ppm": champ.bound_gain_ppm,
                "promoted_at": champ.promoted_at,
                **champion_measurement(conn, champ),
            },
            "kings": kings,
            "king_slots": KING_SLOTS,
            "fixed_scores": worker_fixed_scores(
                conn.execute(select(workers)).all(), champ.version if champ else None
            ),
            "counts": counts,
            "total": sum(counts.values()),
            "workflow": workflow(profile),
            "running": running_calibrations(conn, profile, at)
            + [i for i in items if i["current_stage"] and i["current_stage"].get("status") == "leased"],
            "items": items,
            "rejection_reasons": sorted(reasons, key=lambda e: (-e["count"], e["code"])),
            "list_counts": list_counts,
            "miners": [m for _, m in leaderboard][:20],
            "miners_total": len(leaderboard),
            "simulated": ctx.settings.simulated_chain,
            "generated_at": now(),
        }


def running_calibrations(conn, profile, at) -> list[dict]:
    """Calibrations on a GPU now, shaped like a running submission so the dashboard lists them with the rest.
    A calibration belongs to no submission: it measures the champion's fixed score on one worker, which every
    challenger on that worker is then compared with."""
    return [
        {
            "submission_id": None,
            "kind": "calibration",
            "champion_version": j.champion_version,
            "worker": j.lease_worker,
            "hotkey": None,
            "lineage": "calibration",
            "method": f"Champion v{j.champion_version} calibration on {j.lease_worker}",
            "mechanism": None,
            "trusted_fixture": None,
            "state": "calibrating",
            "state_label": "Measuring the champion's fixed score on this worker",
            "current_stage": {
                "stage": "calibration",
                "status": j.status,
                "progress": j.progress,
                "progress_label": progress_label(j.progress),
                "progress_at": j.progress_at,
                "timeline": running_view("calibration", j.progress, j.progress_at, j.updated_at, at, profile),
            },
        }
        for j in conn.execute(
            select(jobs)
            .where(
                jobs.c.profile_id == profile.profile_id,
                jobs.c.stage == "calibration",
                jobs.c.status == "leased",
            )
            .order_by(jobs.c.created_at)
        )
    ]


def champion_stack(conn, profile_id: str, version: int) -> list[dict]:
    """The champion patches that make up a champion's stack, oldest first: each champion's code is a patch on
    the champion it declared as its parent, down to the baseline (version 0, which has no patch)."""
    chain: list[dict] = []
    seen: set[int] = set()
    while version and version not in seen:
        seen.add(version)
        row = conn.execute(
            select(champions).where(champions.c.profile_id == profile_id, champions.c.version == version)
        ).first()
        if row is None or not row.artifact_sha256:
            break
        art = conn.execute(select(artifacts).where(artifacts.c.sha256 == row.artifact_sha256)).first()
        chain.append(
            {
                "version": row.version,
                "author": mask_hotkey(row.author_hotkey),
                "artifact_sha256": row.artifact_sha256,
                "method": (art.manifest or {}).get("method") if art else None,
                "download": f"/v1/champions/{row.version}/artifact",
            }
        )
        version = int((art.manifest or {}).get("parent_champion_version", 0)) if art else 0
    return list(reversed(chain))


def engine_args_for(profile) -> dict | None:
    """The engine arguments file the profile pins by hash. A new profile version that keeps the same arguments
    (1.2.0 changed only a latency allowance) pins the same file, so the file is found by its hash, not its name."""
    want = profile.engine.args_sha256
    if not want:
        return None
    for path in sorted((ROOT / "config" / "engine_args").glob("*.json")):
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() == want:
            return json.loads(raw)
    return None


def champion_code(ctx: AppContext) -> dict:
    """What a miner downloads to build on the champion: the champion's patches in order (a few kilobytes), the
    engine commit they apply to, and the engine settings. RamCove does not host the engine itself."""
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        champ = current_champion(conn, profile.profile_id)
        return {
            "engine": profile.engine.model_dump(),
            "model": {"repo": profile.model.repo, "revision": profile.model.revision},
            "engine_args": engine_args_for(profile),
            "current_champion_version": champ.version,
            "patches": champion_stack(conn, profile.profile_id, champ.version),
        }


def champion_artifact(ctx: AppContext, version: int) -> bytes:
    """A promoted champion's code is public: its signed artifact, a tar.gz with manifest.json and patch.diff."""
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        row = conn.execute(
            select(champions).where(
                champions.c.profile_id == profile.profile_id, champions.c.version == version
            )
        ).first()
        if row is None:
            raise ServiceError("not_found", f"there is no champion version {version}", 404)
        if not row.artifact_sha256:
            raise ServiceError(
                "baseline", "version 0 is the unmodified engine at the pinned commit; it has no patch", 404
            )
        art = conn.execute(select(artifacts).where(artifacts.c.sha256 == row.artifact_sha256)).first()
    return ctx.artifacts.get(art.storage_key)
