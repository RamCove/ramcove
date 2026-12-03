"""A reading with no passing rate is shown as a bound: below the lowest rate it was tried at."""

from ramcove_api.services.public import below_bound

STEP = 30_000  # 3% grid


def test_every_run_missed_gives_the_lowest_rate_tried():
    # tried at the champion's score (k=0) and one step below (k=-1); both missed
    reading = {"challenger_milli_rps": 0, "champion_milli_rps": 394, "trace": [[0, False], [-1, False]]}
    milli, gain_ppm = below_bound(reading, STEP)
    assert milli == 383  # 0.394 / 1.03 = 0.3825 req/s
    assert gain_ppm == round((1 / 1.03 - 1) * 1e6)  # about -2.9%


def test_a_measured_reading_or_one_without_runs_has_no_bound():
    assert (
        below_bound({"challenger_milli_rps": 406, "champion_milli_rps": 394, "trace": [[0, True]]}, STEP)
        is None
    )
    assert below_bound({"challenger_milli_rps": 0, "champion_milli_rps": 394, "trace": []}, STEP) is None
    assert (
        below_bound({"challenger_milli_rps": 0, "champion_milli_rps": 0, "trace": [[0, False]]}, STEP) is None
    )
    assert below_bound(None, STEP) is None


def test_the_bound_follows_the_deepest_step_tried():
    reading = {
        "challenger_milli_rps": 0,
        "champion_milli_rps": 1000,
        "trace": [[0, False], [-1, False], [-2, False]],
    }
    milli, gain_ppm = below_bound(reading, STEP)
    assert milli == round(1000 / 1.03**2)
    assert gain_ppm == round((1.03**-2 - 1) * 1e6)
