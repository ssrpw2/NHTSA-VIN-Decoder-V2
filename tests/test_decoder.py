"""Behavioural tests for the decoder and CLI (need a vPIC database)."""

import csv

from vin_decoder.cli import main


def test_tesla_model_s(decoder):
    r = decoder.decode("5YJSA1DG9DFP14705")
    assert r.get("Make") == "TESLA"
    assert r.get("Model") == "Model S"
    assert r.get("Model Year") == "2013"
    assert r.get("Electrification Level") == "BEV (Battery Electric Vehicle)"
    assert r.get("Fuel Type - Primary") == "Electric"
    assert r.is_clean and r.error_codes == [0]


def test_input_is_normalised(decoder):
    assert decoder.decode("  5yjsa1dg9dfp14705 ").results == decoder.decode("5YJSA1DG9DFP14705").results


def test_wrong_check_digit_is_code_1(decoder):
    r = decoder.decode("5YJSA1DG8DFP14705")
    assert 1 in r.error_codes and not r.is_clean
    assert r.get("Make") == "TESLA"


def test_incomplete_vin_is_still_decoded(decoder):
    r = decoder.decode("5YJSA1DG9DF")
    assert 6 in r.error_codes
    assert r.get("Make") == "TESLA" and r.get("Model Year") == "2013"


def test_illegal_character_is_code_400(decoder):
    r = decoder.decode("5YJSA1DG9DFP1O705")
    assert 400 in r.error_codes
    assert r.suggested_vin == "5YJSA1DG9DFP1!705"


def test_unknown_manufacturer_is_code_7(decoder):
    r = decoder.decode("XXXXXXXXXXXXXXXXX")
    assert 7 in r.error_codes and "Make" not in r.results


def test_empty_input_does_not_crash(decoder):
    assert not decoder.decode("").is_clean
    assert not decoder.decode(None).is_clean


def test_user_year_mismatch_is_code_12(decoder):
    assert 12 in decoder.decode("5YJSA1DG9DFP14705", year=2014).error_codes
    assert 12 not in decoder.decode("5YJSA1DG9DFP14705", year=2013).error_codes


def test_cli_keeps_one_row_per_input_row(db_path, tmp_path):
    source = tmp_path / "in.csv"
    source.write_text("CaseID,VIN Number,Year\n1,5YJSA1DG9DFP14705,2013\n2,,\n3,not a vin,\n4,5yjsa1dg9dfp14705,\n")
    out = tmp_path / "out.csv"
    assert main(["decode", str(source), str(out), "--db", str(db_path), "--keep-input"]) == 0
    with open(out, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert [r["CaseID"] for r in rows] == ["1", "2", "3", "4"]
    assert [r["Make"] for r in rows] == ["TESLA", "", "", "TESLA"]
    assert [r["Flag"] for r in rows] == ["", "error", "error", ""]
    assert rows[1]["Error Text"] == "No VIN"
    assert list(rows[0])[:4] == ["CaseID", "VIN Number", "Year", "VIN"]


def test_cli_flags_overlong_input(db_path, tmp_path):
    source = tmp_path / "vins.txt"
    source.write_text("5YJSA1DG9DFP147051\n")
    out = tmp_path / "out.csv"
    assert main(["decode", str(source), str(out), "--db", str(db_path), "--summary"]) == 0
    with open(out, newline="", encoding="utf-8-sig") as f:
        row = next(csv.DictReader(f))
    assert row["Flag"] == "error" and "18 characters" in row["Error Text"]


def test_cli_plain_list_and_stable_header(db_path, tmp_path):
    source = tmp_path / "vins.txt"
    source.write_text("5YJSA1DG9DFP14705\n1HGCM82633A004352\n")
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    assert main(["decode", str(source), str(a), "--db", str(db_path)]) == 0
    source.write_text("1HGCM82633A004352\n")
    assert main(["decode", str(source), str(b), "--db", str(db_path)]) == 0
    header_a = a.read_text(encoding="utf-8-sig").splitlines()[0]
    header_b = b.read_text(encoding="utf-8-sig").splitlines()[0]
    assert header_a == header_b
    assert header_a.startswith("VIN,Model Year,Make,Model,Body Class,Electrification Level,Fuel Type - Primary")
    assert len(a.read_text(encoding="utf-8-sig").splitlines()) == 3
