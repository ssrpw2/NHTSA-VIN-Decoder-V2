#!/usr/bin/env python3
"""Compare with NHTSA's online API:  python verify_against_api.py [vins.txt]   (see README)."""
import sys

from vin_decoder.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["verify"] + sys.argv[1:]))
