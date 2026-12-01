"""The container GPU provider: hardening flags, engine flags, build failures and fail-closed readiness.

Docker is faked; these tests never start a container.
"""

from __future__ import annotations

import gzip
import io
import json
import subprocess
import tarfile

import pytest
from ramcove_evaluator.realengine import RealStack, answer_line
from ramcove_worker import container_gpu as cg
from ramcove_worker.isolation import IsolationUnavailable


def _artifact(patch: str) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        data = patch.encode()
        info = tarfile.TarInfo("patch.diff")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue())


PCIE = {"name": "NVIDIA H100 PCIe", "memory_mib": 81559}


def _done(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, out, err)


def test_docker_helper_captures_output_and_passes_input(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return _done(0, "out")

    monkeypatch.setattr(cg.subprocess, "run", fake_run)
    r = cg._docker("info", input_text="patch", timeout=7)
    assert r.stdout == "out" and seen["cmd"] == ["docker", "info"]
    assert seen["capture_output"] is True and seen["text"] is True and seen["input"] == "patch"
    assert seen["timeout"] == 7 and seen["check"] is False


def test_engine_flags_turn_booleans_into_bare_flags():
    flags = cg.engine_flags(
        {"max-model-len": 32768, "enable-prefix-caching": True, "off": False, "none": None}
    )
    assert flags == ["--max-model-len", "32768", "--enable-prefix-caching"]


def test_engine_container_is_hardened():
    args = cg.hardened_run_args("e1", "img", "/models/m", "0")
    joined = " ".join(args)
    for flag in (
        "--read-only",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        f"--network {cg.NETWORK}",
        "--pids-limit",
        "--memory 64g",
        "--cpus 16",
        "/models/m:/model:ro",
        "--gpus device=0",
    ):
        assert flag in joined, flag
    for scratch in ("/tmp:", "/root:"):
        assert args[args.index(next(a for a in args if a.startswith(scratch))) - 1] == "--tmpfs", scratch
    assert "--privileged" not in args and "host" not in args


def test_readiness_fails_closed_without_docker(monkeypatch, tmp_path):
    monkeypatch.setattr(cg.shutil, "which", lambda _: None)
    monkeypatch.setattr(cg, "_docker", lambda *a, **k: _done(1))
    args = tmp_path / "args.json"
    args.write_text(json.dumps({"model": {"repo": "Qwen/Qwen3.8-27B-FP8"}, "args": {"seed": 0}}))
    p = cg.ContainerGpuProvider("img", str(tmp_path), str(args))
    r = p.readiness()
    assert not r.safe_and_ready and not r.untrusted_code_isolation and not r.simulated
    with pytest.raises(IsolationUnavailable):
        p.resolve_stack(None)


def _ready_provider(monkeypatch, tmp_path, docker, smi="NVIDIA H100 PCIe, 81559 MiB"):
    (tmp_path / "config.json").write_text("{}")
    args = tmp_path / "args.json"
    args.write_text(json.dumps({"model": {"repo": "Qwen/Qwen3.8-27B-FP8"}, "args": {"seed": 0}, "gpu": PCIE}))
    monkeypatch.setattr(cg.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cg.subprocess, "run", lambda *a, **k: _done(0, smi))
    monkeypatch.setattr(cg, "_docker", docker)
    return cg.ContainerGpuProvider("img", str(tmp_path), str(args))


def test_ready_provider_reports_interim_container_isolation(monkeypatch, tmp_path):
    p = _ready_provider(monkeypatch, tmp_path, lambda *a, **k: _done(0, '{"nvidia":{}}'))
    r = p.readiness()
    assert r.safe_and_ready and r.untrusted_code_isolation and not r.simulated
    iso = next(c for c in r.checks if c["id"] == "isolation")
    assert "interim" in iso["detail"]
    champ = p.resolve_stack(None)
    assert isinstance(champ, RealStack) and champ.image is None and champ.served_model == "qwen3.8-27b-fp8"


@pytest.mark.parametrize(
    ("smi", "spec", "ok"),
    [
        ("NVIDIA H100 PCIe, 81559 MiB", PCIE, True),
        ("NVIDIA H100 80GB HBM3, 81559 MiB", PCIE, False),  # an SXM is a different profile
        ("NVIDIA H100 NVL, 95830 MiB", PCIE, False),
        ("NVIDIA H100 PCIe, 40000 MiB", PCIE, False),
        ("", PCIE, False),
        ("NVIDIA H100 PCIe, 81559 MiB", {}, False),  # engine arguments that name no GPU fail closed
    ],
)
def test_the_gpu_must_be_exactly_the_profiles(smi, spec, ok):
    assert cg.gpu_matches(smi, spec) is ok


def test_a_worker_on_another_gpu_model_is_not_ready(monkeypatch, tmp_path):
    p = _ready_provider(
        monkeypatch,
        tmp_path,
        lambda *a, **k: _done(0, '{"nvidia":{}}'),
        smi="NVIDIA H100 80GB HBM3, 81559 MiB",
    )
    r = p.readiness()
    gpu = next(c for c in r.checks if c["id"] == "gpu")
    assert not r.safe_and_ready and not gpu["ok"] and "NVIDIA H100 PCIe" in gpu["detail"]
    with pytest.raises(IsolationUnavailable, match="gpu"):
        p.resolve_stack(None)


def test_patch_that_does_not_apply_is_a_build_failure(monkeypatch, tmp_path):
    calls = []

    def docker(*a, **k):
        calls.append(a)
        if a[:2] == ("image", "inspect") and a[2].startswith("ramcove-cand"):
            return _done(1)  # no cached candidate image
        if a and a[0] == "run":
            assert "--network" in a and a[a.index("--network") + 1] == "none"
            return _done(1, "", "Hunk #1 FAILED")
        return _done(0, '{"nvidia":{}}')

    p = _ready_provider(monkeypatch, tmp_path, docker)
    stack = p.resolve_stack(
        _artifact("--- a/vllm/v1/core/x.py\n+++ b/vllm/v1/core/x.py\n@@ -1 +1 @@\n-a\n+b\n")
    )
    assert stack.screen_failure == "build_failure" and stack.image is None
    assert any(c[:2] == ("rm", "-f") for c in calls)  # the build container never outlives the build


def test_answer_line_takes_the_first_line_only():
    assert answer_line("code-12345\n\nI found it in the register.") == "code-12345"
    assert answer_line("**3, 9**\nbecause") == "3,9"
    assert answer_line("Answer: 512.") == "512"


def _engine(monkeypatch):
    eng = cg.ContainerEngine("img", "/models/m", "served", {"seed": 0})
    monkeypatch.setattr(eng, "_wait_gpu_free", lambda *a, **k: None)
    monkeypatch.setattr(cg.time, "sleep", lambda _s: None)
    return eng


def test_a_failed_start_is_retried_once(monkeypatch):
    eng = _engine(monkeypatch)
    calls = []

    def once(image, args):
        calls.append(image)
        if len(calls) == 1:
            raise cg.EngineStartFailed("GPU memory still held by the previous engine")
        return "http://10.0.0.2:8000", "e2", "GPU KV cache size: 1,000 tokens"

    monkeypatch.setattr(eng, "_start_once", once)
    assert eng._start_with_retry("img", {})[0] == "http://10.0.0.2:8000" and len(calls) == 2


def test_two_failed_starts_are_reported(monkeypatch):
    eng = _engine(monkeypatch)
    monkeypatch.setattr(
        eng, "_start_once", lambda *a: (_ for _ in ()).throw(cg.EngineStartFailed("broken patch"))
    )
    with pytest.raises(cg.EngineStartFailed, match="broken patch"):
        eng._start_with_retry("img", {})


def test_a_champion_that_cannot_start_is_an_infrastructure_failure():
    from ramcove_worker import runner

    class Provider:
        def resolve_stack(self, artifact):
            raise cg.EngineStartFailed("no GPU memory")

    out = runner.execute({"champion": {}, "stage": "calibration"}, Provider(), None, lambda sha: b"")
    assert "infra_failure" in out and "engine did not start" in out["infra_failure"]


def test_the_ceiling_judges_serving_not_the_engine_start():
    class Engine:
        def __init__(self):
            self.peaks = [81_200, 79_400]  # start-up fills the GPU while sizing the cache; serving does not

        def ensure(self, stack, kv_share):
            return "http://engine"

        def peak_mib(self):
            return self.peaks.pop(0)

        def ceiling_mib(self):
            return 80_023

    stack = RealStack("champion-v0-tuned", Engine(), "/models/m", "served")
    stack._ready(1.0)
    assert stack._note_memory() and not stack.exceeds_memory_ceiling
    assert stack.start_peak_mib == 81_200 and stack.peak_seen_mib == 79_400


def test_a_candidate_image_starts_like_the_engine_image(monkeypatch, tmp_path):
    calls = []

    def docker(*a, **k):
        calls.append(a)
        if a[:2] == ("image", "inspect") and "-f" in a:
            return _done(0, '["vllm","serve"]\tnull\t/vllm-workspace')
        if a[:2] == ("image", "inspect") and a[2].startswith("ramcove-cand"):
            return _done(1)
        return _done(0, '{"nvidia":{}}')

    p = _ready_provider(monkeypatch, tmp_path, docker)
    stack = p.resolve_stack(
        _artifact("--- a/vllm/v1/core/x.py\n+++ b/vllm/v1/core/x.py\n@@ -1 +1 @@\n-a\n+b\n")
    )
    assert stack.image and stack.image.startswith(f"ramcove-cand:{cg.BUILDER}-")
    commit = next(c for c in calls if c and c[0] == "commit")
    assert (
        'ENTRYPOINT ["vllm","serve"]' in commit and "CMD []" in commit and "WORKDIR /vllm-workspace" in commit
    )
