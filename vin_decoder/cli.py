"""Command line interface: ``vin-decode decode | build-db | verify``."""

from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from pathlib import Path

from . import __version__
from .build_db import build_database
from .decoder import DecodeResult, VinDecoder

#: Leading columns of every output file -- the ones the V1 Excel form used, plus error details.
SUMMARY_COLUMNS = [
    "Model Year", "Make", "Model", "Body Class", "Electrification Level", "Fuel Type - Primary", "Vehicle Type",
]
ERROR_COLUMNS = ["Flag", "Error Code", "Error Text", "Suggested VIN"]

#: Error codes that mean "do not trust / nothing decoded" (see README, "The Flag column").
FLAG_CODES = frozenset({4, 5, 6, 7, 8, 11, 400})

_VIN_HEADER = re.compile(r"(^|[^a-z])vins?([^a-z]|$)", re.IGNORECASE)


def flag_for(result: DecodeResult, strict: bool = False) -> str:
    """``"error"`` when the row needs a human look, else ``""``."""
    codes = set(result.error_codes)
    if not result.vin or not codes:
        return "error"
    if strict:
        return "" if result.is_clean else "error"
    return "error" if codes & FLAG_CODES else ""


def _column_index(spec: str, header: list[str] | None, what: str) -> int:
    if spec.isdigit():
        return int(spec) - 1
    if header:
        for i, name in enumerate(header):
            if name.strip().lower() == spec.strip().lower():
                return i
    raise SystemExit(f"Error: {what} column {spec!r} not found. Columns in the file: {header or '(no header row)'}")


def read_rows(path: Path, vin_column: str | None, year_column: str | None):
    """Read the input file.  Returns (header or None, rows, vin index, year index or None).

    Accepts a plain list of VINs (one per line) or a CSV/TSV with any number of
    columns.  A first row is treated as a header when one of its cells is "VIN"
    (or contains the word), or when a column is requested by name.
    """
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        sample = f.read(8192)
        f.seek(0)
        delimiter = ","
        first_line = sample.splitlines()[0] if sample else ""
        for candidate in (",", "\t", ";", "|"):
            if candidate in first_line:
                delimiter = candidate
                break
        rows = [row for row in csv.reader(f, delimiter=delimiter)]
    header = None
    if rows:
        by_name = any(spec and not spec.isdigit() for spec in (vin_column, year_column))
        if by_name or any(_VIN_HEADER.search(cell) for cell in rows[0]):
            header, rows = rows[0], rows[1:]
    if vin_column:
        vin_index = _column_index(vin_column, header, "VIN")
    elif header:
        vin_index = next((i for i, c in enumerate(header) if _VIN_HEADER.search(c)), 0)
    else:
        vin_index = 0
    year_index = _column_index(year_column, header, "Year") if year_column else None
    return header, rows, vin_index, year_index


def _parse_year(text: str) -> int | None:
    text = (text or "").strip()
    if text.endswith(".0"):
        text = text[:-2]
    return int(text) if text.isdigit() and 1900 <= int(text) <= 2100 else None


def cmd_decode(args) -> int:
    try:
        decoder = VinDecoder(args.db)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    with decoder:
        if args.vin:
            result = decoder.decode(args.vin, args.year)
            width = max((len(k) for k in result.results), default=0)
            print(f"{'VIN'.ljust(width)}  {result.vin}")
            for name, value in result.results.items():
                print(f"{name.ljust(width)}  {value}")
            return 0

        if not args.input or not args.output:
            print("Error: give an input file and an output file, or use --vin.", file=sys.stderr)
            return 2
        input_path = Path(args.input)
        if not input_path.exists():
            print(f"Error: input file not found: {input_path}", file=sys.stderr)
            return 1
        header, rows, vin_index, year_index = read_rows(input_path, args.column, args.year_column)
        if not rows:
            print("Error: the input file has no rows.", file=sys.stderr)
            return 1

        detail = [] if args.summary else [
            v for v in decoder.variables if v not in SUMMARY_COLUMNS and v not in ERROR_COLUMNS
        ]
        out_header = ["VIN"] + SUMMARY_COLUMNS + ERROR_COLUMNS + detail
        kept = []
        if args.keep_input:
            n = max(len(r) for r in rows)
            kept = (header + [f"Input {i + 1}" for i in range(len(header), n)]) if header else [
                f"Input {i + 1}" for i in range(n)
            ]

        print(f"Decoding {len(rows):,} rows from {input_path.name} ...", file=sys.stderr)
        started = time.time()
        flagged = 0
        with open(args.output, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(kept + out_header)
            for n, row in enumerate(rows, start=1):
                raw = row[vin_index].strip() if vin_index < len(row) else ""
                year = args.year
                if year_index is not None and year_index < len(row):
                    year = _parse_year(row[year_index]) or year
                if raw:
                    result = decoder.decode(raw, year)
                else:
                    result = DecodeResult(vin="", error_text="No VIN")
                flag = flag_for(result, args.strict)
                error_text = result.error_text
                if len(raw) > 17:  # the decoder only reads the first 17 characters
                    flag = "error"
                    error_text = f"Input is {len(raw)} characters long; only the first 17 were decoded. {error_text}"
                flagged += flag == "error"
                values = dict(result.results)
                values.update({"Flag": flag, "Error Code": result.error_code, "Error Text": error_text})
                out = [raw] + [values.get(c, "") for c in out_header[1:]]
                if kept:
                    out = (row + [""] * len(kept))[: len(kept)] + out
                writer.writerow(out)
                if n % 5000 == 0:
                    print(f"  {n:,} / {len(rows):,}", file=sys.stderr)
        elapsed = time.time() - started
        print(
            f"Done: {len(rows):,} rows in {elapsed:.1f}s ({len(rows) / max(elapsed, 1e-9):,.0f} VINs/sec); "
            f"{flagged:,} flagged 'error'. Output: {args.output}",
            file=sys.stderr,
        )
    return 0


def cmd_build_db(args) -> int:
    try:
        build_database(args.dump, args.db)
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_verify(args) -> int:
    from .verify import run

    return run(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vin-decode", description="Offline VIN decoder using NHTSA's vPIC database."
    )
    parser.add_argument("--version", action="version", version=f"vin-decode {__version__}")
    sub = parser.add_subparsers(dest="command")

    d = sub.add_parser("decode", help="decode a file of VINs (or one VIN) to CSV")
    d.add_argument("input", nargs="?", help="text file with one VIN per line, or a CSV/TSV with a VIN column")
    d.add_argument("output", nargs="?", help="CSV file to write (one row per input row, same order)")
    d.add_argument("--vin", help="decode this single VIN and print the result")
    d.add_argument("--db", default="vpic.db", help="SQLite database built by build-db (default: vpic.db)")
    d.add_argument("--column", help="VIN column: header name or number (default: the column named VIN, else 1)")
    d.add_argument("--year-column", help="column holding the model year, if the file has one (name or number)")
    d.add_argument("--year", type=int, help="model year to assume for every VIN")
    d.add_argument("--summary", action="store_true", help="write only the summary columns (year, make, model, ...)")
    d.add_argument("--keep-input", action="store_true", help="copy the input file's columns in front of the results")
    d.add_argument("--strict", action="store_true", help="flag every VIN that NHTSA does not report as a clean decode")
    d.set_defaults(func=cmd_decode)

    b = sub.add_parser("build-db", help="build vpic.db from NHTSA's vPIC download")
    b.add_argument("dump", help="vPICList_lite_YYYY_MM.plain.zip (or the .sql inside it)")
    b.add_argument("db", nargs="?", default="vpic.db", help="database file to create (default: vpic.db)")
    b.set_defaults(func=cmd_build_db)

    v = sub.add_parser("verify", help="compare this decoder with NHTSA's online API")
    v.add_argument("input", nargs="?", help="file of VINs to check (default: a built-in sample)")
    v.add_argument("--db", default="vpic.db")
    v.add_argument("--limit", type=int, default=50, help="maximum number of VINs to send to the API (default 50)")
    v.add_argument("--show", type=int, default=15, help="how many differing fields to list")
    v.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
