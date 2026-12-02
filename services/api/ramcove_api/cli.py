"""Local administration: migrate, seed, reset, export the OpenAPI document, run a controller tick, and
register, enable or disable evaluation workers."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

from .config import ROOT, load_settings
from .main import build_context, create_app
from .services import seed as seed_svc
from .services.control import tick


def _workers(ctx, args) -> dict:
    """Register a worker under the operator's validator, or switch one on or off."""
    from sqlalchemy import select, update

    from .store.db import tx
    from .store.schema import profile_versions, workers

    with tx(ctx.engine) as conn:
        if args.cmd == "worker-add":
            if conn.execute(select(workers.c.id).where(workers.c.id == args.worker_id)).first():
                return {"added": False, "reason": f"{args.worker_id} already exists"}
            validator = conn.execute(select(workers.c.validator).limit(1)).scalar()
            profile_id = conn.execute(select(profile_versions.c.profile_id).limit(1)).scalar()
            if not (validator and profile_id):
                return {
                    "added": False,
                    "reason": "seed the database first (no operator validator or profile)",
                }
            conn.execute(
                workers.insert().values(
                    id=args.worker_id,
                    validator=validator,
                    profile_id=profile_id,
                    provider=args.provider,
                    public_key=args.public_key,
                    readiness={},
                    ready=False,
                    enabled=True,
                )
            )
            return {"added": True, "worker": args.worker_id, "provider": args.provider}
        enabled = args.cmd == "worker-enable"
        n = conn.execute(
            update(workers).where(workers.c.id == args.worker_id).values(enabled=enabled)
        ).rowcount
        return {"worker": args.worker_id, "enabled": enabled, "updated": bool(n)}


def _alembic(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "services/api/migrations"))
    os.environ["RAMCOVE_MIGRATE_URL"] = url
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ramcove-ctl", description="RamCove local control")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="apply database migrations")
    sub.add_parser("seed", help="seed the labelled demo dataset (demo mode only)")
    sub.add_parser("reset", help="drop, migrate and reseed the demo dataset (demo mode only)")
    sub.add_parser("tick", help="run one controller tick")
    p_scen = sub.add_parser("scenario", help="seed a demo scenario by driving the real services")
    p_scen.add_argument("name", nargs="?", default="champion")
    p_scen.add_argument("--list", action="store_true")
    p_wadd = sub.add_parser("worker-add", help="register an evaluation worker by its signing key")
    p_wadd.add_argument("worker_id")
    p_wadd.add_argument("public_key", help="the worker's ss58 address (its key never leaves the worker)")
    p_wadd.add_argument("--provider", default="container-gpu")
    for name, what in (
        ("worker-enable", "let a worker take jobs"),
        ("worker-disable", "stop giving a worker jobs"),
    ):
        sub.add_parser(name, help=what).add_argument("worker_id")
    p_signer = sub.add_parser(
        "signer-new", help="make the operator's signing key for network mode (prints its public address)"
    )
    p_signer.add_argument("path", help="where to write it (owner-only; an existing file is never replaced)")
    p_openapi = sub.add_parser("openapi", help="write the OpenAPI document")
    p_openapi.add_argument("--out", default=str(ROOT / "var/openapi.json"))
    args = parser.parse_args(argv)

    if args.cmd == "signer-new":
        from .signing import new_signer_key

        try:
            address = new_signer_key(Path(args.path))
        except FileExistsError:
            print(f"{args.path} exists; refusing to replace a signing key", file=sys.stderr)
            return 1
        print(f"wrote {args.path}; public address (pin this in the validator): {address}")
        return 0

    if args.cmd == "openapi":
        spec = create_app(build_context()).openapi()
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n")
        print(f"wrote {out} ({len(spec['paths'])} paths)")
        return 0

    settings = load_settings()
    if args.cmd == "migrate":
        command.upgrade(_alembic(settings.database_url), "head")
        print("database is at head")
        return 0

    ctx = build_context()
    if args.cmd == "seed":
        print(seed_svc.seed_base(ctx))
    elif args.cmd == "reset":
        seed_svc.reset_database(ctx)
        print(seed_svc.seed_base(ctx))
    elif args.cmd == "tick":
        print(tick(ctx))
    elif args.cmd in ("worker-add", "worker-enable", "worker-disable"):
        print(json.dumps(_workers(ctx, args), indent=2))
    elif args.cmd == "scenario":
        from .services.scenarios import SCENARIOS
        from .services.scenarios import run as run_scenario

        if args.list:
            for k, v in SCENARIOS.items():
                print(f"{k:26s} {v}")
            return 0
        print(json.dumps(run_scenario(ctx, args.name), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
