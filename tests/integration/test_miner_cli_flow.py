"""The documented miner flow through the miner tool: pack, preflight, then submit the same file; and withdraw a
submission that passed the free checks so a changed artifact can be sent."""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient
from ramcove_api.main import create_app
from ramcove_api.store.db import tx
from ramcove_miner import cli as miner_cli
from substrateinterface import Keypair

from .helpers import make_ctx

pytestmark = pytest.mark.db

URI = "//RamCoveMinerFlowTest"


def patch(line: str) -> str:
    return (
        "diff --git a/vllm/v1/core/block_pool.py b/vllm/v1/core/block_pool.py\n"
        "--- a/vllm/v1/core/block_pool.py\n+++ b/vllm/v1/core/block_pool.py\n"
        f"@@ -1,2 +1,3 @@\n # pool\n+{line}\n import weakref\n"
    )


@pytest.fixture
def miner(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    app = create_app(ctx)
    monkeypatch.setattr(miner_cli, "_api", lambda base: TestClient(app))
    hotkey = Keypair.create_from_uri(URI).ss58_address
    with tx(ctx.engine) as conn:
        profile = ctx.profile(conn)
        ctx.chain(conn).store.register(ctx.settings.netuid, hotkey)

    def build(name: str, line: str) -> str:
        manifest = {
            "schema": "ramcove.manifest/1",
            "profile_id": profile.profile_id,
            "profile_version": profile.version,
            "hotkey": hotkey,
            "lineage": "flow-test",
            "parent_champion_version": 0,
            "method": "A one-line change used to test the miner tool's flow.",
            "mechanism": "allocation",
            "license": "Apache-2.0",
        }
        (tmp_path / f"{name}.json").write_text(json.dumps(manifest))
        (tmp_path / f"{name}.diff").write_text(patch(line))
        out = str(tmp_path / f"{name}.tar.gz")
        args = [
            "pack",
            "--patch",
            str(tmp_path / f"{name}.diff"),
            "--manifest",
            str(tmp_path / f"{name}.json"),
        ]
        assert miner_cli.main([*args, "--out", out]) == 0
        return out

    return build


def preflight(capsys, artifact: str) -> dict:
    capsys.readouterr()
    code = miner_cli.main(["preflight", "--artifact", artifact, "--key-uri", URI])
    out = json.loads(capsys.readouterr().out)
    assert code == (0 if out["ok"] else 2)
    return out


def test_submit_after_preflight_reuses_the_submission(miner, capsys):
    artifact = miner("a", "FLOW = 1")
    first = preflight(capsys, artifact)
    assert first["ok"], first
    # again, before joining the queue: the same submission, not an exact duplicate
    again = preflight(capsys, artifact)
    assert again["ok"] and again["submission_id"] == first["submission_id"], again
    assert miner_cli.main(["submit", "--artifact", artifact, "--key-uri", URI]) == 0
    out = capsys.readouterr().out
    assert "free checks: passed" in out and f"submission {first['submission_id']}" in out, out
    # it has left the free-checks state (the simulated test workers put hand-written code on the waiting list),
    # so sending the same bytes again is a duplicate
    late = preflight(capsys, artifact)
    assert not late["ok"] and [e["code"] for e in late["errors"]] == ["exact_duplicate"], late


def test_withdraw_frees_the_hotkey_for_a_changed_artifact(miner, capsys):
    first = preflight(capsys, miner("a", "FLOW = 1"))
    changed = miner("b", "FLOW = 2")
    capsys.readouterr()
    # one active submission per hotkey: the changed artifact is refused until the first is withdrawn
    assert miner_cli.main(["preflight", "--artifact", changed, "--key-uri", URI]) == 1
    assert "active_limit" in capsys.readouterr().err
    sub = first["submission_id"]
    assert miner_cli.main(["withdraw", "--submission", sub, "--key-uri", URI]) == 0
    assert re.search(rf"{sub}\s+withdrawn", capsys.readouterr().out)
    second = preflight(capsys, changed)
    assert second["ok"] and second["submission_id"] != sub, second
