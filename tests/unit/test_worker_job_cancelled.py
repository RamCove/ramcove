"""A worker stops a job the API cancelled (a calibration of a champion that was rolled back) at its next
progress report; any other failed report is only logged, because progress is display only."""

from __future__ import annotations

import httpx
import pytest
from ramcove_worker.main import JobCancelled, progress_reporter


class _Client:
    def __init__(self, status: int | None) -> None:
        self.status = status

    def post(self, path: str, body: dict) -> dict:
        if self.status is None:
            raise httpx.ConnectError("API unreachable")
        req = httpx.Request("POST", "http://api" + path)
        raise httpx.HTTPStatusError("failed", request=req, response=httpx.Response(self.status, request=req))


def test_a_cancelled_job_stops_at_its_next_report():
    report = progress_reporter(_Client(410), "job_1", 0)
    with pytest.raises(JobCancelled):
        report({"step": "champion_score", "run": 1})


@pytest.mark.parametrize("status", [None, 409, 500])
def test_other_failed_reports_are_only_logged(status):
    report = progress_reporter(_Client(status), "job_1", 0)
    report({"step": "champion_score", "run": 1})  # no exception
