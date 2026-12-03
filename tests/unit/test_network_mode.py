"""Network mode reads the chain it is pointed at, signs with the operator's key file, and refuses to start
half-configured. Nothing here touches a real network: the chain reader is a fake."""

from __future__ import annotations

import os
import stat
from types import SimpleNamespace

import pytest
from ramcove_api.config import ConfigError, load_settings
from ramcove_api.services.context import ServiceError
from ramcove_api.services.network_chain import OPERATOR_HOTKEY_TTL_S, NetworkChain
from ramcove_api.services.validator_access import require_validator
from ramcove_api.signing import ServiceSigner, load_signer_key, new_signer_key
from ramcove_chain.network import TESTNET, NetworkMismatch
from ramcove_chain.types import FinalizedHead
from ramcove_protocol.weight_document import fetch_payload
from substrateinterface import Keypair

NETUID = 65_000  # an example subnet number

OWNER = Keypair.create_from_uri("//NetworkModeOwner").ss58_address
VALIDATOR = Keypair.create_from_uri("//NetworkModeValidator")


class FakeReader:
    made = 0

    def __init__(self, url, identity, head=100, fail=0):
        FakeReader.made += 1
        self.head, self.fail, self.calls = head, fail, []

    def _tick(self, name):
        self.calls.append(name)
        if self.fail:
            self.fail -= 1
            raise ConnectionError("socket closed")

    def genesis_hash(self):
        self._tick("genesis")
        return TESTNET.genesis_hash

    def finalized_head(self):
        self._tick("head")
        return FinalizedHead(self.head, f"0x{self.head:064x}")

    def hotkey_uid_map(self, netuid):
        self._tick("uids")
        return self.head, {OWNER: 0, VALIDATOR.ss58_address: 1}

    def validator_permit_hotkeys(self, netuid):
        self._tick("permits")
        return self.head, {VALIDATOR.ss58_address}

    def subnet_operator_hotkey(self, netuid):
        self._tick("owner")
        return OWNER


def chain(reader: FakeReader, clock=lambda: 0.0) -> NetworkChain:
    return NetworkChain("wss://example.invalid", TESTNET, lambda url, ident: reader, clock)


def test_subnet_reads_are_kept_for_the_finalized_block_they_came_from():
    r = FakeReader("", TESTNET)
    c = chain(r)
    assert c.hotkey_uid_map(NETUID) == (100, {OWNER: 0, VALIDATOR.ss58_address: 1})
    assert c.hotkey_uid_map(NETUID)[0] == 100
    assert r.calls.count("uids") == 1  # same head: no second scan of the subnet
    r.head = 101
    c.hotkey_uid_map(NETUID)
    assert r.calls.count("uids") == 2


def test_a_dropped_connection_is_reopened_once_then_reported():
    readers = iter([FakeReader("", TESTNET, fail=1), FakeReader("", TESTNET)])
    c = NetworkChain("wss://example.invalid", TESTNET, lambda url, ident: next(readers))
    assert c.finalized_head().number == 100  # the first reader failed; the second answered
    broken = FakeReader("", TESTNET, fail=99)
    c = chain(broken)
    with pytest.raises(ServiceError) as e:
        c.finalized_head()
    assert e.value.code == "chain_unavailable" and e.value.status == 503


def test_an_endpoint_on_another_network_is_refused():
    def wrong(url, ident):
        raise NetworkMismatch("endpoint genesis 0xabc does not match test")

    with pytest.raises(ServiceError) as e:
        NetworkChain("wss://example.invalid", TESTNET, wrong).genesis_hash()
    assert e.value.code == "chain_mismatch"


def test_the_operator_hotkey_is_read_from_the_chain_and_refreshed():
    now = [0.0]
    r = FakeReader("", TESTNET)
    c = chain(r, clock=lambda: now[0])
    assert c.subnet_operator_hotkey(NETUID) == OWNER
    c.subnet_operator_hotkey(NETUID)
    assert r.calls.count("owner") == 1
    now[0] = OPERATOR_HOTKEY_TTL_S + 1
    c.subnet_operator_hotkey(NETUID)
    assert r.calls.count("owner") == 2


def test_network_mode_needs_a_netuid(monkeypatch):
    monkeypatch.setenv("RAMCOVE_ENV", "testnet")
    monkeypatch.delenv("RAMCOVE_NETUID", raising=False)
    with pytest.raises(ConfigError, match="RAMCOVE_NETUID"):
        load_settings()
    monkeypatch.setenv("RAMCOVE_NETUID", str(NETUID))
    s = load_settings()
    assert (s.network, s.netuid, s.simulated_chain) == ("test", NETUID, False)
    assert s.chain_endpoint == "wss://test.finney.opentensor.ai:443" and not s.demo_features


def test_network_mode_signs_with_the_operator_key_file_and_never_a_demo_key(monkeypatch, tmp_path):
    monkeypatch.setenv("RAMCOVE_ENV", "testnet")
    monkeypatch.setenv("RAMCOVE_NETUID", str(NETUID))
    monkeypatch.delenv("RAMCOVE_SIGNER_KEY_FILE", raising=False)
    with pytest.raises(ConfigError, match="RAMCOVE_SIGNER_KEY_FILE"):
        ServiceSigner(load_settings())
    key = tmp_path / "signer.key"
    address = new_signer_key(key)
    assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
    with pytest.raises(FileExistsError):
        new_signer_key(key)  # never replaced
    monkeypatch.setenv("RAMCOVE_SIGNER_KEY_FILE", str(key))
    signer = ServiceSigner(load_settings())
    assert signer.address == address and not signer.demo
    os.chmod(key, 0o644)
    with pytest.raises(ConfigError, match="readable by others"):
        load_signer_key(key)


def test_on_a_network_a_validator_is_a_hotkey_with_a_permit_on_the_chain(monkeypatch):
    c = chain(FakeReader("", TESTNET))
    settings = SimpleNamespace(simulated_chain=False, netuid=NETUID, network="test")
    ctx = SimpleNamespace(settings=settings, chain=lambda conn: c)

    def ask(kp: Keypair):
        import time

        ts = int(time.time())
        sig = "0x" + kp.sign(fetch_payload("test", kp.ss58_address, ts, "/v1/weights/latest")).hex()
        return require_validator(ctx, kp.ss58_address, str(ts), sig, "/v1/weights/latest")

    assert ask(VALIDATOR) == VALIDATOR.ss58_address
    with pytest.raises(ServiceError) as e:
        ask(Keypair.create_from_uri("//RegisteredButNoPermit"))
    assert e.value.code == "not_a_validator"
