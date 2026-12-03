"""Network mode of the validator: wallet hotkeys, the commit hash, and commit then reveal."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from ramcove_validator.core import PINNED_SIGNERS
from ramcove_validator.network import (
    NetworkError,
    NetworkSubmitter,
    _u16_vec,
    commit_hash,
    load_wallet_hotkey,
)
from scalecodec.base import RuntimeConfiguration
from scalecodec.type_registry import load_type_registry_preset
from substrateinterface import Keypair

NETUID = 65_000  # an example subnet number

SEED = "0x" + "11" * 32


def _wallet(tmp_path, **fields):
    d = tmp_path / "w" / "hotkeys"
    d.mkdir(parents=True)
    (d / "h").write_text(json.dumps(fields))
    return tmp_path


def test_testnet_signer_is_pinned():
    assert PINNED_SIGNERS["test"] == "5Da89oQJWVjmjo9kryjPKPtJssFcKHgXY2NNJtg4LjPDjyik"
    assert PINNED_SIGNERS["finney"] is None


def test_load_wallet_hotkey_from_seed(tmp_path):
    kp = Keypair.create_from_seed(SEED)
    root = _wallet(tmp_path, secretSeed=SEED, ss58Address=kp.ss58_address)
    assert load_wallet_hotkey("w", "h", root).ss58_address == kp.ss58_address


def test_load_wallet_hotkey_refuses_a_mismatched_or_missing_file(tmp_path):
    root = _wallet(tmp_path, secretSeed=SEED, ss58Address="5Da89oQJWVjmjo9kryjPKPtJssFcKHgXY2NNJtg4LjPDjyik")
    with pytest.raises(NetworkError, match="does not match"):
        load_wallet_hotkey("w", "h", root)
    with pytest.raises(NetworkError, match="no hotkey file"):
        load_wallet_hotkey("w", "other", root)


@pytest.mark.parametrize("n", [0, 1, 63, 64, 300])
def test_u16_vectors_match_scale(n):
    rc = RuntimeConfiguration()
    rc.update_type_registry(load_type_registry_preset("legacy"))
    values = [(i * 7919) % 65536 for i in range(n)]
    expected = rc.create_scale_object("Vec<u16>").encode(values).data
    assert _u16_vec(values) == bytes(expected)


def test_commit_hash_covers_every_field():
    pk = Keypair.create_from_seed(SEED).public_key
    base = commit_hash(pk, NETUID, [2], [65535], [1, 2, 3], 0)
    assert base.startswith("0x") and len(base) == 66
    assert base == commit_hash(pk, NETUID, [2], [65535], [1, 2, 3], 0)
    for changed in (
        commit_hash(pk, NETUID - 1, [2], [65535], [1, 2, 3], 0),
        commit_hash(pk, NETUID, [3], [65535], [1, 2, 3], 0),
        commit_hash(pk, NETUID, [2], [65534], [1, 2, 3], 0),
        commit_hash(pk, NETUID, [2], [65535], [1, 2, 4], 0),
        commit_hash(pk, NETUID, [2], [65535], [1, 2, 3], 1),
    ):
        assert changed != base


class FakeChain:
    """Answers the storage reads and records the calls a NetworkSubmitter makes."""

    def __init__(self, commit_reveal: bool) -> None:
        self.storage = {
            "CommitRevealWeightsEnabled": commit_reveal,
            "SubnetEpochIndex": 5,
            "RevealPeriodEpochs": 1,
        }
        self.commits: list = []
        self.calls: list[tuple[str, dict]] = []
        self.block = 100

    def query(self, module, name, params):
        if name == "WeightCommits":
            return SimpleNamespace(value=list(self.commits))
        return SimpleNamespace(value=self.storage[name])

    def compose_call(self, module, function, params):
        return (function, params)

    def create_signed_extrinsic(self, call, keypair):
        return call

    def submit_extrinsic(self, ext, wait_for_inclusion):
        function, params = ext
        self.calls.append((function, params))
        self.block += 1
        if function == "commit_weights":
            self.commits.append((params["commit_hash"], self.storage["SubnetEpochIndex"], self.block, 0))
        if function == "reveal_weights":
            self.commits = []
        return SimpleNamespace(is_success=True, block_hash=self.block, error_message=None)

    def get_block_number(self, block_hash):
        return block_hash


def test_set_weights_when_commit_reveal_is_off(tmp_path):
    chain = FakeChain(commit_reveal=False)
    sub = NetworkSubmitter(chain, Keypair.create_from_seed(SEED), NETUID, tmp_path / "reveals.json")
    out = sub.submit([2], [65535], 0, "h")
    assert out["ok"] and out["mode"] == "set_weights"
    assert chain.calls == [
        ("set_weights", {"netuid": NETUID, "dests": [2], "weights": [65535], "version_key": 0})
    ]
    assert sub.pending == []


def test_commit_then_reveal_in_the_reveal_epoch(tmp_path):
    chain = FakeChain(commit_reveal=True)
    path = tmp_path / "reveals.json"
    kp = Keypair.create_from_seed(SEED)
    sub = NetworkSubmitter(chain, kp, NETUID, path)
    out = sub.submit([2], [65535], 0, "h")
    assert out["ok"] and out["mode"] == "commit"
    ((function, params),) = chain.calls
    assert function == "commit_weights"
    pending = sub.pending[0]
    assert params["commit_hash"] == commit_hash(kp.public_key, NETUID, [2], [65535], pending.salt, 0)
    # the salt waits on disk, readable by the validator only
    assert json.loads(path.read_text())[0]["commit_hash"] == params["commit_hash"]
    assert path.stat().st_mode & 0o077 == 0
    # still the commit epoch: nothing to reveal yet; a restarted validator still knows the commit
    assert sub.reveal_due() == []
    restarted = NetworkSubmitter(chain, kp, NETUID, path)
    assert len(restarted.pending) == 1
    chain.storage["SubnetEpochIndex"] = 6
    notes = restarted.reveal_due()
    assert notes and "revealed" in notes[0]
    function, params = chain.calls[-1]
    assert function == "reveal_weights"
    assert params == {
        "netuid": NETUID,
        "uids": [2],
        "values": [65535],
        "salt": pending.salt,
        "version_key": 0,
    }
    assert restarted.pending == [] and json.loads(path.read_text()) == []


def test_an_expired_commit_is_dropped_without_a_reveal(tmp_path):
    chain = FakeChain(commit_reveal=True)
    sub = NetworkSubmitter(chain, Keypair.create_from_seed(SEED), NETUID, tmp_path / "reveals.json")
    sub.submit([2], [65535], 0, "h")
    chain.storage["SubnetEpochIndex"] = 7
    notes = sub.reveal_due()
    assert notes and "expired" in notes[0]
    assert [f for f, _ in chain.calls] == ["commit_weights"]
    assert sub.pending == []


def test_a_refusal_before_inclusion_is_reported_by_name(tmp_path):
    from substrateinterface.exceptions import SubstrateRequestException

    chain = FakeChain(commit_reveal=False)

    def refuse(ext, wait_for_inclusion):
        raise SubstrateRequestException(
            {"code": 1010, "message": "Invalid Transaction", "data": "Custom error: 6"}
        )

    chain.submit_extrinsic = refuse
    sub = NetworkSubmitter(chain, Keypair.create_from_seed(SEED), NETUID, tmp_path / "reveals.json")
    out = sub.submit([2], [65535], 0, "h")
    assert out == {"ok": False, "block_number": None, "error": "RateLimitExceeded", "mode": "set_weights"}
