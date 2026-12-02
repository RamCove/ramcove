"""Which known answers a calibration may reuse: only this bank's, and only a packing of its questions."""

from __future__ import annotations

from ramcove_evaluator.bank import build_bank, pack_outcomes
from ramcove_evaluator.pipeline import reusable_offline


def _bank(profile):
    return build_bank("p:bank:1", "ab" * 32, profile.question_bank)


def test_this_banks_answers_are_reused(profile):
    bank = _bank(profile)
    packed = pack_outcomes(tuple(i % 2 for i in range(len(bank.offline))))
    assert reusable_offline({"bank_id": bank.bank_id, "offline": packed}, bank) == packed


def test_answers_to_another_bank_or_a_short_packing_are_not(profile):
    bank = _bank(profile)
    packed = pack_outcomes(tuple(1 for _ in bank.offline))
    assert reusable_offline({"bank_id": "p:bank:0", "offline": packed}, bank) is None
    assert reusable_offline({"bank_id": bank.bank_id, "offline": pack_outcomes((1, 0, 1))}, bank) is None
    assert reusable_offline({"bank_id": bank.bank_id, "offline": "not base64!"}, bank) is None
    assert reusable_offline(None, bank) is None
