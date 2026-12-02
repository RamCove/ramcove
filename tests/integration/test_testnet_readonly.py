"""Network mode against the public Bittensor test network, read only. Selected with
``RAMCOVE_TESTNET_NETUID=<netuid> uv run pytest -m chain_readonly tests/integration/test_testnet_readonly.py``."""

import os

import pytest
from ramcove_api.config import DEFAULT_ENDPOINTS
from ramcove_api.services.network_chain import NetworkChain
from ramcove_chain.network import TESTNET

pytestmark = pytest.mark.chain_readonly

NETUID = int(os.environ.get("RAMCOVE_TESTNET_NETUID", "0"))


@pytest.fixture(scope="module")
def chain():
    if NETUID <= 0:
        pytest.skip("set RAMCOVE_TESTNET_NETUID to a subnet on the test network")
    return NetworkChain(DEFAULT_ENDPOINTS["test"], TESTNET)


def test_the_endpoint_is_the_test_network_and_finalizes(chain):
    assert chain.genesis_hash() == TESTNET.genesis_hash
    assert chain.finalized_head().number > 8_500_000


def test_the_subnet_owner_hotkey_is_registered_on_its_subnet(chain):
    owner = chain.subnet_operator_hotkey(NETUID)
    block, uids = chain.hotkey_uid_map(NETUID)
    assert owner in uids and block > 0
    _, permitted = chain.validator_permit_hotkeys(NETUID)
    assert permitted <= set(uids)
