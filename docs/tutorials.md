# Tutorials

Step-by-step guides for common cendat workflows, as Jupyter notebooks with real Census API outputs.

The notebooks below are being brought to 1.0 and still show 0.9 calls; [Migrating from 0.9](migration.md) gives the 1.0 form of each.

---

## Interactive Tutorials

| Tutorial | Description |
|----------|-------------|
| [ACS PUMS Microdata](tutorials/01_pums_microdata.ipynb) | Analyze person-level microdata with weighted frequency tables |
| [ACS 5-Year Aggregate](tutorials/02_acs5_aggregate.ipynb) | Fetch aggregate statistics for places (cities, towns, CDPs) |
| [Multi-Year Comparisons](tutorials/03_multi_year.ipynb) | Compare data across multiple years with complex filtering |
| [Working with Geometries](tutorials/04_geometries.ipynb) | Fetch geographic boundaries for mapping (1.0 does not fetch boundaries yet) |
| [CPS Microdata](tutorials/05_cps_microdata.ipynb) | Analyze CPS supplement data with pooled weights |

---

## Tips and Best Practices

The examples below use a helper made as on the [home page](index.md):

```python
import os

from cendat import CenDatHelper

h = CenDatHelper(years=2023, key=os.environ.get("CENSUS_API_KEY"))
```

### Finding the Right Product

Use regular expressions to filter products; the closing parenthesis anchors a pattern at the end of the product's path:

```python
# ACS 5-year detailed tables (not the profiles or subject tables)
acs5 = h.list_products(patterns=r"acs/acs5\)")

# ACS 1-year PUMS
pums = h.list_products(years=2022, patterns=r"acs/acs1/pums\)")

# Decennial Census
decennial = h.list_products(years=2020, patterns="dec/")
```

A listing prints as a table. Pass it, or a slice of it, to `set_products()`.

### Using Groups Effectively

For products with many variables (ACS, Decennial), start with groups:

```python
h.set_products(acs5)
groups = h.list_groups(patterns="median household income")
h.set_groups(groups)
print(h.describe_groups())  # the hierarchy of the groups' variables
```

`set_groups()` makes whole groups the request.
To fetch a few of a group's variables instead, list them and set them: `h.set_variables(h.list_variables(patterns="..."))`.
`list_variables()` keeps the variables of the selected groups.

### Retries and Timeouts

`retries` is how many times `get_data()` sends a failed request again (3 by default), and `timeout` the seconds a request may go without receiving a byte (30 by default).
On a slow or busy day, allow more of both:

```python
h.set_geos("050").set_variables("B01001_001E")
result = h.get_data(within={"state": "10"}, retries=5, timeout=60)
```

`plan()` tells you beforehand how many data requests a query takes: `h.plan(within=...).summary().data_requests`.
