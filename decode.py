#!/usr/bin/env python3
"""Decode VINs:  python decode.py vins.csv results.csv   (see README, or --help)."""
import sys

from vin_decoder.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["decode"] + sys.argv[1:]))
