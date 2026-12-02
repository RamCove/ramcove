"""Evaluation worker: heartbeat, lease, execute in an isolation provider, report.

The worker talks to the API over HTTP with its own signing key. It never holds database credentials,
chain keys or GitHub tokens, and it never executes candidate code outside the provider.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import threading
import time
from typing import Any

import httpx
from ramcove_protocol.canonical import signing_payload
from ramcove_protocol.rules import ProfileVersion
from substrateinterface import Keypair

from .isolation import IsolationProvider, SimulatedTrustedProvider, VfioVmProvider
from .runner import execute

log = logging.getLogger("ramcove.worker")
_stop = False


def _handle(signum, _frame):  # noqa: ANN001
    global _stop
    _stop = True


class JobCancelled(Exception):
    """The API cancelled the job this worker is running (a calibration of a champion that was rolled back): the
    job stops at its next progress report and its result is not delivered."""


class WorkerClient:
    def __init__(self, base_url: str, worker_id: str, keypair: Keypair, network: str) -> None:
        self.base, self.id, self.kp, self.network = base_url.rstrip("/"), worker_id, keypair, network
        self.http = httpx.Client(timeout=120.0)

    def _headers(self, method: str, path: str, body: bytes) -> dict[str, str]:
        ts = int(time.time())
        payload = signing_payload(
            "worker_request",
            self.network,
            {
                "worker": self.id,
                "method": method,
                "path": path,
                "timestamp": ts,
                "body_sha256": hashlib.sha256(body).hexdigest(),
            },
        )
        return {
            "x-ramcove-worker": self.id,
            "x-ramcove-timestamp": str(ts),
            "x-ramcove-signature": "0x" + self.kp.sign(payload).hex(),
            "content-type": "application/json",
        }

    def post(self, path: str, body: dict[str, Any]) -> dict:
        raw = json.dumps(body, default=list).encode()
        r = self.http.post(self.base + path, content=raw, headers=self._headers("POST", path, raw))
        r.raise_for_status()
        return r.json()

    def get_bytes(self, path: str) -> bytes:
        r = self.http.get(self.base + path, headers=self._headers("GET", path, b""))
        r.raise_for_status()
        return r.content

    def get_json(self, path: str) -> dict:
        r = self.http.get(self.base + path)
        r.raise_for_status()
        return r.json()


def progress_reporter(client: WorkerClient, job_id: str, pace_s: float):
    """Tell the API where the stage is, at most once a second. Progress is display only, so a failed post is
    logged and forgotten rather than retried: the next event replaces it.

    ``pace_s`` is for the public demonstration only. A simulated evaluation finishes in seconds, which would
    leave the dashboard with nothing to show, so the demonstration slows each step to about real time.
    """
    last: dict[str, Any] = {"at": 0.0, "key": None}

    def report(event: dict) -> None:
        if pace_s:
            time.sleep(pace_s)
        now_s = time.monotonic()
        # only a repeat of the same counter is thinned out; a new run, reading or confirmation always goes
        # through, or a step's start would hide its first run until the next one began
        key = tuple(event.get(k) for k in ("step", "run", "reading", "confirm_index"))
        if key == last["key"] and now_s - last["at"] < 1.0:
            return
        last["at"], last["key"] = now_s, key
        try:
            client.post(f"/v1/worker/jobs/{job_id}/progress", {"event": event})
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 410:
                raise JobCancelled(job_id) from e
            log.debug("progress not delivered", exc_info=True)
        except httpx.HTTPError:
            log.debug("progress not delivered", exc_info=True)

    return report


class Heartbeat(threading.Thread):
    """Keeps the worker's heartbeat fresh while a job runs. A calibration or an evaluation takes hours, and a
    worker silent for that long reads as offline and not ready, although it is busy measuring. It repeats the
    readiness the worker reported before it took the job; it never probes the GPU in the middle of a run."""

    def __init__(self, client: WorkerClient, readiness: dict[str, Any], every_s: float = 30.0) -> None:
        super().__init__(daemon=True, name="heartbeat")
        self.client, self.readiness, self.every_s = client, readiness, every_s
        self._done = threading.Event()

    def run(self) -> None:
        while not self._done.wait(self.every_s):
            try:
                self.client.post("/v1/worker/heartbeat", {"readiness": self.readiness})
            except httpx.HTTPError:
                log.debug("heartbeat not delivered", exc_info=True)

    def stop(self) -> None:
        self._done.set()


def deliver(client: WorkerClient, path: str, body: dict[str, Any], attempts: int = 20, wait_s: float = 15.0):
    """Post a job's result, retrying while the API cannot be reached or answers with a server error (it may
    be restarting): the result can be hours of GPU work. A refusal (4xx) is final and is raised at once."""
    for attempt in range(1, attempts + 1):
        try:
            return client.post(path, body)
        except httpx.HTTPStatusError as e:
            if e.response.status_code < 500 or attempt == attempts:
                raise
        except httpx.TransportError:
            if attempt == attempts:
                raise
        log.warning("result not delivered (attempt %d of %d); retrying in %.0fs", attempt, attempts, wait_s)
        time.sleep(wait_s)
    return None


def build_provider() -> IsolationProvider:
    kind = os.environ.get("RAMCOVE_WORKER_PROVIDER", "simulated")
    if kind == "vfio-vm":
        return VfioVmProvider(
            os.environ.get("RAMCOVE_GPU_BDF"),
            os.environ.get("RAMCOVE_VM_IMAGE_SHA256"),
            os.environ.get("RAMCOVE_MEASUREMENT_AGENT_SOCKET"),
        )
    if kind == "container-gpu":
        from .container_gpu import from_env

        return from_env()
    if kind != "simulated":
        raise SystemExit(f"unknown provider {kind!r}")
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    data = json.loads((root / "fixtures/trusted_fixtures.json").read_text())
    registry = {k: v for k, v in data.items() if not k.startswith("_")}
    return SimulatedTrustedProvider(registry, data["_baseline"])


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)
    worker_id = os.environ.get("RAMCOVE_WORKER_ID", "w-op-1")
    base = os.environ.get("RAMCOVE_API_ORIGIN", "http://127.0.0.1:8787")
    network = os.environ.get("RAMCOVE_WORKER_NETWORK", "ramcove-devchain")
    uri = os.environ.get("RAMCOVE_WORKER_KEY_URI")
    if not uri:
        raise SystemExit(
            "RAMCOVE_WORKER_KEY_URI is required (a development URI in demo mode; a real signer otherwise)"
        )
    keypair = Keypair.create_from_uri(uri)
    client = WorkerClient(base, worker_id, keypair, network)
    provider = build_provider()
    log.info("worker %s starting with provider %s", worker_id, provider.name)
    idle = float(os.environ.get("RAMCOVE_WORKER_IDLE_S", "3"))
    # demonstration only: 0 runs the simulation at full speed
    pace_s = float(os.environ.get("RAMCOVE_WORKER_DEMO_PACE_S", "0"))
    while not _stop:
        try:
            readiness = provider.readiness().as_dict()
            client.post("/v1/worker/heartbeat", {"readiness": readiness})
            if not readiness["safe_and_ready"]:
                log.warning(
                    "worker is not safe and ready: %s", [c for c in readiness["checks"] if not c["ok"]]
                )
                time.sleep(idle * 3)
                continue
            job = client.post("/v1/worker/lease", {}).get("job")
            if not job:
                time.sleep(idle)
                continue
            profile = ProfileVersion.model_validate(client.get_json("/v1/profile")["profile"])
            log.info(
                "leased %s stage=%s submission=%s", job["job_id"], job["stage"], job.get("submission_id")
            )
            # its own HTTP connection, so the heartbeat never waits behind the job's requests
            beat = Heartbeat(WorkerClient(base, worker_id, keypair, network), readiness)
            beat.start()
            try:
                result = execute(
                    job,
                    provider,
                    profile,
                    lambda sha: client.get_bytes(f"/v1/worker/artifacts/{sha}"),
                    progress_reporter(client, job["job_id"], pace_s),
                )
            except JobCancelled:
                log.warning("job %s was cancelled by the API; stopped without a result", job["job_id"])
                continue
            finally:
                beat.stop()
                # no engine outlives its job, a stopped one included
                if hasattr(provider, "after_job"):
                    provider.after_job()
            deliver(
                client,
                f"/v1/worker/jobs/{job['job_id']}/complete",
                {"result": json.loads(json.dumps(result, default=list))},
            )
            log.info("completed %s", job["job_id"])
        except httpx.HTTPError:
            log.exception("API call failed; retrying")
            time.sleep(idle * 2)
        except Exception:  # noqa: BLE001
            log.exception("worker loop error")
            time.sleep(idle * 2)
    log.info("worker stopped")


if __name__ == "__main__":
    run()
