"""A result that did not win can be held, then made final, or turned into a held winner."""

import pytest
from ramcove_protocol.state import ACTIVE, TERMINAL, S, TransitionError, next_state


def test_a_held_result_is_active_until_it_is_released():
    assert S.RESULT_HELD in ACTIVE and S.RESULT_HELD not in TERMINAL
    assert next_state(S.EVALUATING, "eval_lose_hold") == S.RESULT_HELD
    assert next_state(S.RESULT_HELD, "result_release") == S.NOT_PROMOTED


def test_a_held_result_can_become_a_held_winner():
    assert next_state(S.RESULT_HELD, "result_to_review") == S.IN_REVIEW


def test_a_held_result_can_be_withdrawn_or_requeued_but_not_promoted_directly():
    assert next_state(S.RESULT_HELD, "withdraw") == S.WITHDRAWN
    assert next_state(S.RESULT_HELD, "requeue") == S.EVAL_QUEUED
    with pytest.raises(TransitionError):
        next_state(S.RESULT_HELD, "promote")
