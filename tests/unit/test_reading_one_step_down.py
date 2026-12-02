"""A challenger that fails its first run at the champion's own score gets one more run 3% lower, so a
challenger close to the champion has a measured score; one that fails that too is "below the champion"."""

import math

from ramcove_evaluator.capacity import grid_rate, reading_capacity
from ramcove_evaluator.pipeline import READING_DOWN_STEPS
from ramcove_protocol.scoring import Reading, replacement_decision

BASE = 0.394


def runs_passing_at_or_below(edge_k: int, rule):
    """A fake challenger: every run at or below grid step edge_k passes."""
    asked = []

    def run(rate, label):
        k = round(math.log(rate / BASE) / math.log(1 + rule.grid_step_ppm / 1e6))
        asked.append(k)
        return k <= edge_k

    return run, asked


def test_one_step_down_is_about_eight_minutes(profile):
    assert READING_DOWN_STEPS == 1  # one more 8-minute run, the user's limit is about 10 minutes


def test_a_challenger_just_below_the_champion_gets_a_measured_score(profile):
    rule = profile.replacement
    run, asked = runs_passing_at_or_below(-1, rule)
    cap = reading_capacity(BASE, rule, run, down_steps=1)
    assert asked == [0, -1]
    assert cap.flag == "below_champion_measured" and cap.index == -1
    assert abs(cap.capacity_rps - grid_rate(BASE, -1, rule)) < 1e-12
    gain = Reading("c", 0, int(cap.capacity_rps * 1000), int(BASE * 1000), "w").gain_ppm()
    d = replacement_decision([Reading("c", 0, int(cap.capacity_rps * 1000), int(BASE * 1000), "w")], rule, 0)
    assert gain < 0 and d.outcome == "lose" and d.reasons[0].startswith("gain -") and "margin" in d.reasons[0]


def test_further_below_is_still_below_the_champion_after_one_extra_run(profile):
    rule = profile.replacement
    run, asked = runs_passing_at_or_below(-5, rule)
    cap = reading_capacity(BASE, rule, run, down_steps=1)
    assert asked == [0, -1] and cap.flag == "below_champion" and cap.capacity_rps == 0


def test_without_the_step_down_a_failed_first_run_ends_the_reading(profile):
    rule = profile.replacement
    run, asked = runs_passing_at_or_below(-1, rule)
    assert reading_capacity(BASE, rule, run).flag == "below_champion" and asked == [0]


def test_passing_challengers_are_unchanged(profile):
    rule = profile.replacement
    run, asked = runs_passing_at_or_below(2, rule)
    cap = reading_capacity(BASE, rule, run, down_steps=1)
    assert asked == [0, 1, 2, 3] and cap.index == 2 and cap.flag == "ok"
