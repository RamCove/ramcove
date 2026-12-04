"""RamCove miner command line.

The short way: keep your change as a folder of engine files and submit the folder.

    ramcove-miner new my-change --file vllm/v1/core/block_pool.py   # the champion's files, to edit
    #   edit my-change/vllm/..., and describe the change in my-change/ramcove.json
    ramcove-miner submit my-change --wallet my_wallet --hotkey my_hotkey   # diff, pack, sign, free checks, queue
    ramcove-miner status --wallet my_wallet --hotkey my_hotkey            # your submissions

The parts, for an artifact you build yourself:

    ramcove-miner pack     --patch patch.diff --manifest manifest.json --out artifact.tar.gz
    ramcove-miner preflight --artifact artifact.tar.gz --wallet my_wallet --hotkey my_hotkey
    ramcove-miner submit   artifact.tar.gz --wallet my_wallet --hotkey my_hotkey
    ramcove-miner status   --submission sub_...
    ramcove-miner withdraw --submission sub_... --wallet my_wallet --hotkey my_hotkey --reason "..."
    ramcove-miner champion-code --out champion/             # the champion's patches, to build on

Sign with a Bittensor wallet hotkey (``--wallet``/``--hotkey``, read from ``~/.bittensor/wallets`` or
``--wallet-path``). ``--key-uri`` takes a development key and is refused unless the API reports the dev chain.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import tarfile
from pathlib import Path

import httpx
from substrateinterface import Keypair

from . import folder as folders
from .artifact import pack, sign_artifact
from .wallet import WalletError, load_hotkey

# the operator's API; set RAMCOVE_API once instead of passing --api to every command
DEFAULT_API = os.environ.get("RAMCOVE_API", "http://127.0.0.1:8787")


class CliError(SystemExit):
    pass


def _api(base: str) -> httpx.Client:
    return httpx.Client(base_url=base.rstrip("/"), timeout=60.0, follow_redirects=False)


def _check(r: httpx.Response) -> dict:
    if r.status_code >= 400:
        try:
            err = r.json()["error"]
        except Exception:  # noqa: BLE001
            raise CliError(f"request failed: {r.status_code} {r.text[:200]}") from None
        raise CliError(f"{err.get('code')}: {err.get('message')}")
    return r.json()


def cmd_pack(args: argparse.Namespace) -> int:
    manifest = json.loads(Path(args.manifest).read_text())
    patch = Path(args.patch).read_text()
    data = pack(manifest, patch, Path(args.notice).read_text() if args.notice else None)
    Path(args.out).write_bytes(data)
    print(f"wrote {args.out} ({len(data)} bytes)")
    return 0


def _session(client: httpx.Client, keypair: Keypair, network: str) -> None:
    """Sign in with the hotkey: a message that authorizes nothing on chain."""
    ch = _check(client.post("/v1/auth/challenge", json={"hotkey": keypair.ss58_address}))
    sig = "0x" + keypair.sign(ch["message"].encode()).hex()
    _check(client.post("/v1/auth/verify", json={"nonce": ch["nonce"], "signature": sig}))


def _keypair(args: argparse.Namespace, meta: dict) -> Keypair:
    if getattr(args, "wallet", None):
        try:
            return load_hotkey(args.wallet, args.hotkey or "default", args.wallet_path)
        except WalletError as e:
            raise CliError(str(e)) from None
    if not getattr(args, "key_uri", None):
        raise CliError("sign with --wallet NAME --hotkey NAME (or --key-uri on the dev chain)")
    if not meta.get("simulated_chain"):
        raise CliError("--key-uri is a development key. Sign with --wallet and --hotkey on a real network.")
    return Keypair.create_from_uri(args.key_uri)


def _add_signer(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--wallet", help="Bittensor wallet name (its hotkey signs; the coldkey is never read)")
    sp.add_argument("--hotkey", help="hotkey name within the wallet (default: default)")
    sp.add_argument(
        "--wallet-path", help="wallet directory (default: $BT_WALLET_PATH or ~/.bittensor/wallets)"
    )
    sp.add_argument("--key-uri", help="a development key such as //Dev (dev chain only)")


def cmd_preflight(args: argparse.Namespace) -> int:
    data = Path(args.artifact).read_bytes()
    with _api(args.api) as client:
        meta = _check(client.get("/v1/meta"))
        kp = _keypair(args, meta)
        _session(client, kp, meta["network"])
        profile = _check(client.get("/v1/profile"))["profile"]
        sig = sign_artifact(kp, data, meta["network"], profile["profile_id"], profile["version"])
        r = _check(
            client.post(
                "/v1/miner/preflight", files={"file": ("artifact.tar.gz", data)}, data={"signature": sig}
            )
        )
    print(json.dumps(r, indent=2))
    return 0 if r["ok"] else 2


def _champion_patches(client: httpx.Client) -> tuple[dict, list[str]]:
    """The champion's stack: the pinned engine and its patches in order, each checked against its hash."""
    b = _check(client.get("/v1/champion-code"))
    patches = []
    for c in b["patches"]:
        r = client.get(c["download"])
        if r.status_code != 200 or hashlib.sha256(r.content).hexdigest() != c["artifact_sha256"]:
            raise CliError(f"champion version {c['version']} could not be downloaded and checked")
        patches.append(patch_from_artifact(r.content))
    return b, patches


def cmd_new(args: argparse.Namespace) -> int:
    folder = Path(args.folder)
    with _api(args.api) as client:
        b, patches = _champion_patches(client)
    try:
        files = folders.start_folder(folder, args.file or [], b["engine"], patches)
    except folders.FolderError as e:
        raise CliError(str(e)) from None
    e = b["engine"]
    print(
        f"made {folder}/ for champion v{b['current_champion_version']} ({e['repo']} {e.get('tag', '')} at {e['commit'][:8]})"
    )
    for f in files:
        print(f"  {folder}/{f}")
    print(f"next: edit the files, describe the change in {folder}/{folders.META_FILE}, then")
    print(f"      ramcove-miner submit {folder} --wallet <wallet> --hotkey <hotkey>")
    print(f"allowed paths: {', '.join(e['allowed_paths'])}")
    return 0


def _folder_artifact(client: httpx.Client, folder: Path, kp: Keypair, profile: dict, out: Path) -> bytes:
    b, patches = _champion_patches(client)
    try:
        folders.require_champion_files(folder, patches)
        meta = folders.read_meta(folder)
        patch, changed = folders.build_patch(folder, b["engine"])
    except folders.FolderError as e:
        raise CliError(str(e)) from None
    manifest = folders.manifest(meta, folder, kp.ss58_address, profile, b["current_champion_version"])
    data = pack(manifest, patch)
    out.write_bytes(data)
    print(f"built {out} from {folder}/: {len(changed)} file(s) changed against the engine")
    for p in changed:
        print(f"  {p}")
    return data


def cmd_submit(args: argparse.Namespace) -> int:
    target = Path(args.target or args.artifact or "")
    if not str(target) or not target.exists():
        raise CliError("give the folder (or artifact) to submit, e.g. ramcove-miner submit my-change ...")
    with _api(args.api) as client:
        meta = _check(client.get("/v1/meta"))
        kp = _keypair(args, meta)
        profile = _check(client.get("/v1/profile"))["profile"]
        if target.is_dir():
            out = target.parent / f"{target.name}.tar.gz"
            data = _folder_artifact(client, target, kp, profile, out)
        else:
            data = target.read_bytes()
        if args.dry_run:
            from ramcove_protocol.preflight import run_preflight
            from ramcove_protocol.rules import ProfileVersion

            res = run_preflight(data, ProfileVersion.model_validate(profile), set(), signature_ok=None)
            print("free checks (local, nothing sent):", "passed" if res.ok else "failed")
            for e in res.errors:
                print(f"  - {e['code']}: {e['message']}")
            return 0 if res.ok else 2
        _session(client, kp, meta["network"])
        sig = sign_artifact(kp, data, meta["network"], profile["profile_id"], profile["version"])
        pre = _check(
            client.post(
                "/v1/miner/preflight", files={"file": ("artifact.tar.gz", data)}, data={"signature": sig}
            )
        )
        print("free checks:", "passed" if pre["ok"] else "failed")
        for e in pre.get("errors", []):
            print(f"  - {e['code']}: {e['message']}")
        if not pre["ok"]:
            return 2
        sub = pre["submission_id"]
        print(f"submission {sub}")
        # submitting is free: join the queue now, or the free waiting list while capacity is fully booked
        res = _check(client.post(f"/v1/miner/submissions/{sub}/admit", headers={"idempotency-key": sub}))
        if res["status"] == "waitlisted":
            print(f"waiting list: {res.get('message')}")
            print(
                "you are invited in order when capacity frees; to join the queue then, run this same command "
                "again (it sends nothing new). Follow it with: ramcove-miner status --submission " + sub
            )
            return 0
        a = res["admission"]
        block, index = a["admission_key"]
        print(
            f"in the queue: admission block {block}, index {index}"
            f"{' (simulated chain)' if meta['simulated_chain'] else ''}"
        )
        print("follow it with: ramcove-miner status --submission " + sub)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    with _api(args.api) as client:
        meta = _check(client.get("/v1/meta"))
        if args.key_uri or args.wallet:
            _session(client, _keypair(args, meta), meta["network"])
        if not args.submission:
            if not (args.key_uri or args.wallet):
                raise CliError(
                    "give --submission sub_..., or your --wallet and --hotkey to list your submissions"
                )
            items = _check(client.get("/v1/miner/submissions"))["items"]
            if not items:
                print("no submissions from this hotkey yet")
            for it in items:
                outcome = (it.get("outcome") or {}).get("summary") or ""
                print(f"{it['submission_id']}  {it['state_label']:<32} {it['lineage']}  {outcome}")
            return 0
        r = _check(client.get(f"/v1/submissions/{args.submission}"))
    print(f"{r['submission_id']}  {r['state_label']}")
    if r.get("outcome", {}).get("summary"):
        print(f"  outcome: {r['outcome']['summary']}")
    for t in r.get("timeline", []):
        print(f"  {t['stage']:<14} {t['status']:<10} {t.get('worker') or ''}")
    return 0


def patch_from_artifact(data: bytes, max_bytes: int = 20 * 1024 * 1024) -> str:
    """Read only patch.diff from a champion's artifact, refusing anything but a regular file."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        member = tf.getmember("patch.diff")
        if not member.isreg() or member.size > max_bytes:
            raise CliError("the champion's artifact has no readable patch.diff")
        return tf.extractfile(member).read().decode()


def cmd_withdraw(args: argparse.Namespace) -> int:
    """Withdraw a submission, for example one that passed the free checks but will not be sent as it is, so
    the hotkey can submit a changed artifact (one active submission per hotkey and per lineage)."""
    with _api(args.api) as client:
        meta = _check(client.get("/v1/meta"))
        _session(client, _keypair(args, meta), meta["network"])
        _check(client.post(f"/v1/miner/submissions/{args.submission}/withdraw", json={"reason": args.reason}))
    print(f"{args.submission}  withdrawn")
    return 0


def cmd_champion_code(args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with _api(args.api) as client:
        b = _check(client.get("/v1/champion-code"))
        written = []
        for n, c in enumerate(b["patches"], start=1):
            r = client.get(c["download"])
            if r.status_code != 200:
                raise CliError(f"could not download champion version {c['version']}: {r.status_code}")
            if hashlib.sha256(r.content).hexdigest() != c["artifact_sha256"]:
                raise CliError(f"champion version {c['version']} does not match its published hash")
            path = out / f"{n:02d}-champion-v{c['version']}.diff"
            path.write_text(patch_from_artifact(r.content))
            written.append({**c, "file": path.name})
    (out / "stack.json").write_text(
        json.dumps(
            {
                "engine": b["engine"],
                "engine_args": b.get("engine_args"),
                "champion_version": b["current_champion_version"],
                "patches": written,
            },
            indent=2,
        )
        + "\n"
    )
    e = b["engine"]
    if not written:
        print(
            f"champion version {b['current_champion_version']} is the unmodified engine "
            f"({e['repo']} at {e['commit'][:8]}): there are no patches"
        )
    for w in written:
        print(f"wrote {out / w['file']}  (champion v{w['version']}, sha256 {w['artifact_sha256'][:12]}…)")
    if written:
        print(f"apply them in order to {e['repo']} at {e['commit'][:8]} (git apply), then build on top")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ramcove-miner", description="Submit code to the RamCove competition")
    p.add_argument("--api", default=DEFAULT_API, help=f"API base URL (default {DEFAULT_API})")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("pack", help="build a reproducible artifact")
    sp.add_argument("--patch", required=True)
    sp.add_argument("--manifest", required=True)
    sp.add_argument("--notice")
    sp.add_argument("--out", default="artifact.tar.gz")
    sp.set_defaults(fn=cmd_pack)

    sp = sub.add_parser("preflight", help="run the free checks")
    sp.add_argument("--artifact", required=True)
    _add_signer(sp)
    sp.set_defaults(fn=cmd_preflight)

    sp = sub.add_parser("new", help="start a submission folder with the champion's files to edit")
    sp.add_argument("folder")
    sp.add_argument("--file", action="append", help="an engine file to copy in for editing (repeatable)")
    sp.set_defaults(fn=cmd_new)

    sp = sub.add_parser("submit", help="a folder or artifact: free checks, then join the queue (free)")
    sp.add_argument("target", nargs="?", help="your submission folder (or a built artifact .tar.gz)")
    sp.add_argument("--artifact", help="a built artifact (same as giving it as the target)")
    sp.add_argument(
        "--dry-run", action="store_true", help="build and run the free checks locally; send nothing"
    )
    _add_signer(sp)
    sp.set_defaults(fn=cmd_submit)

    sp = sub.add_parser("status", help="show a submission, or list yours")
    sp.add_argument("--submission")
    _add_signer(sp)
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("withdraw", help="withdraw a submission (free; frees the hotkey and lineage)")
    sp.add_argument("--submission", required=True)
    _add_signer(sp)
    sp.add_argument("--reason", default="withdrawn by the miner")
    sp.set_defaults(fn=cmd_withdraw)

    sp = sub.add_parser("champion-code", help="download the champion's patches to build on")
    sp.add_argument("--out", default="champion")
    sp.set_defaults(fn=cmd_champion_code)

    args = p.parse_args(argv)
    try:
        return int(args.fn(args))
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
