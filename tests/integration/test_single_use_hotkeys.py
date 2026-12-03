"""Each hotkey submits once on the Bittensor networks: a hotkey whose submission joined the queue (or the waiting
list) cannot submit again; one whose submission never joined can."""

from __future__ import annotations

import dataclasses

import pytest
from ramcove_api.services import intake
from ramcove_api.services.context import ServiceError
from ramcove_api.store.db import tx
from ramcove_api.store.schema import identities
from ramcove_miner.artifact import pack, sign_artifact
from ramcove_miner.fixtures import by_name, manifest_for
from ramcove_protocol.state import S
from sqlalchemy.dialects.postgresql import insert
from substrateinterface import Keypair

from .helpers import bring_workers_online, make_ctx, state
from .test_protocol_safety import allow_untrusted


@pytest.fixture
def ctx(tmp_path):
    c = make_ctx(tmp_path)
    bring_workers_online(c)
    return c


def single_use(ctx, on: bool = True) -> None:
    ctx.settings = dataclasses.replace(ctx.settings, single_use_hotkeys=on)


def send(ctx, kp: Keypair, n: int) -> dict:
    """A distinct artifact (patch and lineage) from the given miner, through the free checks."""
    with tx(ctx.engine) as conn:
        conn.execute(
            insert(identities)
            .values(hotkey=kp.ss58_address, display_name="once", demo=True)
            .on_conflict_do_nothing()
        )
        ctx.chain(conn).store.register(ctx.settings.netuid, kp.ss58_address)
        profile = ctx.profile(conn)
    fx = by_name("fragmentation-aware-allocator")
    manifest = manifest_for(fx, kp.ss58_address, profile.profile_id, profile.version, 0)
    manifest["lineage"] = f"once-{n}"
    data = pack(manifest, fx["patch"] + f"+ONCE_{n} = 1\n")
    sig = sign_artifact(kp, data, ctx.settings.network, profile.profile_id, profile.version)
    return intake.preflight(ctx, kp.ss58_address, data, sig)


def test_the_networks_use_each_hotkey_once_and_the_dev_chain_does_not(ctx):
    assert ctx.settings.simulated_chain and not ctx.settings.hotkeys_single_use
    assert dataclasses.replace(ctx.settings, network="test").hotkeys_single_use
    assert not dataclasses.replace(ctx.settings, network="test", single_use_hotkeys=False).hotkeys_single_use


def test_a_hotkey_that_joined_the_queue_cannot_submit_again(ctx):
    allow_untrusted(ctx)
    single_use(ctx)
    kp = Keypair.create_from_uri("//OnceMiner1")
    first = send(ctx, kp, 1)
    assert first["ok"], first["errors"]
    assert intake.admit(ctx, first["submission_id"], kp.ss58_address)["status"] == "admitted"
    intake.withdraw(ctx, first["submission_id"], kp.ss58_address, "done")  # finished or not, it is used
    again = send(ctx, kp, 2)
    assert not again["ok"]
    assert [e["code"] for e in again["errors"]] == ["hotkey_used"]
    fresh = send(ctx, Keypair.create_from_uri("//OnceMiner2"), 3)
    assert fresh["ok"], fresh["errors"]


def test_a_submission_that_never_joined_leaves_the_hotkey_unused(ctx):
    allow_untrusted(ctx)
    single_use(ctx)
    kp = Keypair.create_from_uri("//OnceMiner3")
    first = send(ctx, kp, 4)
    assert first["ok"], first["errors"]
    intake.withdraw(ctx, first["submission_id"], kp.ss58_address, "changed my mind before joining")
    second = send(ctx, kp, 5)
    assert second["ok"], second["errors"]
    assert intake.admit(ctx, second["submission_id"], kp.ss58_address)["status"] == "admitted"


def test_joining_the_queue_checks_again(ctx):
    """A submission that passed the free checks before the hotkey was used cannot join afterwards."""
    allow_untrusted(ctx)
    single_use(ctx, on=False)
    kp = Keypair.create_from_uri("//OnceMiner4")
    first = send(ctx, kp, 6)
    intake.admit(ctx, first["submission_id"], kp.ss58_address)
    intake.withdraw(ctx, first["submission_id"], kp.ss58_address, "done")
    second = send(ctx, kp, 7)  # the rule was off: the free checks let it through
    assert second["ok"], second["errors"]
    single_use(ctx)
    with pytest.raises(ServiceError) as e:
        intake.admit(ctx, second["submission_id"], kp.ss58_address)
    assert e.value.code == "hotkey_used"
    assert state(ctx, second["submission_id"]).state == S.PREFLIGHT_PASSED
