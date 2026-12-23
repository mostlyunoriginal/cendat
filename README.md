# cendat

A Python helper for the U.S. Census Bureau API.

`cendat` finds Census products and their geographies, groups and variables, fetches the data you select, and hands it back as one result.
You list what is available, set what you want, get it, and convert the result to Polars, pandas, records or CSV.
Anything that could not be fetched is reported, never dropped.

## Installation

```bash
pip install cendat
```

`cendat` 1.0 needs Python 3.11 or later.

### Optional Dependencies

```bash
pip install cendat[polars]     # to_polars()
pip install cendat[pandas]     # to_pandas()
pip install cendat[geopandas]  # GeoPandas and pandas
pip install cendat[all]        # all of the above
```

Records, CSV and `tabulate()` need no optional package.
GeoPandas output (`to_geopandas()`) is not available in 1.0 yet: it raises `ConversionError`.

## Quick Example

```python
import os

from cendat import CenDatHelper

with CenDatHelper(years=2023, key=os.environ.get("CENSUS_API_KEY")) as h:
    products = h.list_products(patterns=r"acs/acs5\)")
    h.set_products(products)                     # ACS 5-year detailed tables, 2023
    h.set_geos("050")                            # counties
    h.set_variables("B01001_001E")               # total population
    result = h.get_data(within={"state": "10"})  # in Delaware

df = result.to_polars(concat=True)
```

`df` has one row per county, with the population as an integer column.

## Your API key

Data requests need a key; listing products, geographies, groups and variables does not.
Get a free key at [api.census.gov/data/key_signup.html](https://api.census.gov/data/key_signup.html).
Pass it as `key=` when you make the helper, or later with `h.load_key(key)`.
The helper does not read the environment by itself: the example above reads `CENSUS_API_KEY` and passes it.

## Documentation

Full documentation: [mostlyunoriginal.github.io/cendat](https://mostlyunoriginal.github.io/cendat/).

Upgrading from 0.8 or 0.9? Read [Migrating from 0.9](https://mostlyunoriginal.github.io/cendat/migration/) first: 1.0 changes the API.

## Links

- [GitHub Repository](https://github.com/mostlyunoriginal/cendat)
- [Developer Blog](https://mostlyunoriginal.github.io/posts.html#category=cendat)
- [Changelog](https://github.com/mostlyunoriginal/cendat/blob/main/CHANGELOG.md)
