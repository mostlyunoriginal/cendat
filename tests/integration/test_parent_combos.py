"""Live checks that get_data plans the expected number of calls and returns
every geography, against the 2020 Decennial DHC.

These tests make thousands of live API calls and need ``CENSUS_API_KEY`` (in
the environment or in ``.env``); without it every test is skipped. Nothing
touches the network at import or collection time: the helper is built by a
module-scoped fixture. Run with ``pytest -m integration tests/integration``.
"""

import os
from pathlib import Path

import polars as pl
import pytest
from dotenv import load_dotenv

from cendat import CenDatHelper

DATA_DIR = Path(__file__).resolve().parents[1] / "data"

# Product titles end in the short API path, "(2020/dec/dhc)", whether Census
# advertises http or https access URLs (F02, fixed in 0.9.0). Older builds kept
# the full https URL in the title, so the pattern still matches both forms.
DHC_2020_PATTERN = r"\((https://api\.census\.gov/data/)?2020/dec/dhc\)"


@pytest.fixture(scope="module")
def confirm_src():
    """Reference geography lists from tests/data, keyed by level."""
    return {
        type: pl.read_csv(DATA_DIR / f"{type}.txt", separator=delim)
        for type, delim in zip(
            [
                "block_groups",
                "tracts",
                "counties",
                "county_subs",
                "places",
                "places_by_county",
            ],
            [
                ",",
                ",",
                ",",
                "|",
                "|",
                "|",
            ],
        )
    }


@pytest.fixture(scope="module")
def states(confirm_src):
    return (
        confirm_src["counties"]
        .filter(pl.col.STATEFP != 9)
        .select(pl.col.STATEFP.cast(str).str.zfill(2).alias("STATEFP"))
        .get_column("STATEFP")
        .unique()
        .to_list()
    )


def census_key():
    """Return ``(key, None)``, or ``(None, reason)`` when there is no usable key.

    A missing or empty ``CENSUS_API_KEY`` is no key, and so is the placeholder
    shipped in ``.env`` (any value starting with ``REPLACE``, any case). The
    value itself is never included in the reason.
    """
    key = (os.getenv("CENSUS_API_KEY") or "").strip()
    if not key:
        return None, "CENSUS_API_KEY is not set"
    if key.upper().startswith("REPLACE"):
        return None, "CENSUS_API_KEY holds the placeholder value, not a real key"
    return key, None


@pytest.fixture(scope="module")
def c():
    """A helper set to DHC 2020 / H9_001N; skips without an API key."""
    load_dotenv()
    key, reason = census_key()
    if key is None:
        pytest.skip(
            f"{reason}: these integration tests make thousands "
            "of live calls and must never run keyless."
        )
    helper = CenDatHelper(key=key)
    titles = helper.list_products(2020, DHC_2020_PATTERN, False)
    assert titles, f"No product title matched {DHC_2020_PATTERN!r}"
    helper.set_products()
    helper.set_variables("H9_001N")
    return helper


@pytest.mark.integration
def test_n_calls_counties(c, confirm_src):

    check_calls = confirm_src["counties"].height

    c.set_geos("050")
    response = c.get_data(
        include_names=True, include_attributes=True, include_geoids=True
    )
    n_rows = response.to_polars(concat=True).height

    assert c["n_calls"] == 1
    assert n_rows == check_calls


@pytest.mark.integration
def test_n_calls_county_subs(c, confirm_src):

    check_calls = (
        confirm_src["county_subs"]
        .filter(pl.col.STATEFP.is_in([60, 66, 69, 74, 78]).not_())
        .height
    )

    c.set_geos("060")
    response = c.get_data(
        include_names=True, include_attributes=True, include_geoids=True
    )
    n_rows = response.to_polars(concat=True).height

    assert c["n_calls"] == 52
    assert n_rows == check_calls


@pytest.mark.integration
def test_n_calls_tracts(c, confirm_src):

    check_calls = confirm_src["tracts"].height

    c.set_geos("140")
    response = c.get_data(
        include_names=True, include_attributes=True, include_geoids=True
    )
    n_rows = response.to_pandas(concat=True).shape[0]

    assert c["n_calls"] == 52
    assert n_rows == check_calls


@pytest.mark.integration
def test_n_calls_block_groups(c, confirm_src):

    check_calls = confirm_src["block_groups"].height

    c.set_geos("150")
    response = c.get_data(
        timeout=60, max_workers=25, include_names=True, include_attributes=True
    )
    n_rows = response.to_polars(concat=True).height

    assert c["n_calls"] == 52
    assert n_rows == check_calls


@pytest.mark.integration
def test_n_calls_places(c, confirm_src):

    check_calls = (
        confirm_src["places"]
        .filter(pl.col.STATEFP.is_in([60, 66, 69, 74, 78]).not_())
        .height
    )

    c.set_geos("160")
    response = c.get_data(
        include_names=True, include_attributes=True, include_geoids=True
    )
    n_rows = response.to_polars(concat=True).height

    assert c["n_calls"] == 1
    assert n_rows == check_calls


@pytest.mark.integration
def test_n_calls_places_by_county(c, confirm_src):

    check_calls = (
        confirm_src["places_by_county"]
        .filter(
            pl.col.STATEFP.is_in([8]),
        )
        .height
    )

    c.set_geos("159")
    response = c.get_data(max_workers=50, timeout=60, within={"state": "08"})
    n_rows = response.to_polars(concat=True).height

    assert c["n_calls"] == 64
    assert n_rows == check_calls
