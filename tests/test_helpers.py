"""Tests that need no database."""

import pytest

from vin_decoder.check_digit import compute_check_digit, compute_check_digit_strict, is_valid_check_digit
from vin_decoder.decoder import (
    _key_regex, evaluate_conversion, model_year_from_code, valid_chars_in_key, vin_descriptor, vin_keys, vin_wmi,
)


@pytest.mark.parametrize("vin", ["1M8GDM9AXKP042788", "5YJSA1DG9DFP14705", "1HGCM82633A004352", "11111111111111111"])
def test_check_digit_known_good(vin):
    assert compute_check_digit(vin) == vin[8]
    assert is_valid_check_digit(vin)


def test_check_digit_rejects_illegal_characters():
    assert compute_check_digit("1HGCM82633A0O4352") == "?"   # letter O
    assert compute_check_digit("1HGCM8263UA004352") == "?"   # U is not a model-year code
    assert compute_check_digit("1HGCM82633") == ""           # incomplete


def test_check_digit_numeric_serial_rules():
    vin = "1M8GDM9AXKP0A2788"  # letter in position 13
    assert compute_check_digit(vin, is_car_mpv_lt=True) == "?"
    assert compute_check_digit(vin, is_car_mpv_lt=False) != "?"
    assert compute_check_digit_strict(vin) == "?"


def test_wmi():
    assert vin_wmi("5YJSA1DG9DFP14705") == "5YJ"
    assert vin_wmi("1S9455AB3CD123456") == "1S9123"   # small manufacturer: positions 1-3 + 12-14
    assert vin_wmi("1S9455AB") == "1S9"
    assert vin_wmi("5Y") == "5Y"


def test_descriptor_and_keys():
    assert vin_descriptor("5YJSA1DG9DFP14705") == "5YJSA1DG*DF"
    assert vin_descriptor("1S9455AB3CD123456") == "1S9455AB*CD123"
    assert vin_descriptor("5YJSA1") == "5YJSA1***"[:8] + "***"
    assert vin_keys("5YJSA1DG9DFP14705") == "SA1DG|DFP14705"
    assert vin_keys("5YJSA1DG") == "SA1DG"
    assert vin_keys("5YJ") == ""


def test_model_year_codes():
    assert model_year_from_code("A") == 2010
    assert model_year_from_code("H") == 2017
    assert model_year_from_code("J") == 2018
    assert model_year_from_code("P") == 2023
    assert model_year_from_code("Y") == 2030
    assert model_year_from_code("1") == 2031
    assert model_year_from_code("9") == 2039
    for bad in "IOQUZ0":
        assert model_year_from_code(bad) is None


def test_key_matching():
    keys = "SA1DG|DFP14705"
    assert _key_regex("SA1").match(keys)
    assert _key_regex("*A*D").match(keys)
    assert _key_regex("*****|*F").match(keys)
    assert _key_regex("S[A-C]1").match(keys)
    assert not _key_regex("S[B-C]1").match(keys)
    assert not _key_regex("A1D").match(keys)       # prefix match only
    assert not _key_regex("**###").match(keys)      # '#' is literal outside formula matching


def test_valid_chars_in_key():
    assert valid_chars_in_key("A*[BC]") == ((1, "A"), (3, "B"), (3, "C"))
    assert valid_chars_in_key("*****|*[0-1]") == ((6, "|"), (8, "0"), (8, "1"))
    assert len(valid_chars_in_key("**#")) == 10


@pytest.mark.parametrize(
    "formula, x, expected",
    [
        ("#x# * 1000", "3.0", "3000.0"),
        ("#x# * 1000", "6", "6000"),
        ("#x# / 1000.", "1781", "1.781000"),
        ("#x# / 16.387064 ", "1781", "108.683288232"),
        ("#x# / 0.016387064 ", "1.8", "109.84273937051"),
        ("#x# / 0.016387064 ", "6", "366.1424645683"),
        ("#x# * 16.387064 ", "775", "12699.974600"),
        ("#x# * 0.016387064 ", "144", "2.359737216"),
        ("#x# * 1000", "2.0L", "0"),
    ],
)
def test_conversion_matches_nhtsa_formatting(formula, x, expected):
    assert evaluate_conversion(formula, x) == expected


def test_conversion_unknown_formula_shape():
    assert evaluate_conversion("sqrt(#x#)", "4") is None
