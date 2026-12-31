"""Offline VIN decoder built on NHTSA's vPIC database."""

from .build_db import build_database
from .check_digit import compute_check_digit, is_valid_check_digit
from .decoder import DecodeResult, VinDecoder

__version__ = "2.1.0"
__all__ = [
    "DecodeResult",
    "VinDecoder",
    "build_database",
    "compute_check_digit",
    "is_valid_check_digit",
    "__version__",
]
