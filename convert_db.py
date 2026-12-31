#!/usr/bin/env python3
"""Build vpic.db:  python convert_db.py vPICList_lite_YYYY_MM.plain.zip   (see README)."""
import sys

from vin_decoder.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["build-db"] + sys.argv[1:]))
