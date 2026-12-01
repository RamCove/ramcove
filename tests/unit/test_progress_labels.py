"""How a running calibration reads on the dashboard: the numbers come from the worker, the words from here."""

from __future__ import annotations

from ramcove_api.services.public import progress_label


def test_calibration_progress_reads_run_by_run():
    start = {"step": "champion_score", "rate_milli_rps": 500}
    assert progress_label(start) == "Measuring the champion's fixed score, from 0.500 req/s"
    confirm = {"step": "champion_score", "run": 7, "rate_milli_rps": 620, "confirm": True, "window_s": 1200}
    assert progress_label(confirm) == (
        "Measuring the champion's fixed score: run 7 at 0.620 req/s (20-minute confirmation window)"
    )
    tight = {"step": "champion_tight_score", "run": 2, "rate_milli_rps": 400, "window_s": 480}
    assert progress_label(tight) == (
        "Measuring the champion's score at the tighter cache budget: run 2 at 0.400 req/s (8-minute reading window)"
    )
