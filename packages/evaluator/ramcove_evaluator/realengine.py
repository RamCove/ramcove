"""Real-engine stacks: the evaluation stages driven against a running engine over its OpenAI-compatible API.

The simulated path (``target.simulate_run``) models a serving stack; this module measures one. It keeps the
protocol unchanged: the same question items (``taskgen``), the same open-loop schedules (``loadgen``), the same
per-request qualification rule as the simulator, and the same per-run gates. What it adds is what the
simulator never needed:

- **Prompt text.** A question item carries only its length, its group and its answer. Each becomes a register of
  records sized with the model's tokenizer, with the answer planted early, in the middle or late as the item's
  group says, and a question about it. The answer must be on the first line; output length is fixed at the
  item's output length (``min_tokens`` = ``max_tokens``), so decode work is identical for every stack.
- **Real timing.** Requests are streamed; time to first token, gaps between tokens and end-to-end time are
  measured on the client from each request's scheduled time.
- **Engine control.** The worker's isolation provider owns the engine (one stack on the GPU at a time). A stack
  asks it for an engine at a cache budget; the full budget is the profile's engine settings, a smaller budget
  is a share of the full budget's measured cache memory.

Trust: the measuring code here runs on the worker host, outside the engine's container. The engine only
answers requests.
"""

from __future__ import annotations

import asyncio
import json
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import httpx

from .loadgen import (
    BURST_STARTS,
    DRAIN_S,
    READING_WINDOW_S,
    RunGates,
    paired_schedule,
    pctl_schedule,
    per_run_gates,
    plive_schedule,
    pmem_schedule,
)
from .target import RequestLog
from .taskgen import Item, grade

FULL_BUDGET_GIB = 32.0  # the pipeline's budgets are simulator units; a real stack reads them as a share
MAX_MODEL_LEN = 32768
TEMPLATE_OVERHEAD = 48  # chat-template tokens around one user message
DEPTS = ["billing", "logistics", "research", "legal", "support", "facilities", "audit", "sales", "security"]


class EngineStartFailed(RuntimeError):
    """The engine did not start (a candidate's patch broke it, or it ran out of memory at start)."""


class EngineControl(Protocol):
    """Provided by the worker's isolation provider."""

    def ensure(self, stack: RealStack, kv_share: float) -> str:
        """Start (or keep) this stack's engine at this share of the full cache budget; return its base URL."""

    def peak_mib(self) -> int:
        """Peak GPU memory used since the last call (MiB), sampled on the host."""

    def ceiling_mib(self) -> int:
        """The profile's memory ceiling for this GPU: device memory minus the margin."""


# ------------------------------------------------------------------------------------------ prompt text
@lru_cache(maxsize=2)
def _tokenizer(model_dir: str):
    from tokenizers import Tokenizer  # only real-engine workers need the tokenizer

    return Tokenizer.from_file(str(Path(model_dir) / "tokenizer.json"))


class Prompts:
    def __init__(self, model_dir: str) -> None:
        self.tok = _tokenizer(model_dir)

    def ntok(self, text: str) -> int:
        return len(self.tok.encode(text, add_special_tokens=False).ids)

    @staticmethod
    def _record(
        rid: int,
        rng: random.Random,
        code: str | None = None,
        checksum: str | None = None,
        shelves: list[str] | None = None,
    ) -> str:
        code = code or f"code-{rng.randrange(10_000, 99_999)}"
        checksum = checksum if checksum is not None else str(rng.randrange(0, 997))
        shelves = shelves or sorted({str(rng.randrange(0, 7)), str(rng.randrange(0, 11))})
        where = f"shelf {shelves[0]}" if len(shelves) == 1 else f"shelves {' and '.join(shelves)}"
        return (
            f"Record R-{rid:06d} was filed by the {rng.choice(DEPTS)} team on day {rng.randrange(1, 365)}; "
            f"its access code is {code}, its checksum value is {checksum}, and it is stored on {where}."
        )

    @staticmethod
    def _question(item: Item, rid: int) -> str:
        if item.kind == "exact":
            return f"What is the access code of record R-{rid:06d}?"
        if item.kind == "numeric":
            return f"What is the checksum value of record R-{rid:06d}?"
        return (
            f"On which shelf numbers is record R-{rid:06d} stored? List every shelf number, smallest first, "
            "separated by commas without spaces."
        )

    def user(self, item: Item, budget_tokens: int) -> str:
        """A register of records sized to ``budget_tokens`` with the item's answer planted by its group."""
        rng = random.Random(item.item_id)
        target = rng.randrange(100_000, 999_999)
        if item.kind == "exact":
            planted = self._record(target, rng, code=item.answer)
        elif item.kind == "numeric":
            planted = self._record(target, rng, checksum=item.answer)
        else:
            planted = self._record(target, rng, shelves=item.answer.split(","))
        head = "Below is a register of records.\n\n"
        tail = (
            f"\n\nQuestion: {self._question(item, target)}\n"
            "Write the answer alone on the first line. Then explain briefly how you found it."
        )
        used = self.ntok(head + planted + tail) + TEMPLATE_OVERHEAD
        sentences: list[str] = []
        while used < budget_tokens:
            rid = rng.randrange(100_000, 999_999)
            if rid == target:
                continue
            s = self._record(rid, rng)
            used += self.ntok(s) + 1
            sentences.append(s)
        if sentences and used > budget_tokens:
            sentences.pop()
        frac = {"position_early": 0.1, "position_middle": 0.5, "position_late": 0.9}.get(
            item.group, rng.uniform(0.2, 0.8)
        )
        sentences.insert(int(round(frac * len(sentences))), planted)
        return head + " ".join(sentences) + tail


def answer_line(text: str) -> str:
    """The first non-empty line, without decoration: the graded answer."""
    for line in text.splitlines():
        s = line.strip().strip("`*\"' ").removeprefix("Answer:").strip().rstrip(".")
        if s:
            return s.replace(" ", "")
    return ""


# ------------------------------------------------------------------------------------------ requests
@dataclass
class _Req:
    at: float
    item: Item
    conv: str
    messages: list[dict]
    prompt_tokens: int


def build_requests(prompts: Prompts, schedule: list[tuple[float, Item, str, bool]]) -> list[_Req]:
    """Render every scheduled request; a follow-up carries its conversation's earlier turns as prepared history
    (the earlier answers are the correct ones), so the engine can reuse the conversation's cached prefix."""
    history: dict[str, list[dict]] = {}
    hist_tokens: dict[str, int] = {}
    out = []
    for at, item, conv, follow in schedule:
        prior = history.get(conv, []) if follow else []
        prior_tok = hist_tokens.get(conv, 0) if follow else 0
        room = MAX_MODEL_LEN - item.output_tokens - 64
        budget = max(256, min(item.prompt_tokens, room - prior_tok))
        while prior and prior_tok + budget > room:  # the window is full: drop the oldest turn pair
            prior = prior[2:]
            prior_tok = sum(prompts.ntok(m["content"]) + TEMPLATE_OVERHEAD for m in prior)
        user = prompts.user(item, budget)
        msgs = [*prior, {"role": "user", "content": user}]
        req = _Req(at, item, conv, msgs, prior_tok + prompts.ntok(user) + TEMPLATE_OVERHEAD)
        out.append(req)
        history[conv] = [*msgs, {"role": "assistant", "content": f"{item.answer}\nFound in the register."}]
        hist_tokens[conv] = req.prompt_tokens + 16
    return out


async def _send(
    client: httpx.AsyncClient,
    base: str,
    model: str,
    req: _Req,
    gates,
    t0: float,
    hard_end: float,
    sched_offset: float | None = None,
) -> tuple[RequestLog, str]:
    """One streamed request, qualified by the simulator's rule (TTFT, end-to-end, stall, output contract)."""
    item = req.item
    loop = asyncio.get_running_loop()
    at = req.at if sched_offset is None else sched_offset
    log = RequestLog(
        f"{req.conv}:{item.item_id}",
        req.conv,
        item.group,
        item.band,
        at,
        "unfinished",
        None,
        None,
        None,
        False,
        0,
        0,
    )
    delay = at - (loop.time() - t0)
    if delay > 0:
        await asyncio.sleep(delay)
    sched_abs = t0 + at
    body = {
        "model": model,
        "messages": req.messages,
        "temperature": 0,
        "seed": 0,
        "max_tokens": item.output_tokens,
        "min_tokens": item.output_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
        "chat_template_kwargs": {"enable_thinking": False},
    }
    state = {"first": None, "last": None, "gap": 0.0, "n": 0, "usage": None}
    text: list[str] = []
    deadline = min(sched_abs + gates.deadline_ms / 1000, hard_end)

    async def stream() -> int:
        async with client.stream("POST", f"{base}/v1/chat/completions", json=body) as r:
            if r.status_code != 200:
                await r.aread()
                return r.status_code
            async for line in r.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                d = json.loads(line[6:])
                if d.get("usage"):
                    state["usage"] = d["usage"].get("completion_tokens")
                for ch in d.get("choices", []):
                    piece = (ch.get("delta") or {}).get("content")
                    if piece:
                        now = loop.time()
                        if state["first"] is None:
                            state["first"] = now
                        elif state["last"] is not None:
                            state["gap"] = max(state["gap"], now - state["last"])
                        state["last"] = now
                        state["n"] += 1
                        text.append(piece)
        return 200

    try:
        code = await asyncio.wait_for(stream(), timeout=max(0.01, deadline - loop.time()))
    except TimeoutError:
        log.status = "timed_out" if deadline < hard_end else "unfinished"
        return log, ""
    except (httpx.HTTPError, OSError, json.JSONDecodeError):
        log.status = "errored"
        return log, ""
    if code != 200:
        log.status = "rejected" if code in (429, 503) else "errored"
        return log, ""
    end = loop.time()
    first = state["first"]
    out = "".join(text)
    log.ttft_ms = int((first - sched_abs) * 1000) if first else None
    log.e2e_ms = int((end - sched_abs) * 1000)
    log.output_tokens = state["usage"] if state["usage"] is not None else state["n"]
    log.tpot_ms = int((end - first) * 1000 / max(1, log.output_tokens - 1)) if first else None
    log.max_gap_ms = int(state["gap"] * 1000)
    log.correct = grade(item, answer_line(out))
    ttft_limit = gates.ttft_base_ms + gates.ttft_per_1k_prompt_ms * req.prompt_tokens / 1000
    e2e_limit = min(gates.deadline_ms, ttft_limit + gates.e2e_per_output_token_ms * item.output_tokens)
    log.contract_ok = log.output_tokens * 2 >= item.output_tokens
    log.e2e_limit_ms = int(e2e_limit)
    ok = (
        log.ttft_ms is not None
        and log.ttft_ms <= ttft_limit
        and log.e2e_ms <= e2e_limit
        and log.max_gap_ms <= gates.stall_ms
        and log.contract_ok
    )
    log.status = "qualified" if ok else "unqualified"
    return log, out


class _Loose:
    """Quality questions are judged on answers only, not latency."""

    deadline_ms = 900_000
    ttft_base_ms, ttft_per_1k_prompt_ms, e2e_per_output_token_ms, stall_ms = 10**9, 0, 0, 10**9


def _limits() -> httpx.Limits:
    return httpx.Limits(max_connections=2000, max_keepalive_connections=2000)


# ------------------------------------------------------------------------------------------ the stack
@dataclass
class RealStack:
    """A serving stack measured on a real engine. ``artifact_sha256`` is None for the profile's baseline."""

    name: str
    engine: EngineControl
    model_dir: str
    served_model: str
    artifact_sha256: str | None = None
    image: str | None = None
    screen_failure: str | None = None  # set by the provider when the stack fails to build or start
    review_flag: str | None = None
    length_ratio_bp: int = 10_000  # output length is fixed by the workload, so the ratio is 1
    simulated: bool = False
    kv_tokens: int | None = None  # the full-budget cache size the engine reported, for the accounting probe
    peak_seen_mib: int = 0  # serving peak, judged against the ceiling
    start_peak_mib: int = 0  # engine start-up peak, reported only
    ceiling_breaches: int = 0
    concurrency: int = 64
    _prompts: Prompts | None = field(default=None, repr=False)

    @property
    def prompts(self) -> Prompts:
        if self._prompts is None:
            self._prompts = Prompts(self.model_dir)
        return self._prompts

    @property
    def exceeds_memory_ceiling(self) -> bool:
        return self.ceiling_breaches > 0

    def _ready(self, kv_share: float) -> str:
        """The engine at this budget, with the memory peak reset once it is serving: the profile's ceiling applies
        to serving, and an engine's start (sizing its cache) briefly fills the GPU. The start peak is kept apart."""
        base = self.engine.ensure(self, kv_share)
        self.start_peak_mib = max(self.start_peak_mib, self.engine.peak_mib())
        return base

    def _note_memory(self) -> bool:
        peak = self.engine.peak_mib()
        self.peak_seen_mib = max(self.peak_seen_mib, peak)
        ok = peak <= self.engine.ceiling_mib()
        if not ok:
            self.ceiling_breaches += 1
        return ok

    # -- capacity readings ------------------------------------------------------------------------
    def run(
        self,
        seed: str,
        rps: float,
        gates,
        budget_gib: float = FULL_BUDGET_GIB,
        window_s: float = READING_WINDOW_S,
        drain_s: float = DRAIN_S,
        live: bool = False,
        ctl: bool = False,
        speedup: float = 1.0,
    ) -> tuple[list[RequestLog], RunGates]:
        """One open-loop run at ``rps``: the real counterpart of ``loadgen.run_once``. With ``speedup`` the
        P-mem traffic is the paired schedule (reading rule 2.0) played that many times faster."""
        base = self._ready(budget_gib / FULL_BUDGET_GIB)
        if ctl:
            logs = self._open_loop(base, pctl_schedule(seed, rps, window_s), gates, window_s, drain_s)
        elif live:
            firsts, live_map = plive_schedule(seed, rps, window_s)
            logs = asyncio.run(self._live(base, firsts, live_map, gates, window_s, drain_s))
        else:
            schedule = (
                paired_schedule(seed, rps, window_s, speedup)
                if speedup != 1.0
                else pmem_schedule(seed, rps, window_s)
            )
            logs = self._open_loop(base, schedule, gates, window_s, drain_s)
        ceiling_ok = self._note_memory()
        bursts = () if (ctl or live) else tuple(b * window_s for b in BURST_STARTS)
        return logs, per_run_gates(logs, gates, ceiling_ok=ceiling_ok, bursts=bursts, window_s=window_s)

    def _open_loop(self, base: str, schedule, gates, window_s: float, drain_s: float) -> list[RequestLog]:
        reqs = build_requests(self.prompts, schedule)

        async def go() -> list[RequestLog]:
            async with httpx.AsyncClient(timeout=httpx.Timeout(None), limits=_limits()) as client:
                loop = asyncio.get_running_loop()
                t0 = loop.time() + 2.0
                hard_end = t0 + window_s + drain_s
                done = await asyncio.gather(
                    *[_send(client, base, self.served_model, r, gates, t0, hard_end) for r in reqs]
                )
            return [lg for lg, _ in done]

        return asyncio.run(go())

    async def _live(
        self, base: str, firsts, live_map, gates, window_s: float, drain_s: float
    ) -> list[RequestLog]:
        """P-live: each next turn is sent only after the previous answer plus think time. If an answer times out
        or errors, the conversation's remaining turns are logged as offered and unqualified."""
        logs: list[RequestLog] = []
        async with httpx.AsyncClient(timeout=httpx.Timeout(None), limits=_limits()) as client:
            loop = asyncio.get_running_loop()
            t0 = loop.time() + 2.0
            hard_end = t0 + window_s + drain_s

            async def conversation(at: float, first: Item, conv: str) -> None:
                turns, thinks = live_map.get(conv, ((), ()))
                msgs: list[dict] = []
                prior_tok = 0
                when = at
                for k, item in enumerate([first, *turns]):
                    room = MAX_MODEL_LEN - item.output_tokens - 64
                    budget = max(256, min(item.prompt_tokens, room - prior_tok))
                    while msgs and prior_tok + budget > room:
                        msgs = msgs[2:]
                        prior_tok = sum(self.prompts.ntok(m["content"]) + TEMPLATE_OVERHEAD for m in msgs)
                    user = self.prompts.user(item, budget)
                    req = _Req(
                        when,
                        item,
                        conv,
                        [*msgs, {"role": "user", "content": user}],
                        prior_tok + self.prompts.ntok(user) + TEMPLATE_OVERHEAD,
                    )
                    log, out = await _send(client, base, self.served_model, req, gates, t0, hard_end)
                    logs.append(log)
                    if log.status not in ("qualified", "unqualified"):
                        for rest in [first, *turns][k + 1 :]:
                            logs.append(
                                RequestLog(
                                    f"{conv}:{rest.item_id}",
                                    conv,
                                    rest.group,
                                    rest.band,
                                    when,
                                    "unqualified",
                                    None,
                                    None,
                                    None,
                                    False,
                                    0,
                                    0,
                                )
                            )
                        return
                    msgs = [*req.messages, {"role": "assistant", "content": out}]
                    prior_tok = req.prompt_tokens + log.output_tokens
                    think = thinks[k] if k < len(thinks) else 0.0
                    when = (loop.time() - t0) + think
                    if when > window_s:
                        return

            await asyncio.gather(*[conversation(at, it, conv) for at, it, conv, _ in firsts])
        return logs

    # -- quality questions --------------------------------------------------------------------------
    def outcomes(
        self, items, on_progress: Callable | None = None, step: str = "questions"
    ) -> tuple[int, ...]:
        """Right (1) or wrong (0) per question, answered at full budget with bounded concurrency."""
        from .progress import send as report

        base = self._ready(1.0)
        reqs = []
        for i, it in enumerate(items):
            budget = min(it.prompt_tokens, MAX_MODEL_LEN - it.output_tokens - 64)
            user = self.prompts.user(it, budget)
            reqs.append(
                _Req(
                    0.0,
                    it,
                    f"q{i}",
                    [{"role": "user", "content": user}],
                    self.prompts.ntok(user) + TEMPLATE_OVERHEAD,
                )
            )
        results: list[int] = [0] * len(reqs)
        done = [0]
        lock = threading.Lock()

        async def go() -> None:
            sem = asyncio.Semaphore(self.concurrency)
            async with httpx.AsyncClient(timeout=httpx.Timeout(None), limits=_limits()) as client:
                loop = asyncio.get_running_loop()
                t0 = loop.time()

                async def one(i: int, r: _Req) -> None:
                    async with sem:
                        log, _ = await _send(
                            client,
                            base,
                            self.served_model,
                            r,
                            _Loose,
                            t0,
                            t0 + 10**6,
                            sched_offset=loop.time() - t0,
                        )
                        results[i] = int(log.correct)
                        with lock:
                            done[0] += 1
                            if on_progress and (done[0] % 100 == 0 or done[0] == len(reqs)):
                                report(on_progress, step, done=done[0], total=len(reqs))

                await asyncio.gather(*[one(i, r) for i, r in enumerate(reqs)])

        asyncio.run(go())
        self._note_memory()
        return tuple(results)
