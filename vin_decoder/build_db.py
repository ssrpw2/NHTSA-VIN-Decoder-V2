"""Build the SQLite database the decoder uses from NHTSA's vPIC download.

Input is the "plain" PostgreSQL dump from https://vpic.nhtsa.dot.gov/downloads/
(``vPICList_lite_YYYY_MM.plain.zip``, or the ``.sql`` file inside it).

The dump is read as a stream, so memory use stays small.  Every table in the
dump is copied; nothing is hard-coded, so tables NHTSA adds in future releases
come along automatically.
"""

from __future__ import annotations

import io
import os
import re
import sqlite3
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

SCHEMA_VERSION = "2"

_INTEGER_TYPES = ("integer", "int", "smallint", "bigint", "serial", "bigserial")
_REAL_TYPES = ("real", "double precision", "numeric", "decimal")
_COPY_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "\\": "\\"}
_COPY_ESCAPE_RE = re.compile(r"\\(.)")

# Indexes the decoder's queries rely on: (table, columns-or-expression).
_INDEXES = [
    ("wmi", "wmi"),
    ("wmi_vinschema", "wmiid"),
    ("wmi_make", "wmiid"),
    ("wmi_make", "makeid"),
    ("pattern", "vinschemaid"),
    ("make_model", "modelid"),
    ("enginemodel", "lower(trim(name))"),
    ("enginemodelpattern", "enginemodelid"),
    ("vehiclespecschema", "vehicletypeid, makeid"),
    ("vehiclespecschema_model", "vehiclespecschemaid, modelid"),
    ("vehiclespecschema_year", "vehiclespecschemaid, year"),
    ("vspecschemapattern", "schemaid"),
    ("vehiclespecpattern", "vspecschemapatternid"),
    ("defaultvalue", "vehicletypeid"),
    ("wmiyearvalidchars", "wmi, year"),
    ("vinexception", "vin"),
]
# Tables the decoder cannot work without; a dump lacking them is not a vPIC dump.
_REQUIRED = {"wmi", "wmi_vinschema", "vinschema", "pattern", "element", "errorcode", "make", "model"}


def _sqlite_type(pg_type: str) -> tuple[str, bool]:
    """Map a PostgreSQL column type to (SQLite type, is_boolean)."""
    t = pg_type.strip().lower()
    if t.startswith("boolean"):
        return "INTEGER", True
    if t.startswith(_INTEGER_TYPES):
        return "INTEGER", False
    if t.startswith(_REAL_TYPES):
        return "REAL", False
    return "TEXT", False


def _unescape(value: str) -> str:
    if "\\" not in value:
        return value
    return _COPY_ESCAPE_RE.sub(lambda m: _COPY_ESCAPES.get(m.group(1), m.group(1)), value)


def _open_dump(path: Path) -> tuple[Iterator[str], str, Callable[[], None]]:
    """Return (line iterator, source name, close function) for a .sql file or the NHTSA .zip."""
    if zipfile.is_zipfile(path):
        archive = zipfile.ZipFile(path)
        members = [n for n in archive.namelist() if n.lower().endswith(".sql")]
        if len(members) != 1:
            archive.close()
            raise ValueError(f"{path.name}: expected exactly one .sql file inside the zip, found {len(members)}")
        raw = archive.open(members[0])
        stream = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n")

        def close():
            stream.close()
            archive.close()

        return iter(stream), members[0], close
    stream = open(path, encoding="utf-8", errors="replace", newline="\n")
    return iter(stream), path.name, stream.close


def _parse_lookup_function(lines: Iterable[str]) -> dict[int, str]:
    """Extract element id -> lookup table from NHTSA's ``fElementAttributeValue`` function."""
    body = " ".join(lines)
    return {
        int(element_id): table.lower()
        for element_id, table in re.findall(
            r"WHEN\s+(\d+)\s+THEN\s+select\s+name\s+from\s+vpic\.(\w+)", body, flags=re.IGNORECASE
        )
    }


def build_database(dump_path: str | Path, db_path: str | Path = "vpic.db",
                   log: Callable[[str], None] = print) -> Path:
    """Convert a vPIC plain-text dump (``.sql`` or ``.zip``) into ``db_path``."""
    dump_path, db_path = Path(dump_path), Path(db_path)
    if not dump_path.exists():
        raise FileNotFoundError(f"vPIC dump not found: {dump_path}")
    if dump_path.suffix.lower() == ".bak" or dump_path.name.lower().endswith(".bak.zip"):
        raise ValueError(
            "This is the SQL Server backup. Download the 'plain' PostgreSQL file instead "
            "(vPICList_lite_YYYY_MM.plain.zip) from https://vpic.nhtsa.dot.gov/downloads/"
        )

    started = time.time()
    tmp_path = db_path.with_name(db_path.name + ".building")
    if tmp_path.exists():
        tmp_path.unlink()
    lines, source_name, close = _open_dump(dump_path)
    conn = sqlite3.connect(tmp_path)
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        tables: dict[str, dict[str, bool]] = {}  # table -> {column: is_boolean}
        lookup_lines: list[str] = []
        total_rows = 0
        log(f"Reading {source_name} ...")

        for line in lines:
            if line.startswith("CREATE TABLE vpic."):
                name = re.match(r"CREATE TABLE vpic\.\"?(\w+)\"?", line).group(1).lower()
                columns: dict[str, bool] = {}
                defs = []
                for line in lines:
                    text = line.strip()
                    if text.startswith(")"):
                        break
                    m = re.match(r'"?(\w+)"?\s+(.+)', text)
                    if not m or "GENERATED ALWAYS AS" in text.upper() or m.group(1).upper() == "CONSTRAINT":
                        continue
                    sqlite_type, is_bool = _sqlite_type(m.group(2))
                    columns[m.group(1).lower()] = is_bool
                    defs.append(f'"{m.group(1).lower()}" {sqlite_type}')
                conn.execute(f'CREATE TABLE "{name}" ({", ".join(defs)})')
                tables[name] = columns

            elif line.startswith("COPY vpic."):
                m = re.match(r"COPY vpic\.\"?(\w+)\"?\s*\(([^)]*)\)", line)
                name = m.group(1).lower()
                copy_columns = [c.strip().strip('"').lower() for c in m.group(2).split(",")]
                known = tables.get(name, {})
                keep = [(i, c, known[c]) for i, c in enumerate(copy_columns) if c in known]
                sql = 'INSERT INTO "{}" ({}) VALUES ({})'.format(
                    name, ", ".join(f'"{c}"' for _, c, _ in keep), ", ".join("?" * len(keep))
                )

                def rows():
                    for data in lines:
                        data = data.rstrip("\n")
                        if data == "\\.":
                            return
                        fields = data.split("\t")
                        out = []
                        for i, _, is_bool in keep:
                            v = fields[i] if i < len(fields) else "\\N"
                            if v == "\\N":
                                out.append(None)
                            elif is_bool:
                                out.append(1 if v == "t" else 0)
                            else:
                                out.append(_unescape(v))
                        yield out

                if keep:
                    before = conn.total_changes
                    conn.executemany(sql, rows())
                    count = conn.total_changes - before
                    total_rows += count
                    if count >= 100_000:
                        log(f"  {name}: {count:,} rows")
                else:
                    for _ in rows():
                        pass

            elif line.startswith("CREATE FUNCTION vpic.felementattributevalue"):
                for line in lines:
                    lookup_lines.append(line)
                    if line.startswith("$$;") or line.startswith("$_$;"):
                        break

        missing = _REQUIRED - set(tables)
        if missing:
            raise ValueError(
                f"{source_name} does not look like a vPIC plain-text dump (missing tables: {sorted(missing)})"
            )

        lookups = {e: t for e, t in _parse_lookup_function(lookup_lines).items() if t in tables}
        conn.execute("CREATE TABLE element_lookup (elementid INTEGER PRIMARY KEY, tablename TEXT)")
        if not lookups:  # older dumps without the function: fall back to the element table's own column
            lookups = {
                r[0]: r[1] for r in conn.execute("SELECT id, lower(lookuptable) FROM element WHERE lookuptable IS NOT NULL")
                if r[1] in tables
            }
        conn.executemany("INSERT INTO element_lookup VALUES (?, ?)", sorted(lookups.items()))

        log("Creating indexes ...")
        for table, columns in tables.items():
            if "id" in columns and table != "wmiyearvalidchars":
                conn.execute(f'CREATE INDEX "ix_{table}_id" ON "{table}" (id)')
        for n, (table, expr) in enumerate(_INDEXES):
            if table in tables:
                conn.execute(f'CREATE INDEX "ix_{table}_{n}" ON "{table}" ({expr})')

        release = re.search(r"(\d{4})_(\d{2})", source_name)
        conn.execute("CREATE TABLE vpic_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany(
            "INSERT INTO vpic_meta VALUES (?, ?)",
            [
                ("source_file", source_name),
                ("vpic_release", f"{release.group(1)}-{release.group(2)}" if release else ""),
                ("built_utc", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
                ("schema_version", SCHEMA_VERSION),
            ],
        )
        conn.commit()
        conn.execute("ANALYZE")
        conn.commit()
    except BaseException:
        conn.close()
        close()
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    conn.close()
    close()
    os.replace(tmp_path, db_path)
    size_mb = db_path.stat().st_size / 1e6
    log(f"Done: {len(tables)} tables, {total_rows:,} rows -> {db_path} ({size_mb:.0f} MB, {time.time() - started:.0f}s)")
    return db_path


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not 1 <= len(argv) <= 2 or argv[0] in ("-h", "--help"):
        print("Usage: python convert_db.py <vPICList_lite_YYYY_MM.plain.zip or .sql> [vpic.db]")
        return 2
    try:
        build_database(argv[0], argv[1] if len(argv) > 1 else "vpic.db")
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
