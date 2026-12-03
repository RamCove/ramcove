"""a champion carries its baselines

Besides its score, an evaluation sets a challenger against the champion's score at the tighter cache budget,
its short-request result, its accuracy under load, its memory figures and its answers. These were kept per
worker, so a worker without them, or a champion whose winner checks never ran, needed a calibration. They
now live on the champion itself: a winner's come from its winner checks, any other champion's from the
champion it was compared against, a restored stack's from the version it restores.
Every worker of the profile takes them from there. Only the tuned baseline is measured, once, at profile setup.

Existing champions are filled from what was already measured: a worker's kept calibration of that version,
else the latest completed calibration of that version or of the same stack. A record without accuracy under
load (a calibration that kept a known score did not measure it) takes the previous champion's, as a
champion without winner checks now does.

Revision ID: 0009
Revises: 0008
"""

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

KEYS = (
    "capacity_milli_rps",
    "tight_capacity_milli_rps",
    "flag",
    "pctl",
    "answers",
    "under_load",
    "kv_tokens",
    "peak_gpu_mib",
    "simulated",
)


def _record(result: dict | None) -> dict | None:
    result = result or {}
    if not result.get("capacity_milli_rps"):
        return None
    return {k: result[k] for k in KEYS if k in result}


def upgrade() -> None:
    op.add_column("champions", sa.Column("baselines", JSONB(), nullable=True))
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT profile_id, version, artifact_sha256 FROM champions ORDER BY profile_id, version")
    ).all()
    last_under_load: dict[str, dict] = {}
    for profile_id, version, sha in rows:
        record = None
        kept = conn.execute(
            sa.text(
                "SELECT readiness FROM workers WHERE profile_id = :p AND calibrated_champion_version = :v "
                "ORDER BY calibrated_at DESC NULLS LAST LIMIT 1"
            ),
            {"p": profile_id, "v": version},
        ).scalar()
        if kept:
            record = _record((kept or {}).get("calibration"))
        if record is None:
            measured = conn.execute(
                sa.text(
                    "SELECT j.result FROM jobs j JOIN champions c "
                    "ON c.profile_id = j.profile_id AND c.version = j.champion_version "
                    "WHERE j.profile_id = :p AND j.stage = 'calibration' AND j.status = 'done' "
                    "AND c.artifact_sha256 IS NOT DISTINCT FROM :a "
                    "ORDER BY (j.champion_version = :v) DESC, j.updated_at DESC LIMIT 1"
                ),
                {"p": profile_id, "v": version, "a": sha},
            ).scalar()
            record = _record(measured)
        if record is not None:
            if record.get("under_load"):
                last_under_load[profile_id] = record["under_load"]
            elif profile_id in last_under_load:
                record["under_load"] = last_under_load[profile_id]
            conn.execute(
                sa.text(
                    "UPDATE champions SET baselines = CAST(:b AS JSONB) WHERE profile_id = :p AND version = :v"
                ),
                {"b": json.dumps(record), "p": profile_id, "v": version},
            )
            # a worker holding this version holds the same record as the champion
            conn.execute(
                sa.text(
                    "UPDATE workers SET readiness = jsonb_set(coalesce(readiness, '{}'::jsonb), '{calibration}', "
                    "CAST(:b AS JSONB)) WHERE profile_id = :p AND calibrated_champion_version = :v"
                ),
                {"b": json.dumps(record), "p": profile_id, "v": version},
            )


def downgrade() -> None:
    op.drop_column("champions", "baselines")
