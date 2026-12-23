# cendat

A Python helper for the U.S. Census Bureau API.

---

## What is cendat?

`cendat` finds Census products and their geographies, groups and variables, fetches the data you select, and hands it back as one result you can convert to a data frame, records or CSV.

It handles the Census API's structure for you: geographic hierarchies, the parent codes a request needs, and retries.
What could not be fetched is reported in the result, never dropped.

Upgrading from 0.8 or 0.9? Read [Migrating from 0.9](migration.md): 1.0 changes the API.

---

## Installation

```bash
pip install cendat
```

`cendat` 1.0 needs Python 3.11 or later. The data frame libraries are optional:

```bash
pip install cendat[polars]     # to_polars()
pip install cendat[pandas]     # to_pandas()
pip install cendat[geopandas]  # GeoPandas and pandas
pip install cendat[all]        # all of the above
```

Records, CSV and `tabulate()` need no optional package.
GeoPandas output (`to_geopandas()`) is not available in 1.0 yet: it raises `ConversionError`.

---

## Getting an API key

Data requests need an API key. Listing products, geographies, groups and variables does not.
Get a free key at [api.census.gov/data/key_signup.html](https://api.census.gov/data/key_signup.html).

Pass the key when you make the helper, or later with `load_key()`.
The helper does not read the environment by itself; to keep the key out of your code, read it from an environment variable and pass it:

```python
import os

from cendat import CenDatHelper

h = CenDatHelper(years=2023, key=os.environ.get("CENSUS_API_KEY"))
```

Without a key, `plan()`, `get_data()` and `start()` raise `CredentialError`.
A key the API refuses also raises `CredentialError` from `get_data()`; what arrived before the refusal is on the error as `.result`.
`clear_key()` removes the key.

The examples below continue from this one: each uses the helper `h` and what the examples before it made.

---

## The List → Set → Get → Convert workflow

1. **List** what is available: `list_products()`, `list_geos()`, `list_groups()`, `list_variables()`.
2. **Set** what you want: `set_products()`, `set_geos()`, `set_groups()`, `set_variables()`.
3. **Get** it: `plan()` previews the requests, and `get_data()` sends them.
4. **Convert** the result: `to_polars()`, `to_pandas()`, `to_records()`, `to_csv()`, or `tabulate()`.

### List

A `list_` method returns a `Listing`: a value you keep, print, slice, and pass to a setter.
Patterns are regular expressions, matched without regard to case.

```python
products = h.list_products(patterns=r"acs/acs5\)")
print(products)
```

`list_products()` keeps the products of the helper's years.
A listing prints as a table; `products.names` gives the names, and `products.to_dicts()` a dictionary per record.

### Set

A setter takes what to select: a listing, a slice of one, records, or names.
It checks what it is given against the Census metadata at once.

```python
h.set_products(products)        # the listing above
h.set_geos("050")               # counties, by summary level
h.set_variables("B01001_001E")  # total population
```

A setter never falls back on "the last listing": `set_products()` with no argument raises `SelectionError`.
Setters return the helper, so they chain: `h.set_products("acs/acs5").set_geos("050")`.
A product can be named as `"acs/acs5@2023"`, by its full title, or by its dataset path, `"acs/acs5"`, which means that dataset in each of the helper's years.

When a setter raises, the selection is left as it was, and `plan()`, `get_data()` and `start()` refuse to run until a setter of that kind succeeds or you call `dismiss_failed_edit()`.
So a notebook cell cannot fetch the earlier selection by mistake.

`set_groups()` selects whole groups and clears the selected variables.
A name missing from one of several selected products raises, unless you pass `where_available=True`.

`describe_groups()` shows a group's variables as the indented hierarchy of their labels.

### Preview

`plan()` returns the plan a run would carry out, without fetching the data.

```python
plan = h.plan(within={"state": "10"})
print(plan.summary().data_requests)
```

`within` says where: `"us"` (the default), a mapping of parent levels to codes such as `{"state": "10"}` or `{"state": "10", "county": ["001", "003"]}`, or a list of such mappings.
A scope that fits none of the selected levels raises `ScopeError`.

### Get

`get_data()` runs the query and returns a `Result`, or raises.

```python
result = h.get_data(within={"state": "10"})
```

By default, `get_data()` prints what it is doing as it goes; make the helper with `reporter=None` for silence, or pass `verbose=True` for a line per request.
`max_workers` (25) is the most requests a run may have in flight at once, `retries` (3) how many times a failed request is sent again, and `timeout` (30) the seconds a request may go without receiving a byte.
`include_names=True`, `include_geoids=True` and `include_attributes=True` add the place names, the geographic identifiers and the attribute columns, such as margins of error.

### The result

A result holds one set per product and geography level (and per group, when you select groups).
Each set has its columns, its rows and its state.

```python
print(result)                       # sets, rows, complete or not
first = result[0]                   # the first set
print([c.name for c in first.columns], first.n_rows, first.state)
print(result.column_names)          # every column, across the sets
print(result.complete, result.coverage.summary().rows)
```

`result.failures` lists what could not be fetched, one record per failure, with the request, the status and the reason.
`result.notices` holds remarks on what arrived, such as a column whose values did not fit the type its metadata declared.
`result.coverage` accounts for every part of the request: answered, empty, or unresolved.

`include_geometry=True` is accepted, but a run does not fetch boundaries yet: the rows come back without them, which makes the result incomplete.

### Convert

```python
df = result.to_polars(concat=True)    # one Polars frame
frames = result.to_pandas()           # a list of pandas frames, one per set
rows = list(result.to_records())      # a dictionary per row
info = result.to_csv("delaware.csv")  # writes the file, returns what it wrote
```

- `concat=True` stacks the sets into one frame; without it, you get a list with one frame per set.
- `typed=True`, the default, gives each column the type of its variable (integers, decimals or text) and keeps codes such as `"001"` as text; `typed=False` gives every cell as the text the API sent.
- `sentinels="null"` replaces the Census Bureau's "no figure" codes in the American Community Survey's tables, such as `-666666666`, with nulls in numeric columns; the default, `"keep"`, leaves them.

Each row starts with the context columns `product`, `vintage`, `sumlev` and `desc`; pass `context=False` to leave them out.

### Tabulate

`tabulate()` makes a Stata-style frequency table, optionally weighted, stratified and filtered:

```python
table = result.tabulate("county", weight_var="B01001_001E")
print(table)
```

Here, each county's share of Delaware's population.
`strat_by` names a column to stratify by, `where` takes conditions such as `"B01001_001E > 200000"`, and `weight_div` divides the weights (for pooled years of microdata).
The returned `Tabulation` prints as a table and has `to_polars()` and `to_pandas()`.

---

## Incomplete results

By default (`strict="all"`), `get_data()` raises `IncompleteResultError` when anything asked for is missing.
What did arrive is on the error as `.result`:

```python
from cendat import IncompleteResultError

try:
    two_states = h.get_data(within={"state": ["10", "44"]})
except IncompleteResultError as err:
    two_states = err.result
    for failure in two_states.failures:
        print(failure["kind"], failure["status"], failure["reason"])

partial = two_states.to_polars(concat=True, allow_incomplete=True)
```

A conversion of a set that lacks data raises `IncompleteResultError` too, unless you pass `allow_incomplete=True`.
`strict="data"` raises only for missing data, not for missing boundaries; `strict="none"` never raises for what is missing.
An error in the request itself, such as an unknown name, a scope that does not fit, or a missing key, always raises.

---

## Saving queries and results

A query is what the selection describes. Save it, load it, and run it again:

```python
from cendat import load_query

query = h.query(within={"state": "10"})
query.save("delaware-query.json")

again = load_query("delaware-query.json")
with CenDatHelper.from_query(again, key=os.environ.get("CENSUS_API_KEY")) as h2:
    rerun = h2.get_data()
```

`query.to_python()` writes the query as a Python script that rebuilds it and runs it.
The script reads the key from `CENSUS_API_KEY` and never holds one.

```python
print(query.to_python())
```

A result saves to a folder, and loads without the helper or the API:

```python
from cendat import load_result

result.save("delaware-result")
loaded = load_result("delaware-result")
```

---

## Running in the background

`get_data()` blocks until the run ends; `Ctrl-C` cancels it.
To keep a notebook responsive, `start()` returns the run's handle at once:

```python
run = h.start(within={"state": "10"})
print(run.state.name)   # where the run is
result = run.result()   # waits for the end
```

`run.wait()` waits without taking the result, and `run.cancel()` asks the run to stop.
`run.result()` returns the result even when something is missing: check `result.complete`.

---

## Closing a helper

A helper holds threads and the key until it is closed.
Call `h.close()` when you are done, or use the helper in a `with` block, which closes it at the end:

```python
with CenDatHelper(years=2023, key=os.environ.get("CENSUS_API_KEY")) as h:
    h.set_products("acs/acs5").set_geos("040").set_variables("B01001_001E")
    states = h.get_data()   # every state
```

A result stays readable after its helper is closed.
A helper is for one thread at a time; `clone()` gives another helper with the same selection for another thread.

---

## Next steps

- **[Migrating from 0.9](migration.md)** – What changed in 1.0, and what replaces each call
- **[Tutorials](tutorials.md)** – Walkthroughs of common tasks
- **[API Reference](reference/core.md)** – Every class and function the package exports

---

## Links

- [GitHub Repository](https://github.com/mostlyunoriginal/cendat)
- [Developer Blog](https://mostlyunoriginal.github.io/posts.html#category=cendat)
