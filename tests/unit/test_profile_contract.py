"""The profile is the contract, and its hash is recorded with every quote and comparison (Appendix A).

Everything the paper says is pinned must be inside the hashed object, or it could change under a
submission without changing the rule hash that submission was admitted under.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from ramcove_api.config import ROOT
from ramcove_protocol.rules import ProfileVersion

PROFILE = ROOT / "config/profiles/ramcove-p1@1.2.0.json"
ENGINE_ARGS = ROOT / "config/engine_args/ramcove-p1-h100pcie-qwen38-27b-fp8@1.1.0.json"


@pytest.fixture(scope="module")
def raw() -> dict:
    return json.loads(PROFILE.read_text())


def test_the_engine_arguments_in_use_are_the_ones_the_profile_hashes(raw):
    assert raw["engine"]["args_sha256"] == hashlib.sha256(ENGINE_ARGS.read_bytes()).hexdigest()


def test_the_gpu_the_worker_requires_is_the_profiles_gpu(raw):
    gpu = json.loads(ENGINE_ARGS.read_text())["gpu"]
    assert raw["hardware"]["gpu"].startswith(gpu["name"] + " 80GB") and gpu["memory_mib"] == 81559
    assert raw["profile_id"] == "ramcove-p1-h100pcie-qwen38-27b-fp8"


def test_serving_mode_and_evaluator_are_pinned(raw):
    p = ProfileVersion.model_validate(raw)
    assert (p.model.mode, p.model.decoding, p.model.max_model_len) == ("non-thinking", "greedy", 32768)
    assert p.hardware.tight_ceiling_share_bp == 2500
    assert p.evaluator.weights_version_key > 0


@pytest.mark.parametrize(
    "path, value",
    [
        (("model", "max_model_len"), 16384),
        (("engine", "cuda"), "12.9"),
        (("engine", "args_sha256"), "0" * 64),
        (("hardware", "driver"), "580.0"),
        (("hardware", "tight_ceiling_share_bp"), 2000),
        (("evaluator", "version"), "9.9.9"),
        (("latency", "stability_floor_bp"), 4000),
        (("deadlines", "beacon_min_delay_s"), 60),
    ],
)
def test_changing_any_pinned_value_changes_the_rule_hash(raw, path, value):
    before = ProfileVersion.model_validate(raw).rule_hash()
    changed = json.loads(json.dumps(raw))
    changed.setdefault(path[0], {})[path[1]] = value
    assert ProfileVersion.model_validate(changed).rule_hash() != before


def test_version_1_2_0_changes_only_the_first_token_allowance(raw):
    """1.2.0 gives the first token 2 s + 0.1 s per 1,000 prompt tokens (1.1.0 gave 1 s): measured on the H100
    PCIe, a single request meets either, but two long prompts that overlap miss the 1 s allowance, which held
    the champion near 0.2 req/s; with 2 s it passed at 0.4 req/s and still failed at 0.5 (burst recovery)."""
    old = json.loads((ROOT / "config/profiles/ramcove-p1@1.1.0.json").read_text())
    assert raw["version"] == "1.2.0" and raw["latency"]["ttft_base_ms"] == 2000
    assert ProfileVersion.model_validate(old).latency.ttft_base_ms == 1000
    changed = {k for k in raw if raw[k] != old.get(k)}
    assert changed == {"version", "latency"}
    assert {k for k in raw["latency"] if raw["latency"][k] != old["latency"].get(k)} == {"ttft_base_ms"}
