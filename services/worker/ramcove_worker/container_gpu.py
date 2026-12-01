"""``ContainerGpuProvider``: real-GPU evaluation with container isolation (interim).

Each stack runs in its own engine container on the worker's GPU; the measuring code (``realengine``) runs on the
host, outside it. A candidate's patch is applied to the engine's Python package inside a disposable container
with no network, and the result is committed as that candidate's image.

Engine containers are hardened: an internal Docker network with no route out, a read-only root filesystem with
in-memory scratch space for the home directory and /tmp (the engine compiles and loads kernels there), every Linux capability dropped, no privilege escalation, and memory, CPU and
process limits. The model is mounted read-only. Containers are destroyed when the stack changes.

**This is weaker than the profile's boundary** (a hardware VM with whole-GPU passthrough, a verified read-only
host image and a GPU reset between jobs). A GPU-driver or container-runtime escape would reach the worker host.
The provider therefore reports ``isolation: container (interim)`` in its readiness, and it is meant for a
worker that holds nothing beyond its own signing key.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess  # noqa: S404 - fixed argument lists only, no shell
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from ramcove_evaluator.realengine import EngineStartFailed, RealStack
from ramcove_protocol.canonical import sha256_hex
from ramcove_protocol.preflight import normalize_patch

from .isolation import IsolationUnavailable, Readiness, read_patch_from_artifact

NETWORK = "ramcove-eval"
SITE_PACKAGES = "/usr/local/lib/python3.12/dist-packages"
START_TIMEOUT_S = 900.0
START_ATTEMPTS = 2
BUILDER = "b2"  # bump when the candidate build changes, so stale candidate images are rebuilt
LOG_DIR = Path(os.environ.get("RAMCOVE_ENGINE_LOG_DIR", "/var/log/ramcove-engine"))
_KV_TOKENS = re.compile(r"GPU KV cache size: ([\d,]+) tokens")
_KV_GIB = re.compile(r"Available KV cache memory: ([\d.]+) GiB")


def _docker(*args: str, input_text: str | None = None, timeout: float = 600) -> subprocess.CompletedProcess:
    cmd = ["docker", *args]  # the Docker CLI from the worker host's PATH
    return subprocess.run(  # noqa: S603, S607
        cmd, input=input_text, capture_output=True, text=True, timeout=timeout, check=False
    )


def engine_flags(args: dict[str, Any]) -> list[str]:
    """The profile's engine arguments as command-line flags (booleans become bare flags)."""
    out: list[str] = []
    for k, v in args.items():
        if v is True:
            out.append(f"--{k}")
        elif v is False or v is None:
            continue
        else:
            out += [f"--{k}", str(v)]
    return out


def hardened_run_args(name: str, image: str, model_dir: str, gpu: str) -> list[str]:
    """``docker run`` options for an engine container (see the module docstring)."""
    return [
        "run", "-d", "--name", name,
        "--gpus", f"device={gpu}",
        "--network", NETWORK,
        "--read-only",
        # scratch space only: the engine compiles kernels at start (Triton, FlashInfer, TensorRT-LLM) and loads
        # them from its home and /tmp, so these two are writable and executable; the root stays read-only
        "--tmpfs", "/tmp:rw,exec,size=16g",  # noqa: S108 - a tmpfs inside the container, not a host path
        "--tmpfs", "/root:rw,exec,size=24g",
        "--shm-size", "16g",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "8192", "--memory", "64g", "--memory-swap", "64g", "--cpus", "16",
        "-v", f"{model_dir}:/model:ro",
        "--label", "ramcove=engine",
        image,
    ]  # fmt: skip


class GpuSampler(threading.Thread):
    """Host-side peak GPU memory, sampled once a second with nvidia-smi."""

    def __init__(self, gpu: str) -> None:
        super().__init__(daemon=True)
        self.gpu, self.peak, self.total = gpu, 0, 0
        self._lock = threading.Lock()

    def run(self) -> None:
        exe = shutil.which("nvidia-smi") or "nvidia-smi"
        while True:
            out = subprocess.run(  # noqa: S603
                [exe, "-i", self.gpu, "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10, check=False,
            ).stdout.strip()  # fmt: skip
            try:
                used, total = (int(x) for x in out.split(",")[:2])
            except ValueError:
                used = total = 0
            if total:
                with self._lock:
                    self.peak, self.total = max(self.peak, used), total
            time.sleep(1.0)

    def take_peak(self) -> int:
        with self._lock:
            p, self.peak = self.peak, 0
        return p


class ContainerEngine:
    """One engine on the GPU at a time (``realengine.EngineControl``)."""

    def __init__(self, base_image: str, model_dir: str, served_model: str, engine_args: dict[str, Any],
                 gpu: str = "0", margin_mib: int = 1536) -> None:  # fmt: skip
        self.base_image, self.model_dir, self.served_model = base_image, model_dir, served_model
        self.engine_args, self.gpu, self.margin_mib = engine_args, gpu, margin_mib
        self.current: tuple[str, float] | None = None
        self.url: str | None = None
        self.full_kv_bytes: dict[str, int] = {}
        self.sampler = GpuSampler(gpu)  # started with the first engine, not at construction

    # -- EngineControl ----------------------------------------------------------------------------
    def ensure(self, stack: RealStack, kv_share: float) -> str:
        if not self.sampler.is_alive():
            self.sampler.start()
        image = stack.image or self.base_image
        key = (image, round(kv_share, 4))
        if self.current == key and self.url and self._healthy(self.url):
            return self.url
        self.stop()
        args = dict(self.engine_args)
        if kv_share < 0.9999:
            full = self.full_kv_bytes.get(image)
            if not full:  # learn the full budget first: its cache memory is what the share applies to
                self.ensure(stack, 1.0)
                self.stop()
                full = self.full_kv_bytes[image]
            args.pop("gpu-memory-utilization", None)
            args["kv-cache-memory-bytes"] = int(full * kv_share)
        url, name, text = self._start_with_retry(image, args)
        if kv_share >= 0.9999:
            m = _KV_TOKENS.search(text)
            stack.kv_tokens = int(m.group(1).replace(",", "")) if m else stack.kv_tokens
            g = _KV_GIB.search(text)
            if g:
                self.full_kv_bytes[image] = int(float(g.group(1)) * 2**30)
        self.current, self.url, self._name = key, url, name
        return url

    def _start_with_retry(self, image: str, args: dict[str, Any]) -> tuple[str, str, str]:
        """Start an engine; one retry, because a start can fail for reasons that are not the stack's own (GPU
        memory not yet released by the previous engine). The second failure is reported."""
        last: EngineStartFailed | None = None
        for attempt in range(START_ATTEMPTS):
            self._wait_gpu_free()
            try:
                return self._start_once(image, args)
            except EngineStartFailed as e:
                last = e
                time.sleep(10 * (attempt + 1))
        assert last is not None
        raise last

    def _wait_gpu_free(self, limit_mib: int = 2048, timeout_s: float = 120) -> None:
        """The previous engine's memory must be back before the next measures free memory at start."""
        exe = shutil.which("nvidia-smi") or "nvidia-smi"
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            out = subprocess.run(  # noqa: S603
                [exe, "-i", self.gpu, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10, check=False,
            ).stdout.strip()  # fmt: skip
            if out.isdigit() and int(out) <= limit_mib:
                return
            time.sleep(3)

    def _start_once(self, image: str, args: dict[str, Any]) -> tuple[str, str, str]:
        name = f"ramcove-engine-{int(time.time() * 1000)}"
        cmd = [*hardened_run_args(name, image, self.model_dir, self.gpu), "--model", "/model",
               "--served-model-name", self.served_model,
               "--host", "0.0.0.0",  # noqa: S104 - inside the container, on the internal network only
               "--port", "8000", *engine_flags(args)]  # fmt: skip
        r = _docker(*cmd)
        if r.returncode != 0:
            raise EngineStartFailed(r.stderr.strip()[-400:])
        fmt = f'{{{{(index .NetworkSettings.Networks "{NETWORK}").IPAddress}}}}'
        url = ""
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if not url:  # the address can appear a moment after the container starts
                ip = _docker("inspect", "-f", fmt, name).stdout.strip()
                url = f"http://{ip}:8000" if ip else ""
            if url and self._healthy(url):
                logs = _docker("logs", name)
                return url, name, logs.stdout + logs.stderr
            if _docker("inspect", "-f", "{{.State.Running}}", name).stdout.strip() != "true":
                raise EngineStartFailed(f"engine exited during start: {self._keep_log(name)}")
            time.sleep(5)
        raise EngineStartFailed(f"engine not healthy within {int(START_TIMEOUT_S)} s: {self._keep_log(name)}")

    def _keep_log(self, name: str) -> str:
        """Save a failed engine's whole log on the worker, remove the container, return the log's tail."""
        logs = _docker("logs", name)
        text = logs.stdout + logs.stderr
        _docker("rm", "-f", name)
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            (LOG_DIR / f"{name}.log").write_text(text)
        except OSError:
            pass
        return text[-1500:]

    def peak_mib(self) -> int:
        return self.sampler.take_peak()

    def ceiling_mib(self) -> int:
        total = self.sampler.total or 81559
        return total - self.margin_mib

    # -- housekeeping -----------------------------------------------------------------------------
    @staticmethod
    def _healthy(url: str) -> bool:
        try:
            return httpx.get(f"{url}/health", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False

    def stop(self) -> None:
        ids = _docker("ps", "-aq", "--filter", "label=ramcove=engine").stdout.split()
        if ids:
            _docker("rm", "-f", *ids)
        self.current = self.url = None


def gpu_matches(smi: str, spec: dict[str, Any]) -> bool:
    """The GPU must be exactly the profile's: the same model name and device memory as nvidia-smi reports them.
    Capacity is measured per GPU model, so a different H100 variant (SXM, PCIe, NVL) is a different profile."""
    if not smi or not spec.get("name") or not spec.get("memory_mib"):
        return False
    name, _, memory = smi.partition(",")
    return name.strip() == spec["name"] and memory.strip() == f"{spec['memory_mib']} MiB"


class ContainerGpuProvider:
    name = "container-gpu"

    def __init__(self, base_image: str, model_dir: str, engine_args_file: str, gpu: str = "0") -> None:
        self.base_image, self.model_dir, self.gpu = base_image, model_dir, gpu
        self.engine_args_file = engine_args_file
        cfg = json.loads(Path(engine_args_file).read_text()) if Path(engine_args_file).exists() else {}
        self.served_model = (cfg.get("model") or {}).get("repo", "model").split("/")[-1].lower()
        self.engine_args = cfg.get("args", {})
        # the profile's GPU, pinned with the engine arguments (the profile records this file's hash)
        self.gpu_spec: dict[str, Any] = cfg.get("gpu") or {}
        self._engine: ContainerEngine | None = None

    @property
    def engine(self) -> ContainerEngine:
        if self._engine is None:
            if _docker("network", "inspect", NETWORK).returncode != 0:
                _docker("network", "create", "--internal", NETWORK)
            self._engine = ContainerEngine(
                self.base_image, self.model_dir, self.served_model, self.engine_args, self.gpu
            )
        return self._engine

    def _check(self, cid: str, ok: bool, detail: str) -> dict[str, Any]:
        return {"id": cid, "ok": ok, "detail": detail}

    def readiness(self) -> Readiness:
        checks = []
        docker_ok = shutil.which("docker") is not None and _docker("info", timeout=30).returncode == 0
        checks.append(
            self._check("docker", docker_ok, "Docker daemon reachable" if docker_ok else "Docker unavailable")
        )
        runtimes = _docker("info", "--format", "{{json .Runtimes}}", timeout=30).stdout if docker_ok else ""
        nv = "nvidia" in runtimes
        checks.append(
            self._check("nvidia_runtime", nv, "NVIDIA container runtime" if nv else "no NVIDIA runtime")
        )
        smi = subprocess.run(  # noqa: S603
            [shutil.which("nvidia-smi") or "nvidia-smi", "-i", self.gpu, "--query-gpu=name,memory.total",
             "--format=csv,noheader"], capture_output=True, text=True, timeout=20, check=False,
        ).stdout.strip() if shutil.which("nvidia-smi") else ""  # fmt: skip
        gpu_ok = gpu_matches(smi, self.gpu_spec)
        want = (
            f"{self.gpu_spec.get('name')}, {self.gpu_spec.get('memory_mib')} MiB"
            if self.gpu_spec
            else "no GPU named"
        )
        checks.append(
            self._check(
                "gpu", gpu_ok, smi if gpu_ok else f"{smi or 'no GPU visible'}; the profile needs {want}"
            )
        )
        model_ok = (Path(self.model_dir) / "config.json").exists()
        checks.append(self._check("model", model_ok, self.model_dir if model_ok else "model weights missing"))
        img_ok = docker_ok and _docker("image", "inspect", self.base_image, timeout=30).returncode == 0
        checks.append(
            self._check("engine_image", img_ok, self.base_image if img_ok else "engine image missing")
        )
        args_ok = bool(self.engine_args)
        checks.append(self._check("engine_args", args_ok, self.engine_args_file))
        checks.append(
            self._check("isolation", True, "container (interim): weaker than the profile's VM boundary")
        )
        ready = all(c["ok"] for c in checks)
        return Readiness(self.name, True, ready, ready, False, checks)

    def _candidate_image(self, artifact: bytes) -> str:
        raw = read_patch_from_artifact(artifact)  # applied as submitted; the normalized text only names it
        # the builder version is in the tag, so an image saved by an older builder is never reused
        tag = f"ramcove-cand:{BUILDER}-{sha256_hex(normalize_patch(raw).encode())[:16]}"
        if _docker("image", "inspect", tag, timeout=30).returncode == 0:
            return tag
        name = f"ramcove-build-{int(time.time())}"
        r = _docker("run", "-i", "--name", name, "--network", "none", "--cap-drop", "ALL", "--entrypoint", "patch",
                    "-w", SITE_PACKAGES, self.base_image, "-p1", "--forward", "--batch", input_text=raw, timeout=300)  # fmt: skip
        try:
            if r.returncode != 0:
                raise EngineStartFailed(f"patch did not apply: {(r.stdout + r.stderr)[-400:]}")
            c = _docker("commit", *self._restore_config(), name, tag, timeout=300)
            if c.returncode != 0:
                raise IsolationUnavailable(f"could not save the candidate image: {c.stderr[-300:]}")
        finally:
            _docker("rm", "-f", name)
        return tag

    def _restore_config(self) -> list[str]:
        """``docker commit`` keeps the build container's own entry point (``patch``) and working directory; the
        candidate's image must start exactly like the engine image it was built from."""
        fmt = "{{json .Config.Entrypoint}}\t{{json .Config.Cmd}}\t{{.Config.WorkingDir}}"
        out = _docker("image", "inspect", "-f", fmt, self.base_image, timeout=30).stdout.strip().split("\t")
        entry, cmd, workdir = (out + ["null", "null", ""])[:3]
        return [
            "--change",
            f"ENTRYPOINT {entry if entry != 'null' else '[]'}",
            "--change",
            f"CMD {cmd if cmd != 'null' else '[]'}",
            "--change",
            f"WORKDIR {workdir or '/'}",
        ]

    def resolve_stack(self, artifact: bytes | None) -> RealStack:
        ready = self.readiness()
        if not ready.safe_and_ready:
            failed = [c["id"] for c in ready.checks if not c["ok"]]
            raise IsolationUnavailable(f"container GPU worker not ready: {', '.join(failed)}")
        if artifact is None:
            return RealStack("champion-v0-tuned", self.engine, self.model_dir, self.served_model)
        sha = sha256_hex(artifact)
        stack = RealStack(
            f"candidate-{sha[:12]}", self.engine, self.model_dir, self.served_model, artifact_sha256=sha
        )
        try:
            stack.image = self._candidate_image(artifact)
        except EngineStartFailed:
            stack.screen_failure = "build_failure"
        return stack

    def after_job(self) -> None:
        """No engine outlives its job: the next job starts from a fresh container."""
        if self._engine is not None:
            self._engine.stop()


def from_env() -> ContainerGpuProvider:
    root = Path(__file__).resolve().parents[3]
    default_args = root / "config/engine_args/ramcove-p1-h100pcie-qwen38-27b-fp8@1.1.0.json"
    return ContainerGpuProvider(
        os.environ.get("RAMCOVE_ENGINE_IMAGE", "vllm/vllm-openai:v0.34.0"),
        os.environ.get("RAMCOVE_MODEL_DIR", "/opt/ramcove/models/Qwen3.8-27B-FP8"),
        os.environ.get("RAMCOVE_ENGINE_ARGS_FILE", str(default_args)),
        os.environ.get("RAMCOVE_GPU_INDEX", "0"),
    )
