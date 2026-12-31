# NHTSA VIN Decoder V2

Decode Vehicle Identification Numbers in bulk, offline, using NHTSA's
[vPIC database](https://vpic.nhtsa.dot.gov/). Give it a file of VINs and it
writes a spreadsheet-ready CSV with make, model, model year, body class,
electrification level, fuel type and ~150 other attributes, one row per input
row.

- No SQL Server, no internet connection after setup, no API rate limits.
- Needs only Python 3.10 or newer. No other packages.
- Roughly 2,000 VINs per second on a laptop (a 100,000-VIN file takes about a minute).
- Reports the same error codes as NHTSA, so mistyped and incomplete VINs are flagged rather than silently mis-decoded.

## Setup (once)

1. **Get this folder** onto your computer (green *Code* button → *Download ZIP*, then unzip).

2. **Download the vPIC database** from <https://vpic.nhtsa.dot.gov/downloads/>.
   Take the file ending in **`.plain.zip`** (for example `vPICList_lite_2026_12.plain.zip`).
   You do not need to unzip it. NHTSA publishes a new one every month.

3. **Build the local database.** Open a terminal in this folder
   (Windows: Shift + right-click the folder → *Open PowerShell window here*) and run:

   ```bash
   python convert_db.py path/to/vPICList_lite_2026_12.plain.zip
   ```

   This takes about half a minute and creates `vpic.db` (about 550 MB).
   Repeat this step whenever you want newer NHTSA data.

## Decoding

```bash
python decode.py vins.csv results.csv
```

`vins.csv` can be:

- a plain list, one VIN per line; or
- any CSV / tab-separated export with a VIN column. If the header contains
  "VIN" that column is used automatically; otherwise say which one with
  `--column "Vehicle ID"` (header name) or `--column 3` (column number).

Open `results.csv` in Excel. **Every input row produces exactly one output
row, in the same order**, including blank or unreadable VINs, so results line up
with your source data.

Useful options:

| Option | What it does |
|---|---|
| `--keep-input` | Copies all of your original columns in front of the decoded ones (handy for crash records). |
| `--summary` | Writes only the first twelve columns (VIN, year, make, model, body class, electrification, fuel, vehicle type, flag, error details). |
| `--year-column Year` | Uses a model-year column from your file. Helps with pre-2010 heavy trucks, trailers and motorcycles, where the VIN alone is ambiguous (see below). |
| `--year 2015` | Assumes one model year for every VIN. |
| `--strict` | Flags every VIN NHTSA does not consider a clean decode. |
| `--vin 5YJSA1DG9DFP14705` | Decodes one VIN and prints it; no files needed. |
| `--db other.db` | Uses a database somewhere other than `vpic.db`. |

### Output columns

The first columns are always the same, in this order:

`VIN, Model Year, Make, Model, Body Class, Electrification Level, Fuel Type - Primary, Vehicle Type, Flag, Error Code, Error Text, Suggested VIN`

followed by every other vPIC variable in alphabetical order. The header is the
same for every run against the same database, so files can be stacked.
A blank cell means NHTSA has no data for that variable; it does **not** mean
"no" or "not equipped".

### The Flag column

`Flag` is `error` when the decoded values should not be used without a look:

| Code | Meaning | Flagged |
|---|---|---|
| 0 | Decoded clean | no |
| 1 | Check digit (position 9) does not calculate | no (`--strict`: yes) |
| 2, 3 | One wrong character; NHTSA corrected it (see *Suggested VIN*) | no (`--strict`: yes) |
| 4 | One wrong character, several possible corrections | **yes** |
| 5 | Errors in several positions | **yes** |
| 6 | Incomplete VIN | **yes** |
| 7 | Manufacturer not registered with NHTSA | **yes** |
| 8 | No detailed data for this VIN | **yes** |
| 11 | Position 10 is not a valid model-year code | **yes** |
| 400 | Invalid characters (I, O, Q, or letters in the serial number) | **yes** |
| 9, 10, 12, 14 | Glider / off-road / model-year / unused-position notices | no (`--strict`: yes unless clean) |

This follows the rule of the original tool's `spVinDecode_v4` (codes 4, 5, 6,
11) and adds 7, 8 and 400, which also leave make and model empty or
unreliable. `--strict` is the original `spVinDecode_v3` rule. The full
`Error Code` and `Error Text` are always in the file, so you can apply your own
rule in Excel.

### Model year

Position 10 of a VIN repeats every 30 years (`D` is 1983 and 2013). For
passenger cars, MPVs and light trucks position 7 settles it. For other vehicles
the decoder tries both years and keeps the one that decodes better, as NHTSA
does, and adds a note in `Additional Error Text` that the year may be wrong. If
your data has a model-year column, pass it with `--year-column`.

## Checking accuracy

NHTSA's online API is the reference. To compare this decoder with it on your
own VINs (needs internet; sends at most `--limit` VINs, default 50):

```bash
python verify_against_api.py my_vins.txt --limit 200
```

Measured on 31 Dec 2026 with the December 2026 database, over 446 test VINs
(315 well-formed VINs covering cars, trucks, MPVs, motorcycles, trailers, buses
and incomplete vehicles, plus 131 deliberately mistyped, truncated or otherwise
invalid ones):

| | Matches NHTSA API |
|---|---|
| Make, model, year, body class, vehicle type, electrification, fuel type, manufacturer all agree | 445 / 446 |
| Error code agrees | 445 / 446 |
| Every single field agrees | 411 / 446 |
| Individual fields | 99.5% |

The remaining differences are understood:

- **The download is a "lite" snapshot.** The live API has data added since the
  monthly file was published, and some vehicle-specification data (for example
  standard ABS/ESC on a 2013 Tesla Model S) that is not in the download at all.
  The one VIN above that disagrees on key fields is a 2026 heavy truck in this
  category.
- **Notes with several values.** For free-text fields such as *Note* or *Other
  Engine Info* this tool keeps all values, joined with `; `. The API shows one.
- **A few variable names differ in capitalisation** between the download and the
  API (`Engine Power (KW)` vs `(kW)`, `Top Speed (MPH)` vs `(mph)`). The values
  are the same.

The recorded API answers are in `tests/data/` and are replayed by the test
suite, so this can be re-checked at any time:

```bash
pip install -e ".[dev]"
pytest
```

## Using it from Python

```python
from vin_decoder import VinDecoder

with VinDecoder("vpic.db") as decoder:
    r = decoder.decode("5YJSA1DG9DFP14705")
    r.get("Make"), r.get("Model"), r.get("Model Year")   # ('TESLA', 'Model S', '2013')
    r.get("Electrification Level")                        # 'BEV (Battery Electric Vehicle)'
    r.is_clean, r.error_codes                             # (True, [0])
    r.results                                             # every decoded variable
```

`pip install -e .` also installs a `vin-decode` command
(`vin-decode decode ...`, `vin-decode build-db ...`, `vin-decode verify ...`).

## How it works

`vin_decoder/decoder.py` is a port of the three stored procedures NHTSA ships
inside the vPIC database, written to be read side by side with them:

| This code | NHTSA procedure | Job |
|---|---|---|
| `VinDecoder.decode` | `spVinDecode` | Work out candidate model years, run a decode pass for each, keep the best. |
| `VinDecoder._core` | `spVinDecode_Core` | One pass: match manufacturer patterns against positions 4-8 and 10-17, add engine, make, unit conversions, vehicle specs, defaults, check digit and warnings. |
| `VinDecoder._error_code` | `spVinDecode_ErrorCode` | Find characters the manufacturer never uses in a position; suggest corrections. |

`vin_decoder/build_db.py` copies every table from NHTSA's download into SQLite
unchanged, so new tables in future releases are picked up automatically.

## Background

The [original version](https://github.com/ssrpw2/NHTSA-VIN-Decoder) was built
in 2022 for crash-testing research at the
[Midwest Roadside Safety Facility (MwRSF)](https://mwrsf.unl.edu/). It was used
to identify battery electric vehicles in state DOT crash data, which records
VINs but not whether a vehicle is electric, and contributed to a
[published paper on BEV crash compatibility](https://doi.org/10.1177/03611981231188584)
(Transportation Research Record, 2023).

| | V1 (2022) | V2 |
|---|---|---|
| Database | SQL Server `.bak`, frozen at 2022 | Any monthly vPIC release, as SQLite |
| Tools needed | SQL Server Management Studio, Notepad++, Excel | Python |
| Batch size | 10,000 VINs at a time | Unlimited |
| Speed | ~1,000 VINs / minute | ~100,000 VINs / minute |
| Output | 6 columns, pipe-delimited, sorted with an Excel form | CSV: same summary columns first, then every vPIC variable |
| Error handling | `error` for selected NHTSA codes | Same idea (`Flag` column) plus the full NHTSA code, text and suggested VIN |

## License

MIT. See [LICENSE](LICENSE). Vehicle data is from NHTSA's vPIC and is in the
public domain.
