"""Compare this decoder's output with NHTSA's online vPIC API.

The API is the reference implementation, so agreement with it is the measure
of correctness.  Small differences are expected when the local database is
older or newer than the one behind the API.
"""

from __future__ import annotations

import collections
import json
import sys
import time
import urllib.parse
import urllib.request

from .decoder import VinDecoder

API_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVin/{}?format=json"

#: The fields the crash-data research depends on.
KEY_FIELDS = [
    "Make", "Model", "Model Year", "Body Class", "Vehicle Type", "Electrification Level",
    "Fuel Type - Primary", "Manufacturer Name",
]

SAMPLE_VINS = [
    "5YJSA1DG9DFP14705",  # Tesla Model S (BEV)
    "1N4AZ1CP8JC300001",  # Nissan Leaf (BEV)
    "JTDKN3DU5A0123456",  # Toyota Prius (HEV)
    "2T1BURHE0JC034461",  # Toyota Corolla
    "1G1YY22G965104237",  # Chevrolet Corvette
    "1FTFW1ET5DFC10312",  # Ford F-150
    "1HGCM82633A004352",  # Honda Accord
    "WP0AA2A93JS105000",  # Porsche 911
    "1FTFW1ET5DFC1031",   # incomplete VIN
    "1HGCM82633A0O4352",  # illegal character (letter O)
    "1HGCM82643A004352",  # wrong check digit
]


def normalize(value: str) -> str:
    return " ".join(str(value or "").upper().split())


def values_match(local: str, api: str) -> bool:
    if normalize(local) == normalize(api):
        return True
    try:
        return abs(float(local) - float(api)) < 0.006
    except ValueError:
        return False


def fetch_api(vin: str, retries: int = 3) -> dict[str, str]:
    """Decode one VIN with the NHTSA API; returns {variable: value} for non-empty values."""
    url = API_URL.format(urllib.parse.quote(vin))
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=40) as response:
                data = json.loads(response.read())
            return {
                r["Variable"]: str(r["Value"]).strip()
                for r in data.get("Results", [])
                if r.get("Variable") and r.get("Value") not in (None, "")
            }
        except Exception as e:  # network errors, throttling, bad JSON
            if attempt == retries - 1:
                raise RuntimeError(f"NHTSA API request failed for {vin}: {e}") from e
            time.sleep(3 * (attempt + 1))
    return {}


def compare(local: dict[str, str], api: dict[str, str]) -> dict:
    """Field-by-field comparison of one VIN."""
    differing = [
        k for k in sorted(set(local) | set(api)) if not values_match(local.get(k, ""), api.get(k, ""))
    ]
    return {
        "fields": len(set(local) | set(api)),
        "differing": differing,
        "key_fields_match": not any(k in differing for k in KEY_FIELDS),
        "error_code_match": "Error Code" not in differing,
    }


def summarize(comparisons: dict[str, dict], show: int = 15, out=sys.stdout) -> None:
    n = len(comparisons)
    fields = sum(c["fields"] for c in comparisons.values())
    diffs = sum(len(c["differing"]) for c in comparisons.values())
    print(f"VINs compared:            {n}", file=out)
    print(f"Key fields all match:     {sum(c['key_fields_match'] for c in comparisons.values())} / {n}", file=out)
    print(f"Error code matches:       {sum(c['error_code_match'] for c in comparisons.values())} / {n}", file=out)
    print(f"Every field matches:      {sum(not c['differing'] for c in comparisons.values())} / {n}", file=out)
    print(f"Field match rate:         {100 * (fields - diffs) / max(fields, 1):.1f}%  ({fields - diffs} / {fields})", file=out)
    counts = collections.Counter(k for c in comparisons.values() for k in c["differing"])
    if counts and show:
        print("\nFields that differ most often:", file=out)
        for name, count in counts.most_common(show):
            example = next(v for v, c in comparisons.items() if name in c["differing"])
            print(f"  {count:4}  {name}   (e.g. {example})", file=out)


def run(args) -> int:
    if args.input:
        with open(args.input, encoding="utf-8-sig") as f:
            vins = [line.replace(",", " ").split()[0] for line in f if line.strip()]
    else:
        vins = SAMPLE_VINS
    vins = list(dict.fromkeys(vins))[: args.limit]
    try:
        decoder = VinDecoder(args.db)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    comparisons = {}
    with decoder:
        info = decoder.database_info
        print(f"Local database: vPIC release {info.get('vpic_release') or 'unknown'}; checking {len(vins)} VINs ...")
        for vin in vins:
            try:
                api = fetch_api(vin)
            except RuntimeError as e:
                print(f"Error: {e}", file=sys.stderr)
                return 1
            comparisons[vin] = compare(decoder.decode(vin).results, api)
            time.sleep(0.25)  # be polite to the public API
    summarize(comparisons, args.show)
    return 0
