"""ADR 0019: a hotkey refused for sending a duplicate of earlier code cannot submit again for 24 hours; other
refusals leave it free to fix the mistake and send again at once."""

from __future__ import annotations

from datetime import timedelta

import pytest
from ramcove_api.services import intake
from ramcove_api.store.db import now, tx
from ramcove_api.store.schema import identities, submissions
from ramcove_miner.artifact import pack, sign_artifact
from ramcove_miner.fixtures import by_name, manifest_for
from sqlalchemy.dialects.postgresql import insert
from substrateinterface import Keypair

from .helpers import make_ctx
from .test_protocol_safety import allow_untrusted

pytestmark = pytest.mark.db


@pytest.fixture
def ctx(tmp_path):
    c = make_ctx(tmp_path)
    allow_untrusted(c)
    return c


def send(ctx, kp: Keypair, patch_tag: str, lineage: str, signature: str | None = None) -> dict:
    """An artifact through the free checks: the same ``patch_tag`` gives the same patch."""
    with tx(ctx.engine) as conn:
        conn.execute(
            insert(identities)
            .values(hotkey=kp.ss58_address, display_name="dup", demo=True)
            .on_conflict_do_nothing()
        )
        profile = ctx.profile(conn)
    fx = by_name("fragmentation-aware-allocator")
    manifest = manifest_for(fx, kp.ss58_address, profile.profile_id, profile.version, 0)
    manifest["lineage"] = lineage
    data = pack(manifest, fx["patch"] + f"+DUP_{patch_tag} = 1\n")
    sig = signature or sign_artifact(kp, data, ctx.settings.network, profile.profile_id, profile.version)
    return intake.preflight(ctx, kp.ss58_address, data, sig)


def codes(result: dict) -> list[str]:
    return [e["code"] for e in result["errors"]]


def test_a_duplicate_locks_the_hotkey_for_a_day(ctx, monkeypatch):
    first, second = Keypair.create_from_uri("//DupFirst"), Keypair.create_from_uri("//DupSecond")
    assert send(ctx, first, "a", "dup-original")["ok"]

    # the same patch under another lineage and hotkey: a cosmetic duplicate
    dup = send(ctx, second, "a", "dup-renamed")
    assert not dup["ok"] and "cosmetic_duplicate" in codes(dup)

    # new code from that hotkey is refused until the day is over, and the refusal says until when
    locked = send(ctx, second, "b", "dup-new")
    assert codes(locked) == ["duplicate_lock"]
    assert "24 hours" in locked["errors"][0]["message"] and "UTC" in locked["errors"][0]["message"]
    with tx(ctx.engine) as conn:
        assert intake.duplicate_lock_until(conn, first.ss58_address) is None  # the original sender is free

    # a day later it can send again (the audit log is append-only, so the clock moves instead)
    later = now() + timedelta(hours=25)
    monkeypatch.setattr(intake, "now", lambda: later)
    assert send(ctx, second, "b", "dup-new")["ok"]


def test_other_refusals_do_not_lock(ctx):
    kp = Keypair.create_from_uri("//DupSigner")
    bad = send(ctx, kp, "c", "dup-signature", signature="00" * 64)
    assert not bad["ok"] and not set(codes(bad)) & intake.DUPLICATE_CODES
    with tx(ctx.engine) as conn:
        assert intake.duplicate_lock_until(conn, kp.ss58_address) is None
    assert send(ctx, kp, "c", "dup-signature")["ok"]  # fixed and sent again at once


def test_sending_a_waiting_submission_again_accepts_its_invitation_without_a_lock(ctx):
    """A submission on the waiting list, or invited from it, is the same submission when its hotkey sends the same
    file again: that is how the invitation is accepted. It is not a duplicate and does not lock the hotkey."""
    import dataclasses

    from ramcove_api.services import control

    from .helpers import bring_workers_online

    ctx.settings = dataclasses.replace(ctx.settings, single_use_hotkeys=True)
    kp = Keypair.create_from_uri("//DupWaiting")
    with tx(ctx.engine) as conn:
        conn.execute(
            insert(identities)
            .values(hotkey=kp.ss58_address, display_name="dup", demo=True)
            .on_conflict_do_nothing()
        )
        ctx.chain(conn).store.register(ctx.settings.netuid, kp.ss58_address)
        profile = ctx.profile(conn)
    fx = by_name("fragmentation-aware-allocator")
    manifest = manifest_for(fx, kp.ss58_address, profile.profile_id, profile.version, 0)
    manifest["lineage"] = "dup-waiting"
    data = pack(manifest, fx["patch"] + "+DUP_waiting = 1\n")
    sig = sign_artifact(kp, data, ctx.settings.network, profile.profile_id, profile.version)

    first = intake.preflight(ctx, kp.ss58_address, data, sig)
    sid = first["submission_id"]
    assert intake.admit(ctx, sid, kp.ss58_address)["status"] == "waitlisted"  # no worker is ready yet
    again = intake.preflight(ctx, kp.ss58_address, data, sig)
    assert again["ok"] and again["submission_id"] == sid, again

    bring_workers_online(ctx)
    control.tick(ctx)  # capacity frees: the waiting submission is invited
    from .helpers import state

    assert state(ctx, sid).state == "invited"
    accepted = intake.preflight(ctx, kp.ss58_address, data, sig)
    assert accepted["ok"] and accepted["submission_id"] == sid
    # joining depends on this test environment's capacity (its workers are not calibrated): either way the
    # resend was the same submission and nothing was locked
    assert intake.admit(ctx, sid, kp.ss58_address)["status"] in ("admitted", "waitlisted")
    with tx(ctx.engine) as conn:
        assert intake.duplicate_lock_until(conn, kp.ss58_address) is None
        # once it has joined the queue, the same file again is a duplicate as before
        conn.execute(
            submissions.update()
            .where(submissions.c.id == sid)
            .values(state="admitted", admitted_at=now(), invited_until=None)
        )
    late = intake.preflight(ctx, kp.ss58_address, data, sig)
    assert not late["ok"] and "exact_duplicate" in codes(late)
