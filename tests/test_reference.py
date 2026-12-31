"""Regression test against answers recorded from NHTSA's online vPIC API.

``tests/data/nhtsa_api_reference.json.gz`` holds the API's answer for 446 VINs
(valid, mistyped, truncated, ...) fetched on the date in the file.  The local
database is a monthly snapshot, so a handful of differences with the live API
are normal; the thresholds below leave room for that drift while still
catching any real regression in the decode logic.
"""

import gzip
import json
from pathlib import Path

import pytest

from vin_decoder.verify import compare

REFERENCE = Path(__file__).parent / "data" / "nhtsa_api_reference.json.gz"


@pytest.fixture(scope="module")
def comparisons(decoder):
    with gzip.open(REFERENCE, "rt", encoding="utf-8") as f:
        reference = json.load(f)
    return {
        entry["vin"]: dict(compare(decoder.decode(entry["vin"]).results, entry["api"]), kind=entry["kind"])
        for entry in reference["vins"]
    }


def _rate(comparisons, field):
    return sum(c[field] for c in comparisons.values()) / len(comparisons)


def test_key_fields_match_nhtsa(comparisons):
    assert _rate(comparisons, "key_fields_match") >= 0.97


def test_error_codes_match_nhtsa(comparisons):
    assert _rate(comparisons, "error_code_match") >= 0.97


def test_overall_field_match_rate(comparisons):
    fields = sum(c["fields"] for c in comparisons.values())
    differing = sum(len(c["differing"]) for c in comparisons.values())
    assert 1 - differing / fields >= 0.98


@pytest.mark.parametrize("kind", ["mut1", "mut2", "badcd", "short", "illegal", "exception"])
def test_problem_vins_are_diagnosed_like_nhtsa(comparisons, kind):
    subset = [c for c in comparisons.values() if c["kind"] == kind]
    assert subset
    assert sum(c["error_code_match"] for c in subset) / len(subset) >= 0.9
