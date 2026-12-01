"""A worker busy for hours still reads as online, and a result that took hours is not lost to a short outage.

No API or GPU: the client is a fake that records or fails posts.
"""

from __future__ import annotations

import httpx
import pytest
from ramcove_worker import main


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://api/v1/worker/jobs/j/complete")
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(code, request=request))


class Client:
    def __init__(self, failures: list[Exception] | None = None) -> None:
        self.failures, self.posts = list(failures or []), []

    def post(self, path: str, body: dict) -> dict:
        self.posts.append((path, body))
        if self.failures:
            raise self.failures.pop(0)
        return {"ok": True}


def test_a_result_is_retried_while_the_api_restarts(monkeypatch):
    monkeypatch.setattr(main.time, "sleep", lambda _s: None)
    down = httpx.ConnectError("connection refused")
    c = Client([down, _status_error(502), down])
    assert main.deliver(c, "/v1/worker/jobs/j/complete", {"result": {}}) == {"ok": True}
    assert len(c.posts) == 4


def test_a_refused_result_is_not_retried(monkeypatch):
    monkeypatch.setattr(main.time, "sleep", lambda _s: None)
    c = Client([_status_error(409)])  # e.g. this worker no longer holds the lease
    with pytest.raises(httpx.HTTPStatusError):
        main.deliver(c, "/v1/worker/jobs/j/complete", {"result": {}})
    assert len(c.posts) == 1


def test_delivery_gives_up_after_its_attempts(monkeypatch):
    monkeypatch.setattr(main.time, "sleep", lambda _s: None)
    c = Client([httpx.ConnectError("down")] * 3)
    with pytest.raises(httpx.TransportError):
        main.deliver(c, "/p", {}, attempts=3)
    assert len(c.posts) == 3


def test_the_heartbeat_repeats_the_readiness_until_stopped():
    c = Client([httpx.ConnectError("down")])  # a lost beat is ignored, the next one goes out
    readiness = {"safe_and_ready": True, "checks": []}
    beat = main.Heartbeat(c, readiness, every_s=0.01)
    beat.start()
    for _ in range(200):
        if len(c.posts) >= 3:
            break
        beat._done.wait(0.01)
    beat.stop()
    beat.join(timeout=2)
    assert not beat.is_alive() and len(c.posts) >= 3
    assert all(p == ("/v1/worker/heartbeat", {"readiness": readiness}) for p in c.posts)


def test_a_steps_first_run_is_not_thinned_out_with_its_start():
    """A calibration reports its step and, moments later, run 1. Both must reach the dashboard; only a repeat
    of the same counter within a second is dropped."""
    c = Client()
    report = main.progress_reporter(c, "j", pace_s=0)
    report({"step": "champion_score", "rate_milli_rps": 500})
    report({"step": "champion_score", "run": 1, "rate_milli_rps": 500})
    report({"step": "champion_score", "run": 1, "rate_milli_rps": 500})  # the same run again: dropped
    report({"step": "champion_score", "run": 6, "confirm": True, "confirm_index": 1})
    report({"step": "champion_score", "run": 7, "confirm": True, "confirm_index": 2})
    sent = [body["event"] for _, body in c.posts]
    assert [e.get("run") for e in sent] == [None, 1, 6, 7]
