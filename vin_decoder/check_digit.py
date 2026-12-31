"""VIN check digit (position 9) -- port of vPIC fVINCheckDigit / fVINCheckDigit2."""

from __future__ import annotations

TRANSLITERATION = {
    **{str(d): d for d in range(10)},
    "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7, "H": 8,
    "J": 1, "K": 2, "L": 3, "M": 4, "N": 5, "P": 7, "R": 9,
    "S": 2, "T": 3, "U": 4, "V": 5, "W": 6, "X": 7, "Y": 8, "Z": 9,
}
WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)

VIN_CHARS = frozenset("ABCDEFGHJKLMNPRSTUVWXYZ0123456789")
YEAR_CHARS = frozenset("ABCDEFGHJKLMNPRSTVWXY123456789")
DIGITS = frozenset("0123456789")

#: Returned when the VIN contains a character that is illegal for its position,
#: so no check digit can be calculated (same sentinel NHTSA uses).
INVALID = "?"


def _check_digit(vin: str, numeric_from: int) -> str:
    if len(vin) != 17:
        return ""
    vin = vin.upper()
    small_mfr = vin[2] == "9"
    total = 0
    for i, ch in enumerate(vin, start=1):
        if i == 10:
            allowed = YEAR_CHARS
        elif i >= 15 or (not small_mfr and numeric_from <= i <= 14):
            allowed = DIGITS
        else:
            allowed = VIN_CHARS
        if ch not in allowed:
            return INVALID
        total += TRANSLITERATION[ch] * WEIGHTS[i - 1]
    remainder = total % 11
    return "X" if remainder == 10 else str(remainder)


def compute_check_digit(vin: str, is_car_mpv_lt: bool = False) -> str:
    """Check digit as the decoder calculates it (vPIC ``fVINCheckDigit2``).

    Passenger cars, MPVs and light trucks must have digits in positions 13-17;
    other vehicle types only in 14-17; small manufacturers (3rd character
    ``9``) only in 15-17.  Returns ``"?"`` if a character is illegal.
    """
    return _check_digit(vin, 13 if is_car_mpv_lt else 14)


def compute_check_digit_strict(vin: str) -> str:
    """vPIC ``fVINCheckDigit``: always requires digits in positions 13-17."""
    return _check_digit(vin, 13)


def is_valid_check_digit(vin: str, is_car_mpv_lt: bool = False) -> bool:
    return len(vin) == 17 and vin[8].upper() == compute_check_digit(vin, is_car_mpv_lt)
