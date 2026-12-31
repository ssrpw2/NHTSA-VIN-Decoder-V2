import os
from pathlib import Path

import pytest

from vin_decoder import VinDecoder

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def db_path():
    """The vPIC database: $VPIC_DB, or vpic.db in the repository root.  Tests needing it skip otherwise."""
    path = Path(os.environ.get("VPIC_DB", ROOT / "vpic.db"))
    if not path.exists():
        pytest.skip("no vPIC database (build one with convert_db.py, or set VPIC_DB)")
    return path


@pytest.fixture(scope="session")
def decoder(db_path):
    with VinDecoder(db_path) as d:
        yield d
