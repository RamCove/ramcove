"""The miner door: the public proxy forwards the miner tool's own routes, stamped x-ramcove-channel: miner,
so miners can submit from their own machines. The API serves that door those routes and nothing else."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from ramcove_api.main import create_app
from ramcove_api.store.db import tx
from ramcove_miner import cli as miner_cli
from substrateinterface import Keypair

from .helpers import make_ctx

pytestmark = pytest.mark.db

MINER = {"x-ramcove-channel": "miner"}


@pytest.fixture
def ctx(tmp_path):
    return make_ctx(tmp_path)


@pytest.fixture
def door(ctx):
    return TestClient(create_app(ctx), base_url="https://testserver", headers=MINER)


@pytest.mark.parametrize("path", ["/v1/meta", "/v1/profile", "/v1/champion-code"])
def test_the_reads_the_miner_tool_needs_are_served(door, path):
    assert door.get(path).status_code == 200, path


def test_sign_in_and_the_miner_routes_reach_the_api(door):
    hotkey = Keypair.create_from_uri("//MinerDoor").ss58_address
    assert door.post("/v1/auth/challenge", json={"hotkey": hotkey}).status_code == 200
    # reached the route: refused for the missing session, not by the door
    r = door.post("/v1/miner/preflight", files={"file": ("a.tar.gz", b"x")}, data={"signature": "0x00"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/v1/dashboard"),
        ("get", "/v1/status"),
        ("post", "/v1/worker/heartbeat"),
        ("post", "/v1/worker/lease"),
        ("post", "/v1/demo/tick"),
        ("post", "/v1/auth/demo"),
        ("get", "/v1/validator/chain-view"),
        ("get", "/docs"),
        ("get", "/openapi.json"),
        ("post", "/v1/submissions/sub_x/anything"),
        ("get", "/v1/submissions/../worker/lease"),
    ],
)
def test_everything_else_is_refused_at_the_miner_door(door, method, path):
    r = getattr(door, method)(path)
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_on_miner_door", (path, r.text)


def test_an_unknown_stamp_is_treated_as_the_read_only_public_door(ctx):
    other = TestClient(create_app(ctx), base_url="https://testserver", headers={"x-ramcove-channel": "x"})
    r = other.post("/v1/auth/challenge", json={"hotkey": Keypair.create_from_uri("//U").ss58_address})
    assert r.status_code == 403 and r.json()["error"]["code"] == "local_only"


def test_a_folder_is_submitted_through_the_miner_door(ctx, tmp_path, monkeypatch, capsys):
    from ramcove_miner import folder as folders

    from tests.unit.test_miner_wallet import write_hotkey

    app = create_app(ctx)
    monkeypatch.setattr(
        miner_cli, "_api", lambda base: TestClient(app, base_url="https://testserver", headers=MINER)
    )
    original = "# pool\nimport weakref\n\n\nPOOL = 1\n"
    monkeypatch.setattr(folders, "fetch_original", lambda repo, commit, path: original)
    kp = write_hotkey(tmp_path / "wallets", "w", "h")
    with tx(ctx.engine) as conn:
        ctx.chain(conn).store.register(ctx.settings.netuid, kp.ss58_address)
    signer = ["--wallet", "w", "--hotkey", "h", "--wallet-path", str(tmp_path / "wallets")]
    work = tmp_path / "door-test"
    assert miner_cli.main(["new", str(work), "--file", "vllm/v1/core/block_pool.py"]) == 0
    (work / "vllm/v1/core/block_pool.py").write_text(original.replace("POOL = 1", "POOL = 3"))
    meta = json.loads((work / "ramcove.json").read_text())
    (work / "ramcove.json").write_text(json.dumps({**meta, "method": "Through the miner door, end to end."}))
    capsys.readouterr()
    assert miner_cli.main(["submit", str(work), *signer]) == 0
    out = capsys.readouterr().out
    assert "free checks: passed" in out and "submission sub_" in out, out
    assert miner_cli.main(["status", *signer]) == 0
    assert "door-test" in capsys.readouterr().out
