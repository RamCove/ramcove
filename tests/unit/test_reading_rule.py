"""Reading rules are versioned in the profile: a profile without a reading section reads with rule 1.0 and keeps
its exact JSON and rule hash; rule 2.0 (paired traffic) is a separate profile version with its own hash."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from ramcove_protocol.canonical import record_hash
from ramcove_protocol.rules import ProfileVersion, ReadingRule

from tests.conftest import ROOT


def raw(version: str = "1.2.0") -> dict:
    return json.loads((ROOT / f"config/profiles/ramcove-p1@{version}.json").read_text())


def test_a_profile_without_a_reading_section_is_rule_1_with_its_old_hash_and_json():
    body = raw()
    p = ProfileVersion.model_validate(body)
    assert p.reading is None and p.reading_rule == "1.0"
    assert "reading" not in p.body()
    # the hash is the one computed before reading rules existed: over the published body, nothing added
    assert p.rule_hash() == record_hash(
        p.model_dump(mode="json", by_alias=True, exclude={"reading", "checks"})
    )
    assert p.rule_hash().startswith("f833431dbc7b")  # the hash Profile 1.2.0 was published with
    assert ProfileVersion.model_validate(p.body()) == p


def test_rule_2_is_its_own_profile_version_with_its_own_hash():
    one = ProfileVersion.model_validate(raw())
    two = ProfileVersion.model_validate({**raw(), "reading": {"version": "2.0"}})
    assert two.reading_rule == "2.0" and two.reading == ReadingRule(version="2.0", schedules=3, load_steps=2)
    assert two.body()["reading"] == {"version": "2.0", "schedules": 3, "load_steps": 2}
    assert two.rule_hash() != one.rule_hash()


@pytest.mark.parametrize(
    "reading", [{"version": "1.0"}, {"version": "2.0", "schedules": 0}, {"version": "2.0", "extra": 1}]
)
def test_a_malformed_reading_rule_is_refused(reading):
    with pytest.raises(ValidationError):
        ProfileVersion.model_validate({**raw(), "reading": reading})


def test_profile_1_3_0_is_1_2_0_with_reading_rule_2():
    one, two = raw("1.2.0"), raw("1.3.0")
    assert {k: v for k, v in two.items() if k not in ("version", "reading")} == {
        k: v for k, v in one.items() if k != "version"
    }
    p = ProfileVersion.model_validate(two)
    assert p.version == "1.3.0" and p.reading_rule == "2.0" and p.reading == ReadingRule()
