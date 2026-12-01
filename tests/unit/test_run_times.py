"""A submission's time on GPU workers, recovered from each job's lease."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from ramcove_api.config import ROOT
from ramcove_api.services.public import job_run, run_summary
from ramcove_api.services.queue import lease_started_at
from ramcove_protocol.rules import ProfileVersion

PROFILE = ProfileVersion.model_validate(
    json.loads((ROOT / "config/profiles/ramcove-p1@1.2.0.json").read_text())
)
LEASED = datetime(2026, 12, 1, 20, 10, 6, tzinfo=UTC)
NOW = LEASED + timedelta(minutes=30)


def job(stage="full", status="done", leased=LEASED, ran_s=6135):
    lease_s = PROFILE.deadlines.lease_full_s if stage == "full" else PROFILE.deadlines.lease_screen_s
    return SimpleNamespace(
        stage=stage,
        status=status,
        lease_expires_at=None if leased is None else leased + timedelta(seconds=lease_s),
        updated_at=LEASED + timedelta(seconds=ran_s) if status in ("done", "failed") else LEASED,
    )


def test_the_lease_time_comes_back_from_the_lease_expiry():
    assert lease_started_at(job(), PROFILE) == LEASED
    assert lease_started_at(job(stage="screen"), PROFILE) == LEASED
    assert lease_started_at(job(leased=None), PROFILE) is None  # released or never leased
    assert lease_started_at(job(stage="soak"), PROFILE) is None  # no lease length is known for it


def test_a_finished_job_runs_from_its_lease_to_its_result():
    assert job_run(job(), PROFILE, NOW) == {
        "started_at": LEASED,
        "ended_at": LEASED + timedelta(seconds=6135),
        "seconds": 6135,
    }


def test_a_running_job_runs_until_now_and_a_queued_one_has_not_started():
    assert job_run(job(status="leased"), PROFILE, NOW)["seconds"] == 1800
    assert job_run(job(status="queued", leased=None), PROFILE, NOW)["seconds"] is None


def test_the_summary_adds_the_stages_that_ran():
    runs = [
        ("screen", job_run(job(stage="screen", ran_s=700), PROFILE, NOW)),
        ("full", job_run(job(status="leased"), PROFILE, NOW)),
        ("reproduce", job_run(job(status="queued", leased=None), PROFILE, NOW)),
    ]
    assert run_summary(runs) == {
        "seconds": 2500,
        "running": True,
        "stages": [
            {"stage": "screen", "seconds": 700, "running": False},
            {"stage": "full", "seconds": 1800, "running": True},
        ],
    }
    assert run_summary([]) is None
