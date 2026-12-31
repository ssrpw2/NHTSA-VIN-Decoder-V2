"""Offline VIN decoder: a port of NHTSA vPIC's ``spVinDecode`` to Python/SQLite.

The structure deliberately mirrors the three stored procedures that ship in
the vPIC standalone database (``spVinDecode``, ``spVinDecode_Core`` and
``spVinDecode_ErrorCode``) so that the two can be read side by side:

``VinDecoder.decode``        <-> ``spVinDecode``            (choose model year, run passes, pick best)
``VinDecoder._core``         <-> ``spVinDecode_Core``       (one decode pass for one model year)
``VinDecoder._error_code``   <-> ``spVinDecode_ErrorCode``  (typo detection / suggested VIN)
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

from .check_digit import INVALID, VIN_CHARS, YEAR_CHARS, compute_check_digit, compute_check_digit_strict

# Element ids used by name in the NHTSA procedure.
E_BODY_CLASS = 5
E_ENGINE_MODEL = 18
E_MAKE = 26
E_MANUFACTURER = 27
E_MODEL = 28
E_MODEL_YEAR = 29
E_VEHICLE_TYPE = 39
E_SUGGESTED_VIN = 142
E_ERROR_CODE = 143
E_POSSIBLE_VALUES = 144
E_ADDITIONAL_ERROR_TEXT = 156
E_MANUFACTURER_ID = 157
E_ERROR_TEXT = 191
E_VEHICLE_DESCRIPTOR = 196

# Elements that may legitimately carry several values for one VIN.
MULTI_VALUE_ELEMENTS = frozenset({114, 121, 129, 150, 154, 155, 169, 186})
# Elements a VIN pattern is never allowed to set directly.
RESERVED_ELEMENTS = frozenset({E_MAKE, E_MANUFACTURER, E_MODEL_YEAR, E_VEHICLE_TYPE})

GLIDER_BODY_CLASS = "64"
OFF_ROAD_BODY_CLASSES = frozenset({"69", "84", "86", "88", "97", "105", "113", "124", "126", "127"})
INCOMPLETE_BODY_CLASSES = frozenset(
    {"62", "63", "64", "65", "67", "70", "71", "72", "74", "75", "76", "77", "78", "107", "112", "116"}
)
INCOMPLETE_VEHICLE_TYPE = "10"
CAR_MPV_VEHICLE_TYPES = (2, 7)
TRUCK_VEHICLE_TYPE = 3
LIGHT_TRUCK_TYPE = 1

PATTERN_SOURCES = ("Pattern", "EngineModelPattern", "Formula Pattern")
QC_SOURCE_PREFIXES = ("pattern", "formula", "enginem", "convers")

OFF_ROAD_NOTE = (
    " NOTE: Disregard if this is an off-road vehicle PIN, as check digit calculation may not be accurate."
)
CHECK_DIGIT_EXCEPTION_NOTE = (
    " NOTE: Check Digit Exception - The check digit was given an exception based on data from the OEM"
    " indicating an error on production."
)
INCOMPLETE_WARNING = (
    " Incomplete Vehicle Warning - Please be advised that the vehicle may have been altered and may not be"
    " an accurate representation of the vehicle in its current condition. "
)
MODEL_YEAR_WARNING = (
    " The Model Year decoded for this VIN may be incorrect. If you know the Model year, please enter it and"
    " decode again to get more accurate information. "
)

GROUP_ORDER = {
    name: rank
    for rank, name in enumerate(
        [
            "", "General", "Exterior / Body", "Exterior / Dimension", "Exterior / Truck",
            "Exterior / Trailer", "Exterior / Wheel tire", "Exterior / Motorcycle", "Exterior / Bus",
            "Interior", "Interior / Seat", "Mechanical / Transmission", "Mechanical / Drivetrain",
            "Mechanical / Brake", "Mechanical / Battery", "Mechanical / Battery / Charger", "Engine",
            "Passive Safety System", "Passive Safety System / Air Bag Location", "Active Safety System",
            "Active Safety System / Maintaining Safe Distance",
            "Active Safety System / Forward Collision Prevention",
            "Active Safety System / Lane and Side Assist", "Active Safety System / Backing Up and Parking",
            "Active Safety System / 911 Notification", "Active Safety System / Lighting Technologies",
            "Internal",
        ]
    )
}

_VALID_CHARS_ORDERED = "ABCDEFGHJKLMNPRSTUVWXYZ0123456789"
_DIGIT_TO_HASH = str.maketrans("0123456789", "##########")


# --------------------------------------------------------------------------
# Pure helpers (no database needed)
# --------------------------------------------------------------------------

def vin_wmi(vin: str) -> str:
    """World Manufacturer Identifier (vPIC ``fVinWMI``).

    Normally positions 1-3.  Small-volume manufacturers have ``9`` in position
    3 and are identified by positions 1-3 plus 12-14.
    """
    wmi = vin[:3]
    if len(wmi) == 3 and wmi[2] == "9" and len(vin) >= 14:
        wmi += vin[11:14]
    return wmi


def vin_descriptor(vin: str) -> str:
    """Vehicle descriptor (vPIC ``fVinDescriptor``): the VIN without check digit and serial."""
    vin = (vin.strip() + "*" * 17)[:17]
    vin = vin[:8] + "*" + vin[9:]
    return (vin[:14] if vin[2] == "9" else vin[:11]).upper()


def vin_keys(vin: str) -> str:
    """The part of the VIN that patterns are matched against: ``pos4-8|pos10-17``."""
    if len(vin) <= 3:
        return ""
    keys = vin[3:8]
    if len(vin) > 9:
        keys += "|" + vin[9:17]
    return keys


def model_year_from_code(code: str) -> int | None:
    """Model year in the 2010-2039 cycle for a position-10 character."""
    if code not in YEAR_CHARS:
        return None
    return 2010 + "ABCDEFGHJKLMNPRSTVWXY123456789".index(code)


@lru_cache(maxsize=None)
def _key_regex(keys: str) -> re.Pattern:
    """Compile a vPIC pattern key (``*`` = any one character, ``[..]`` = character class).

    Keys are matched as a prefix of the VIN keys, like SQL ``LIKE keys + '%'``.
    """
    out = []
    for ch in keys:
        if ch == "*":
            out.append(".")
        elif ch in "[]":
            out.append(ch)
        elif ch in "^-":
            out.append(ch)  # only meaningful inside [...]
        else:
            out.append(re.escape(ch))
    regex = "".join(out).replace("1-A", "1A")  # typo fix carried over from vPIC's own converter
    try:
        return re.compile(regex)
    except re.error:
        return re.compile(r"(?!)")  # malformed key in the data: never matches


def _chars_in_class(pattern: str) -> str:
    """Characters accepted by one ``[...]`` class (vPIC ``fValidCharsInRegEx``)."""
    pattern = pattern.upper()
    if "-" not in pattern and "^" not in pattern:
        return pattern.replace("[", "").replace("]", "")
    try:
        rx = re.compile(pattern)
    except re.error:
        return ""
    return "".join(c for c in _VALID_CHARS_ORDERED if rx.fullmatch(c))


@lru_cache(maxsize=None)
def valid_chars_in_key(keys: str) -> tuple[tuple[int, str], ...]:
    """(key position, character) pairs a pattern key pins down (vPIC ``fValidCharsInKey``).

    Position 1 is VIN position 4.  ``*`` pins nothing; ``#`` pins any digit.
    """
    out: list[tuple[int, str]] = []
    ind = 0
    inside = False
    start = 0
    for i, s in enumerate(keys):
        if s == "[" and not inside:
            inside, start = True, i
            continue
        if not inside:
            ind += 1
            if s == "#":
                out.extend((ind, d) for d in "0123456789")
            elif s != "*":
                out.append((ind, s))
            continue
        if s == "]":
            ind += 1
            out.extend((ind, c) for c in _chars_in_class(keys[start : i + 1]) if c not in "*|")
            inside = False
    return tuple(out)


def _sql_number(text: str) -> tuple[Decimal, int, int, bool] | None:
    """Parse a literal the way SQL Server types it: (value, precision, scale, is_int)."""
    text = text.strip()
    if re.fullmatch(r"\d+", text):
        return Decimal(text), 10, 0, True
    m = re.fullmatch(r"(\d*)\.(\d*)", text)
    if not m or not (m.group(1) or m.group(2)):
        return None
    whole, frac = m.group(1).lstrip("0"), m.group(2)
    return Decimal(text), max(1, len(whole) + len(frac)), len(frac), False


def evaluate_conversion(formula: str, x: str) -> str | None:
    """Evaluate a vPIC unit-conversion formula such as ``#x# / 16.387064``.

    Reproduces SQL Server decimal arithmetic (result scale and truncation), which
    is what gives the NHTSA API values like ``109.84273937051``.  Returns ``"0"``
    when ``x`` is not a number (as NHTSA does) and ``None`` for a formula shape
    this function does not understand.
    """
    m = re.fullmatch(r"\s*#x#\s*([*/])\s*([0-9.]+)\s*", formula)
    if not m:
        return None
    left, right = _sql_number(x), _sql_number(m.group(2))
    if left is None or right is None:
        return "0"
    (a, _p1, s1, int1), (b, p2, s2, int2) = left, right
    try:
        if m.group(1) == "*":
            return str(a * b) if int1 and int2 else f"{a * b:.{s1 + s2}f}"
        if int1 and int2:
            return str(int(a // b))
        scale = max(6, s1 + p2 + 1)
        return str((a / b).quantize(Decimal(1).scaleb(-scale), rounding=ROUND_DOWN))
    except (InvalidOperation, ZeroDivisionError):
        return "0"


# --------------------------------------------------------------------------
# Data classes
# --------------------------------------------------------------------------

class _Item:
    """One decoded fact (a row of NHTSA's ``DecodingItem`` temp table)."""

    __slots__ = ("id", "created", "pattern_id", "keys", "schema_id", "wmi_id", "element",
                 "attr", "value", "source", "priority", "to_be_qced")

    def __init__(self, id, element, attr, value, source, priority, created=None, pattern_id=None,
                 keys=None, schema_id=None, wmi_id=None, to_be_qced=None):
        self.id = id
        self.element = element
        self.attr = attr
        self.value = value
        self.source = source
        self.priority = priority
        self.created = created
        self.pattern_id = pattern_id
        self.keys = keys
        self.schema_id = schema_id
        self.wmi_id = wmi_id
        self.to_be_qced = to_be_qced


@dataclass
class DecodeResult:
    """Outcome of decoding one VIN.

    ``results`` maps NHTSA variable names (``"Make"``, ``"Model Year"``,
    ``"Electrification Level"``, ...) to values, exactly as the vPIC API names
    them.  Variables NHTSA has no data for are absent.
    """

    vin: str
    results: dict[str, str] = field(default_factory=dict)
    error_code: str = ""
    error_text: str = ""

    def get(self, variable: str, default: str = "") -> str:
        return self.results.get(variable, default)

    @property
    def error_codes(self) -> list[int]:
        return [int(c) for c in self.error_code.split(",") if c.strip().isdigit()]

    @property
    def is_clean(self) -> bool:
        """True when NHTSA reports ``0 - VIN decoded clean``."""
        return 0 in self.error_codes

    @property
    def suggested_vin(self) -> str:
        return self.results.get("Suggested VIN", "")


class _WmiYear:
    """Everything the database knows about one (WMI, model year), loaded once."""

    __slots__ = ("patterns_by_key", "formula_patterns", "all_keys", "schema_count", "_valid_chars")

    def __init__(self):
        self.patterns_by_key: dict[str, list[tuple]] = {}
        self.formula_patterns: list[tuple] = []
        self.all_keys: set[str] = set()
        self.schema_count = 0
        self._valid_chars: dict[int, list[str]] | None = None


# --------------------------------------------------------------------------
# The decoder
# --------------------------------------------------------------------------

class VinDecoder:
    """Decode VINs against a SQLite copy of the vPIC database (see ``build_db``).

    >>> with VinDecoder("vpic.db") as decoder:
    ...     r = decoder.decode("5YJSA1DG9DFP14705")
    ...     r.get("Make"), r.get("Model"), r.get("Model Year")
    ('TESLA', 'Model S', '2013')

    ``today`` fixes the date used for "is this model year plausible" and
    "is this manufacturer public yet" checks, for reproducible results.
    """

    def __init__(self, db_path: str | Path = "vpic.db", today: datetime | None = None):
        path = Path(db_path)
        if not path.exists():
            raise FileNotFoundError(
                f"vPIC database not found at {path}. Build it first with:  vin-decode build-db <dump.sql>"
            )
        self._conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        self._conn.row_factory = sqlite3.Row
        self._today = today or datetime.now()
        self._now = self._today.strftime("%Y-%m-%d %H:%M:%S")
        self._year_limit = self._today.year + 2

        self._elements = {r["id"]: dict(r) for r in self._conn.execute("SELECT * FROM element")}
        self._errors = {r["id"]: dict(r) for r in self._conn.execute("SELECT * FROM errorcode")}
        self._conversions = self._conn.execute(
            "SELECT id, fromelementid, toelementid, formula FROM conversion ORDER BY id"
        ).fetchall()
        self._descriptor_years = {
            r["descriptor"]: r["modelyear"]
            for r in self._conn.execute("SELECT descriptor, modelyear FROM vindescriptor")
        }
        self._check_digit_exceptions = {
            r["vin"] for r in self._conn.execute("SELECT vin FROM vinexception WHERE checkdigit = 1")
        }
        self._lookup_tables = self._load_lookup_tables()
        self._lookup_cache: dict[str, dict[str, str]] = {}
        self._defaults: dict[int, list] = {}
        self._wmi_cache: dict[str, dict | None] = {}
        self._wmi_year_cache: dict[tuple[str, int | None], _WmiYear] = {}
        self._engine_cache: dict[str, list] = {}
        self._model_make_cache: dict[str, list] = {}
        self._wmi_make_cache: dict[str, list] = {}
        self._spec_cache: dict[tuple, list] = {}
        self._cache_exception_wmis = {
            r[0] for r in self._conn.execute("SELECT DISTINCT wmi FROM wmiyearvalidchars_cacheexceptions")
        }

    # -- lifecycle ---------------------------------------------------------

    @property
    def variables(self) -> list[str]:
        """Every variable name the decoder can output, sorted (stable CSV header)."""
        return sorted({
            e["name"] for e in self._elements.values() if e.get("decode") and not e.get("isprivate")
        })

    @property
    def database_info(self) -> dict[str, str]:
        """Which vPIC release the database was built from (empty for databases built by older versions)."""
        try:
            return {r[0]: r[1] for r in self._conn.execute("SELECT key, value FROM vpic_meta")}
        except sqlite3.OperationalError:
            return {}

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "VinDecoder":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- lookups -----------------------------------------------------------

    def _load_lookup_tables(self) -> dict[int, str]:
        tables = {r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "element_lookup" in tables:  # extracted from NHTSA's fElementAttributeValue by build_db
            rows = self._conn.execute("SELECT elementid, tablename FROM element_lookup").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT id, lower(lookuptable) FROM element WHERE lookuptable IS NOT NULL"
            ).fetchall()
        return {r[0]: r[1] for r in rows if r[1] in tables}

    def _attribute_value(self, element_id: int, attribute_id: str | None) -> str | None:
        """Human-readable value of an attribute (vPIC ``fElementAttributeValue``)."""
        table = self._lookup_tables.get(element_id)
        if table is None:
            return attribute_id
        lookup = self._lookup_cache.get(table)
        if lookup is None:
            lookup = {str(r[0]): r[1] for r in self._conn.execute(f'SELECT id, name FROM "{table}"')}
            self._lookup_cache[table] = lookup
        return lookup.get(str(attribute_id))

    def _wmi(self, wmi: str) -> dict | None:
        if wmi not in self._wmi_cache:
            row = self._conn.execute(
                "SELECT w.id, w.vehicletypeid, w.trucktypeid, w.publicavailabilitydate,"
                " coalesce(w.updatedon, w.createdon) AS changed,"
                " t.name AS vehicletype, m.id AS mfrid, m.name AS mfrname"
                " FROM wmi w LEFT JOIN vehicletype t ON t.id = w.vehicletypeid"
                " LEFT JOIN manufacturer m ON m.id = w.manufacturerid WHERE w.wmi = ?",
                (wmi,),
            ).fetchone()
            self._wmi_cache[wmi] = dict(row) if row else None
        return self._wmi_cache[wmi]

    def _wmi_is_public(self, row: dict | None) -> bool:
        return bool(row and row["publicavailabilitydate"] and row["publicavailabilitydate"] <= self._now)

    def _wmi_year(self, wmi: str, year: int | None) -> _WmiYear:
        key = (wmi, year)
        cached = self._wmi_year_cache.get(key)
        if cached is not None:
            return cached
        data = _WmiYear()
        rows = self._conn.execute(
            "SELECT p.id, p.keys, p.elementid, p.attributeid, coalesce(p.updatedon, p.createdon) AS changed,"
            " p.vinschemaid, wvs.wmiid, wvs.yearfrom, vs.tobeqced, e.decode, e.isprivate"
            " FROM wmi w JOIN wmi_vinschema wvs ON wvs.wmiid = w.id"
            " JOIN vinschema vs ON vs.id = wvs.vinschemaid"
            " JOIN pattern p ON p.vinschemaid = vs.id"
            " JOIN element e ON e.id = p.elementid"
            " WHERE w.wmi = ?1 AND (?2 IS NULL OR ?2 BETWEEN wvs.yearfrom AND coalesce(wvs.yearto, 2999))"
            " ORDER BY p.id",
            (wmi, year),
        ).fetchall()
        seen_formula: set[int] = set()
        for r in rows:
            keys = r["keys"] or ""
            data.all_keys.add(keys)
            if r["elementid"] in RESERVED_ELEMENTS:
                continue
            if "#" in keys and r["id"] not in seen_formula:
                seen_formula.add(r["id"])
                data.formula_patterns.append(r)
            if r["decode"] is not None and not r["isprivate"] and not r["tobeqced"]:
                data.patterns_by_key.setdefault(keys.upper(), []).append(r)
        data.schema_count = self._conn.execute(
            "SELECT count(*) FROM wmi w JOIN wmi_vinschema wvs ON wvs.wmiid = w.id"
            " WHERE w.wmi = ?1 AND (?2 IS NULL OR ?2 BETWEEN wvs.yearfrom AND coalesce(wvs.yearto, 2999))",
            (wmi, year),
        ).fetchone()[0]
        self._wmi_year_cache[key] = data
        return data

    def _valid_chars(self, wmi: str, year: int | None, data: _WmiYear) -> dict[int, list[str]]:
        """Characters the manufacturer uses at each VIN position for this WMI and year."""
        if data._valid_chars is None:
            pairs: set[tuple[int, str]] = set()
            if year is not None and wmi not in self._cache_exception_wmis:
                pairs = {
                    (r[0], r[1])
                    for r in self._conn.execute(
                        'SELECT DISTINCT position, "char" FROM wmiyearvalidchars WHERE wmi = ? AND year = ?',
                        (wmi, year),
                    )
                }
            if not pairs and year is not None:
                pairs = {(ind + 3, ch) for keys in data.all_keys for ind, ch in valid_chars_in_key(keys)}
            by_pos: dict[int, list[str]] = {}
            for pos, ch in pairs:
                by_pos.setdefault(pos, []).append(ch)
            for chars in by_pos.values():
                chars.sort(key=lambda c: (c != "_", c))
            data._valid_chars = by_pos
        return data._valid_chars

    # -- spVinDecode -------------------------------------------------------

    def decode(self, vin: str, year: int | None = None) -> DecodeResult:
        """Decode one VIN.  ``year`` is the model year if you already know it.

        Incomplete VINs are decoded as far as possible (error code 6), exactly
        as the NHTSA API does.
        """
        vin = (vin or "").strip().upper()[:17]
        descriptor = vin_descriptor(vin)
        passes: dict[int, tuple[list[_Item], str]] = {}

        descriptor_year = self._descriptor_years.get(descriptor)
        if descriptor_year is not None and 1980 <= descriptor_year <= self._year_limit:
            # NHTSA has pinned the model year for this exact vehicle descriptor.
            mismatch = year is not None and year != descriptor_year
            passes[1] = self._core(vin, descriptor_year, descriptor, True, mismatch)
        else:
            year_guess, other_year, conclusive = self._model_year(vin)
            wmi = vin_wmi(vin)
            if conclusive and year_guess is not None:
                alternative = None
                if 1980 <= year_guess <= self._year_limit - 30:
                    alternative = year_guess + 30
                elif 1980 + 30 <= year_guess <= self._year_limit:
                    alternative = year_guess - 30
                if alternative is not None and (
                    self._wmi_year(wmi, year_guess).schema_count == 0
                    and self._wmi_year(wmi, alternative).schema_count > 0
                ):
                    year_guess = alternative

            run_vin_years = True
            if year is not None and 1980 <= year <= self._year_limit and year not in (year_guess, other_year):
                # The caller's year disagrees with position 10: try the caller's year first.
                passes[2] = self._core(vin, year, str(year), True, True)
                run_vin_years = " 8 " in passes[2][1] and year_guess is not None
            if run_vin_years:
                source = "***X*|Y"
                mismatch = year is not None and year_guess is not None and year != year_guess
                passes[3] = self._core(vin, year_guess, source, conclusive, mismatch)
                if other_year is not None:
                    passes[4] = self._core(vin, other_year, source, conclusive, year != other_year if year else False)

        items = self._best_pass(passes, year)

        # Drop anything that came from a schema NHTSA has not finished reviewing.
        unreviewed = self._unreviewed_schemas({i.schema_id for i in items if i.schema_id is not None})
        items = [
            i for i in items
            if not i.to_be_qced
            and not (i.schema_id in unreviewed and (i.source or "")[:7].lower() in QC_SOURCE_PREFIXES)
        ]
        for item in items:
            if item.value == "XXX":
                item.value = self._attribute_value(item.element, item.attr)
        return self._result(vin, items)

    def decode_batch(self, vins, year: int | None = None) -> list[DecodeResult]:
        return [self.decode(v, year) for v in vins]

    def _model_year(self, vin: str) -> tuple[int | None, int | None, bool]:
        """Model year from position 10 (vPIC ``fVinModelYear2``).

        Position 10 repeats every 30 years.  For cars, MPVs and light trucks
        position 7 settles it (digit = 1980-2009, letter = 2010-2039).  Returns
        ``(year, other_candidate_year, conclusive)``.
        """
        if len(vin) < 10:
            return None, None, True
        year = model_year_from_code(vin[9])
        if year is None:
            return None, None, True
        conclusive = False
        row = self._wmi(vin_wmi(vin))
        car_lt = bool(row) and (
            row["vehicletypeid"] in CAR_MPV_VEHICLE_TYPES
            or (row["vehicletypeid"] == TRUCK_VEHICLE_TYPE and row["trucktypeid"] == LIGHT_TRUCK_TYPE)
        )
        if car_lt and vin[6].isdigit():
            year -= 30
            conclusive = True
        elif car_lt and "A" <= vin[6] <= "Z":
            conclusive = True
        if year > self._year_limit:
            year -= 30
            conclusive = True
        if conclusive:
            return year, None, True
        return year, year - 30, False

    def _unreviewed_schemas(self, schema_ids: set[int]) -> set[int]:
        if not schema_ids:
            return set()
        marks = ",".join("?" * len(schema_ids))
        return {
            r[0]
            for r in self._conn.execute(
                f"SELECT id FROM vinschema WHERE tobeqced = 1 AND id IN ({marks})", tuple(schema_ids)
            )
        }

    def _best_pass(self, passes: dict[int, tuple[list[_Item], str]], year: int | None) -> list[_Item]:
        """Pick the pass with fewest/lightest errors, then most information."""
        best_key, best_items = None, []
        for number in sorted(passes):
            items, _ = passes[number]
            codes = next((i.value for i in items if i.element == E_ERROR_CODE), None) or ""
            error_value = sum(
                (self._errors[int(c)]["weight"] or 0)
                for c in codes.split(",") if c.strip().isdigit() and int(c) in self._errors
            )
            weighted = {
                i.element for i in items
                if i.value and self._elements.get(i.element, {}).get("weight") is not None
            }
            weight = sum(self._elements[e]["weight"] for e in weighted)
            patterns = sum(
                1 for i in items if i.source in PATTERN_SOURCES and (i.value or "") not in ("", "Not Applicable")
            )
            my = next((i.value for i in items if i.element == E_MODEL_YEAR), None)
            my_score = (int(my) + (10000 if year is not None and int(my) == year else 0)) if my else -1
            key = (error_value, weight, patterns, my_score)
            if best_key is None or key > best_key:
                best_key, best_items = key, items
        return best_items

    # -- spVinDecode_Core --------------------------------------------------

    def _core(self, vin: str, model_year: int | None, year_source: str, conclusive: bool,
              year_mismatch: bool) -> tuple[list[_Item], str]:
        items: list[_Item] = []

        def add(element, attr, value, source, priority, **kw) -> _Item:
            item = _Item(len(items) + 1, element, attr, value, source, priority, **kw)
            items.append(item)
            return item

        wmi = vin_wmi(vin)
        keys = vin_keys(vin)
        wmi_row = self._wmi(wmi)
        return_code = ""
        corrected_vin: str | None = None
        error_bytes: str | None = None
        unused_positions: str | None = None

        if not self._wmi_is_public(wmi_row):
            return_code += " 7 "
            corrected_vin = error_bytes = ""
        else:
            wmi_id = wmi_row["id"]
            data = self._wmi_year(wmi, model_year)

            # 1. Patterns whose key matches this VIN.
            for pattern_keys, rows in data.patterns_by_key.items():
                if _key_regex(pattern_keys).match(keys):
                    for r in rows:
                        add(r["elementid"], r["attributeid"], "XXX", "Pattern", r["yearfrom"],
                            created=r["changed"], pattern_id=r["id"], keys=pattern_keys,
                            schema_id=r["vinschemaid"], wmi_id=r["wmiid"], to_be_qced=r["tobeqced"])
            items.sort(key=lambda i: i.pattern_id)
            for n, item in enumerate(items, start=1):
                item.id = n

            # 2. Attributes implied by the engine model.
            engines = [i for i in items if i.element == E_ENGINE_MODEL]
            if engines:
                engine = max(engines, key=lambda i: (i.priority, i.created or "", i.id))
                if engine.attr is not None:
                    for r in self._engine_patterns(engine.attr):
                        add(r["elementid"], r["attributeid"], "XXX", "EngineModelPattern", 50,
                            created=r["changed"], pattern_id=engine.pattern_id, keys=engine.keys,
                            schema_id=engine.schema_id, wmi_id=wmi_id)

            # 3. Facts that come straight from the WMI.
            if wmi_row["vehicletypeid"] is not None and wmi_row["vehicletype"] is not None:
                add(E_VEHICLE_TYPE, str(wmi_row["vehicletypeid"]), wmi_row["vehicletype"].upper(), "VehType",
                    100, created=wmi_row["changed"], keys=wmi, wmi_id=wmi_id)
            mfr_id = None if wmi_row["mfrid"] is None else str(wmi_row["mfrid"])
            mfr_name = None if wmi_row["mfrname"] is None else wmi_row["mfrname"].upper()
            add(E_MANUFACTURER, mfr_id, mfr_name, "Manu. Name", 100, keys=wmi, wmi_id=wmi_id)
            add(E_MANUFACTURER_ID, mfr_id, mfr_id, "Manu. Id", 100, keys=wmi, wmi_id=wmi_id)
            if model_year is not None:
                add(E_MODEL_YEAR, str(model_year), str(model_year), "ModelYear", 100, keys=year_source)

            # 4. "Formula" patterns: digits in the VIN are the value (e.g. GVWR, wheelbase).
            formula_keys = keys.translate(_DIGIT_TO_HASH)
            for r in data.formula_patterns:
                pattern_keys = r["keys"]
                if _key_regex(pattern_keys).match(formula_keys):
                    first, last = pattern_keys.index("#"), pattern_keys.rindex("#")
                    add(r["elementid"], r["attributeid"], keys[first : last + 1], "Formula Pattern", 100,
                        created=r["changed"], pattern_id=r["id"], keys=pattern_keys, schema_id=r["vinschemaid"])

            # 5. One value per element: newest schema, then newest pattern, then least specific key.
            items[:] = self._deduplicate(items)

            # 6. Make: from the model if we have one, else from the WMI when unambiguous.
            model = next((i for i in items if i.element == E_MODEL), None)
            model_id = model.attr if model else None
            if model_id is not None:
                for mk in self._makes_for_model(model_id):
                    add(E_MAKE, str(mk["id"]), mk["name"].upper(), "pattern - model", 1000,
                        pattern_id=model.pattern_id, keys=model.keys, schema_id=model.schema_id)
            else:
                makes = self._makes_for_wmi(wmi)
                if len(makes) == 1:
                    add(E_MAKE, str(makes[0]["id"]), makes[0]["name"].upper(), "Make", -100,
                        created=wmi_row["changed"], keys=wmi, wmi_id=wmi_id)

            # 7. Unit conversions (displacement in cc / cubic inches / litres).
            for item, conv in sorted(
                ((i, c) for i in items for c in self._conversions if c["fromelementid"] == i.element),
                key=lambda ic: (-(ic[0].priority or 0), _desc(ic[0].created), ic[1]["id"]),
            ):
                if any(i.element == conv["toelementid"] for i in items):
                    continue
                value = evaluate_conversion(conv["formula"], item.attr or "")
                if value is None:
                    continue
                add(conv["toelementid"], value, value, f"Conversion {conv['id']}", 100,
                    pattern_id=item.pattern_id, keys=item.keys, schema_id=item.schema_id, wmi_id=item.wmi_id)

            # 8. Vehicle specifications keyed on make/model/year plus already-decoded attributes.
            self._add_vehicle_specs(items, add, wmi, wmi_row["vehicletypeid"], model_id, model_year)

            if not any(i.pattern_id is not None for i in items):
                return_code += " 8 "
                corrected_vin = error_bytes = ""
            else:
                return_code, corrected_vin, error_bytes, unused_positions = self._error_code(
                    vin, wmi, model_year, data, items
                )

        # ---- warnings and validation that apply whether or not the WMI was found ----
        body_classes = {i.attr for i in items if i.element == E_BODY_CLASS}
        if GLIDER_BODY_CLASS in body_classes:
            return_code += " 9 "
        is_off_road = bool(body_classes & OFF_ROAD_BODY_CLASSES)
        if is_off_road:
            return_code += " 10 "
        if model_year is None:
            return_code += " 11 "

        vehicle_type = next((i.attr for i in items if i.element == E_VEHICLE_TYPE), None)
        is_exception = vin in self._check_digit_exceptions

        raw_wmi_row = self._wmi(wmi)
        is_car_mpv_lt = False
        if vin[2:3] == "9":
            numeric_from = 15
        elif raw_wmi_row and (
            raw_wmi_row["vehicletypeid"] in CAR_MPV_VEHICLE_TYPES
            or (raw_wmi_row["vehicletypeid"] == TRUCK_VEHICLE_TYPE and raw_wmi_row["trucktypeid"] == LIGHT_TRUCK_TYPE)
        ):
            numeric_from, is_car_mpv_lt = 13, True
        else:
            numeric_from = 14

        invalid: list[str] = []
        for pos, ch in enumerate(vin, start=1):
            if pos == 9:
                if is_off_road or is_exception:
                    continue
                bad = not (ch.isdigit() or ch in "X*")
            elif pos < numeric_from:
                bad = not (ch in VIN_CHARS or ch == "*")
            else:
                bad = not (ch.isdigit() or ch == "*")
            if pos == 10 and ch not in YEAR_CHARS:
                bad = True
            if bad:
                if not corrected_vin:
                    corrected_vin = vin
                invalid.append(f"{pos}:{ch}")
                corrected_vin = corrected_vin[: pos - 1] + "!" + corrected_vin[pos:]
        if invalid:
            return_code += " 400 "
        if year_mismatch:
            return_code += " 12 "

        # Defaults for the vehicle type ("Not Applicable" for e.g. trailer fields on a car).
        if vehicle_type is not None:
            present = {i.element for i in items}
            for d in self._default_values(int(vehicle_type)):
                if d["elementid"] in present:
                    continue
                not_applicable = d["datatype"] == "lookup" and d["defaultvalue"] == "0"
                add(d["elementid"], d["defaultvalue"], "Not Applicable" if not_applicable else "XXX",
                    "Default", 10, created=d["changed"])

        if len(vin) < 17:
            return_code += " 6 "
        elif vin[8] != compute_check_digit(vin, is_car_mpv_lt) and not is_exception:
            return_code += " 1 "

        blocking = return_code.replace(" 9 ", "").replace(" 10 ", "").replace(" 12 ", "").strip()
        if blocking in ("", "14"):
            return_code = " 0 " + return_code
        if " 0 " in return_code and not any(i.element == E_MODEL for i in items):
            return_code += " 14 "

        info: str | None = None
        if " 4 " in return_code:
            info = self._errors.get(4, {}).get("additionalerrortext") or ""
        if " 5 " in return_code:
            info = self._errors.get(5, {}).get("additionalerrortext") or ""
        if " 14 " in return_code:
            # NHTSA quirk kept on purpose: with no unused-position list the whole text becomes empty.
            info = None if unused_positions is None else _append(info, f" Unused position(s): {unused_positions}. ")
        if " 400 " in return_code:
            info = _append(info, f" Invalid character(s): {', '.join(invalid)}. ")
        if vehicle_type == INCOMPLETE_VEHICLE_TYPE or body_classes & INCOMPLETE_BODY_CLASSES:
            info = _append(info, INCOMPLETE_WARNING)
        if not conclusive:
            info = _append(info, MODEL_YEAR_WARNING)

        codes, messages = [], []
        for code in sorted(self._errors):
            if f" {code} " in return_code:
                name = self._errors[code]["name"] or ""
                if code == 1 and is_off_road:
                    name += OFF_ROAD_NOTE
                elif code == 0 and is_exception:
                    name += CHECK_DIGIT_EXCEPTION_NOTE
                codes.append(str(code))
                messages.append(name.strip())
        error_codes = ",".join(codes) or None
        error_messages = "; ".join(messages)[:500] or None

        for element, value in (
            (E_SUGGESTED_VIN, corrected_vin), (E_ERROR_CODE, error_codes), (E_ERROR_TEXT, error_messages),
            (E_POSSIBLE_VALUES, error_bytes), (E_ADDITIONAL_ERROR_TEXT, info),
            (E_VEHICLE_DESCRIPTOR, vin_descriptor(vin)),
        ):
            add(element, value, value, "Corrections", 999, keys="")
        return items, return_code

    @staticmethod
    def _deduplicate(items: list[_Item]) -> list[_Item]:
        best: dict[int, _Item] = {}
        for item in items:
            if item.element in MULTI_VALUE_ELEMENTS:
                continue
            current = best.get(item.element)
            if current is None or _rank(item) < _rank(current):
                best[item.element] = item
        return [i for i in items if i.element in MULTI_VALUE_ELEMENTS or best[i.element] is i]

    def _engine_patterns(self, engine_model: str) -> list:
        name = engine_model.strip().lower()
        if name not in self._engine_cache:
            self._engine_cache[name] = self._conn.execute(
                "SELECT p.elementid, p.attributeid, coalesce(p.updatedon, p.createdon) AS changed"
                " FROM enginemodel em JOIN enginemodelpattern p ON p.enginemodelid = em.id"
                " JOIN element e ON e.id = p.elementid WHERE lower(trim(em.name)) = ?",
                (name,),
            ).fetchall()
        return self._engine_cache[name]

    def _makes_for_model(self, model_id: str) -> list:
        if model_id not in self._model_make_cache:
            self._model_make_cache[model_id] = self._conn.execute(
                "SELECT mk.id, mk.name FROM make_model mm JOIN make mk ON mk.id = mm.makeid"
                " WHERE mm.modelid = ? ORDER BY mk.id",
                (model_id,),
            ).fetchall() if str(model_id).strip().isdigit() else []
        return self._model_make_cache[model_id]

    def _makes_for_wmi(self, wmi: str) -> list:
        if wmi not in self._wmi_make_cache:
            self._wmi_make_cache[wmi] = self._conn.execute(
                "SELECT t.id, t.name FROM wmi w JOIN wmi_make wm ON wm.wmiid = w.id"
                " JOIN make t ON t.id = wm.makeid WHERE w.wmi = ?",
                (wmi,),
            ).fetchall()
        return self._wmi_make_cache[wmi]

    def _default_values(self, vehicle_type_id: int) -> list:
        if vehicle_type_id not in self._defaults:
            self._defaults[vehicle_type_id] = self._conn.execute(
                "SELECT DISTINCT dv.elementid, dv.defaultvalue, e.datatype,"
                " coalesce(dv.updatedon, dv.createdon) AS changed"
                " FROM defaultvalue dv JOIN element e ON e.id = dv.elementid"
                " WHERE dv.vehicletypeid = ? AND dv.defaultvalue IS NOT NULL ORDER BY dv.elementid",
                (vehicle_type_id,),
            ).fetchall()
        return self._defaults[vehicle_type_id]

    def _add_vehicle_specs(self, items, add, wmi, vehicle_type_id, model_id, model_year) -> None:
        if model_id is None or vehicle_type_id is None or not str(model_id).strip().isdigit():
            return
        cache_key = (wmi, vehicle_type_id, int(model_id), model_year)
        if cache_key not in self._spec_cache:
            self._spec_cache[cache_key] = self._conn.execute(
                "SELECT sp.id AS patternid, sp.schemaid, p.iskey, p.elementid, p.attributeid,"
                " coalesce(p.updatedon, p.createdon) AS changed, s.tobeqced"
                " FROM vspecschemapattern sp JOIN vehiclespecschema s ON s.id = sp.schemaid"
                " JOIN vehiclespecpattern p ON p.vspecschemapatternid = sp.id"
                " WHERE s.vehicletypeid = ?2 AND coalesce(s.tobeqced, 0) = 0"
                " AND EXISTS (SELECT 1 FROM wmi_make wm JOIN wmi w ON w.id = wm.wmiid"
                "             WHERE wm.makeid = s.makeid AND w.wmi = ?1)"
                " AND EXISTS (SELECT 1 FROM vehiclespecschema_model m"
                "             WHERE m.vehiclespecschemaid = s.id AND m.modelid = ?3)"
                " AND (NOT EXISTS (SELECT 1 FROM vehiclespecschema_year y WHERE y.vehiclespecschemaid = s.id)"
                "      OR EXISTS (SELECT 1 FROM vehiclespecschema_year y"
                "                 WHERE y.vehiclespecschemaid = s.id AND y.year = ?4))"
                " ORDER BY sp.id, p.id",
                cache_key,
            ).fetchall()
        rows = self._spec_cache[cache_key]
        if not rows:
            return
        decoded = {(i.element, (i.attr or "").lower()) for i in items}
        by_pattern: dict[int, list] = {}
        for r in rows:
            by_pattern.setdefault(r["patternid"], []).append(r)
        present = {i.element for i in items if i.element != 1 and i.element not in MULTI_VALUE_ELEMENTS}
        newest: dict[int, object] = {}
        for pattern_rows in by_pattern.values():
            key_rows = [r for r in pattern_rows if r["iskey"]]
            if not key_rows or any((r["elementid"], (r["attributeid"] or "").lower()) not in decoded for r in key_rows):
                continue
            for r in pattern_rows:
                if r["iskey"] or r["elementid"] in present:
                    continue
                current = newest.get(r["elementid"])
                if current is None or (r["changed"] or "") > (current["changed"] or ""):
                    newest[r["elementid"]] = r
        for r in newest.values():
            add(r["elementid"], r["attributeid"], "XXX", "Vehicle Specs", -100, created=r["changed"],
                pattern_id=r["patternid"], keys="", schema_id=r["schemaid"], to_be_qced=r["tobeqced"])

    # -- spVinDecode_ErrorCode ---------------------------------------------

    def _error_code(self, vin: str, wmi: str, model_year: int | None, data: _WmiYear,
                    items: list[_Item]) -> tuple[str, str, str, str | None]:
        """Find characters the manufacturer never uses at a position, and suggest corrections.

        Returns ``(return_code, suggested_vin, possible_values, unused_positions)``.
        Codes: 2/3 = one wrong character, corrected; 4 = one wrong character,
        several candidates; 5 = several wrong characters; 14 = some positions
        carry no information NHTSA can decode.
        """
        if len(wmi) < 3:
            return " 6 ", "", "", None
        valid = self._valid_chars(wmi, model_year, data)
        last = 11 if len(wmi) == 6 else 14
        corrected = ""
        replacements = ""
        errors = 0
        error_pos = 0
        candidates = ""
        for pos in range(4, min(last, len(vin)) + 1):
            ch = vin[pos - 1]
            allowed = valid.get(pos)
            if pos in (9, 10) or not allowed or ch in allowed:
                corrected += ch
                continue
            corrected += "!"
            candidates = "".join(allowed)
            replacements += f"({pos}:{candidates})"
            errors += 1
            error_pos = pos
        corrected = wmi[:3] + corrected + (wmi[3:] if len(wmi) == 6 else "")
        if len(vin) > len(corrected):
            corrected += vin[len(corrected) : len(corrected) + 3]

        code = suggested = possible = ""
        if errors == 1:
            if len(candidates) == 1:
                code = " 2 "
                suggested = vin[: error_pos - 1] + candidates + vin[error_pos:]
                possible = replacements
            else:
                good = [
                    c for c in candidates
                    if (trial := vin[: error_pos - 1] + c + vin[error_pos:])[8:9] == compute_check_digit_strict(trial)
                    and compute_check_digit_strict(trial) not in ("", INVALID)
                ]
                if len(good) == 1:
                    code = " 3 "
                    suggested = vin[: error_pos - 1] + good[0] + vin[error_pos:]
                    possible = f"({error_pos}:{good[0]})"
                else:
                    code, suggested, possible = " 4 ", corrected, f"({error_pos}:{candidates})"
        elif errors > 1:
            code, suggested, possible = " 5 ", corrected, replacements

        # Positions 4-8 and 11 that no matched pattern says anything about.
        used = {
            (ind + 3, ch)
            for item in items
            if item.keys and "pattern" in (item.source or "").lower()
            for ind, ch in valid_chars_in_key(item.keys)
            if ch != "|"
        }
        unused = [str(p) for p in (4, 5, 6, 7, 8, 11) if p <= len(vin) and (p, vin[p - 1]) not in used]
        unused_positions = None
        if unused:
            code += " 14 "
            unused_positions = ",".join(unused)
        return code, suggested, possible, unused_positions

    # -- output ------------------------------------------------------------

    def _result(self, vin: str, items: list[_Item]) -> DecodeResult:
        rows = []
        for item in items:
            element = self._elements.get(item.element)
            if not element or not element.get("decode") or element.get("isprivate"):
                continue
            value = " ".join((item.value or "").replace("\t", " ").replace("\r", " ").replace("\n", " ").split())
            if not value:
                continue
            group = GROUP_ORDER.get(element.get("groupname") or "", 99)
            rows.append((group, item.element, element["name"], value))
        rows.sort(key=lambda r: (r[0], r[1]))

        result = DecodeResult(vin=vin)
        for _, _, name, value in rows:
            existing = result.results.get(name)
            if existing is None:
                result.results[name] = value
            elif value not in existing.split("; "):
                result.results[name] = existing + "; " + value
        result.error_code = result.results.get("Error Code", "")
        result.error_text = result.results.get("Error Text", "")
        return result


def _desc(text: str | None):
    """Sort key that orders ISO timestamps newest first, missing values last."""
    return tuple(-ord(c) for c in text) + (1,) if text else (2,)


def _rank(item: _Item):
    keys = item.keys or ""
    return (
        -(item.priority or 0),
        _desc(item.created),
        len(keys.replace("*", "")),
        keys.replace("[", "").replace("]", ""),
        item.id,
    )


def _append(info: str | None, text: str) -> str:
    return ((info or "") + text).strip()[:500]
