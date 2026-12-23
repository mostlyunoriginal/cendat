# Migrating from 0.9

This guide is for scripts and notebooks written for `cendat` 0.8 or 0.9.
It covers what changed in 1.0.
For what changed between 0.8 and 0.9, read the [changelog](https://github.com/mostlyunoriginal/cendat/blob/main/CHANGELOG.md).

---

## What changed, and why

**The helper raises instead of printing.**
In 0.9, a setter given a name that did not exist printed a warning, and `get_data` printed its failures.
In 1.0, a call that cannot do what you asked raises an exception, a subclass of `CendatError`, and changes nothing.
A progress report still prints during `get_data`; `reporter=None` turns it off.

**Setters take what you pass.**
In 0.9, `set_products()` with no argument set whatever the last `list_products()` call had found.
That listing was hidden state: what a setter selected depended on the calls made before it.
In 1.0, a listing is a value: keep it in a variable and pass it, or pass names.

**`get_data` returns a result or raises.**
In 0.9, a run with failures returned a response whose `complete` was `False`, and `in_place=True` returned `None`.
In 1.0, `get_data` returns a result or raises: `IncompleteResultError` when something you asked for is missing.
The partial result is on the exception. `strict` decides what counts as missing.

**Numbers are typed by column.**
In 0.9, `destring=True` guessed each cell's type from its text.
In 1.0, each column takes the type its variable's metadata gives: estimates are integers or decimals, and codes such as `"001"` stay text.
`typed=False` gives every cell as the text the API sent.

**One result type.**
What `get_data` returns, what a run started with `start()` ends with, and what `load_result` reads are the same type, `Result`.
`CenDatResponse` is another name for it.

**Python 3.11.**
1.0 needs Python 3.11 or later.
On Python 3.9 and 3.10, `pip install cendat` installs the latest 0.9 release, which keeps working.

---

## Every 0.9 operation and what replaces it

### The helper

| 0.9 | 1.0 | Notes |
|---|---|---|
| `CenDatHelper(years=None, key=None)` | `CenDatHelper(years=None, key=None, *, engine=None, reporter=...)` | `years` takes an int or any iterable of ints. `reporter=None` is silent. |
| `helper["products"]`, `["geos"]`, `["groups"]`, `["variables"]`, and the attributes of the same names | `helper.products`, `.geos`, `.groups`, `.variables` | Tuples of records, one per item, in place of lists of dicts. `record.to_dict()` gives a dict, with new field names. A helper cannot be indexed with `[]`. |
| `helper.years`, a sorted list or `None` | `helper.years`, a sorted tuple | Years filter `list_products()` and expand a dataset path given to `set_products()`. A product named in full, by title or as `"acs/acs5@2022"`, is selected whatever the years. |
| `helper["params"]`, `.params`, `["n_calls"]`, `.n_calls`, `.call_type` | `helper.plan(...)` and its `summary()` | `plan(...).summary().data_requests` counts the data requests. `plan()` needs a key. |
| `helper.failures` | `result.failures` | The helper holds no results. |
| `set_years(years)` prints, returns `None`, and raises `TypeError` | `set_years(years)` returns the helper and raises `QueryError` | Takes an int or any iterable of ints. |
| `load_key(key=None)`; `None` keeps the old key and prints a warning | `load_key(key)`; `clear_key()` removes the key | An empty or malformed key raises `CredentialError`. A key is 32 to 128 letters and digits. |
| `list_products(years, patterns, to_dicts, logic, match_in)` | `list_products(years=None, patterns=None, *, logic="all", match_in="title")` returns a `Listing` | `to_dicts` is gone: iterate the listing for records, or use `.names` or `.to_dicts()`. `.names` are the titles, which end in the path in parentheses, such as `(2023/acs/acs5)`. |
| `set_products(titles=None)` | `set_products(products=None, *, where_available=False)` | Takes a listing, records, references, full titles, `"acs/acs5@2023"`, or a dataset path such as `"acs/acs5"` (that dataset in each of the helper's years). The keyword `titles` is now `products`. |
| `list_geos(to_dicts, patterns, logic)` | `list_geos(patterns=None, *, logic="all")` returns a `Listing` | The first positional argument is now `patterns`. `.names` gives the sorted summary levels, 0.9's default return. Levels without a summary level, which 0.9 left out, are listed and can be selected by name or by record. |
| `set_geos(values=None, by="sumlev")` | `set_geos(values=None, by="sumlev", *, where_available=False)` | A value that matches several levels of one product, such as `"county"` with `by="desc"`, raises `SelectionError` listing them; 0.9 selected all of them. Select one by its record or its `LevelRef`. |
| `list_groups(to_dicts, patterns, logic, match_in)` | `list_groups(patterns=None, *, logic="all", match_in="description")` returns a `Listing` | |
| `set_groups(names=None)` | `set_groups(names=None, *, where_available=False)` | Clears the selected variables, as before, and makes whole groups the request. Several groups of one product are now one result set each; 0.9 refused them unless variables were set. |
| `describe_groups(groups=None)` prints | `describe_groups(groups=None)` returns a `GroupDescription` | It prints as the same indented hierarchy. |
| `list_variables(to_dicts, patterns, logic, match_in, groups)` | `list_variables(patterns=None, *, logic="all", match_in="label", groups=None)` returns a `Listing` | |
| `set_variables(names=None)` | `set_variables(names=None, *, where_available=False)` | Names are no longer limited to the selected groups. The selected groups stay, as a filter for `list_variables()`. |
| `set_products()`, `set_geos()`, `set_groups()`, `set_variables()` with no argument | Removed: pass the listing, records or names | `products = h.list_products(...)`, then `h.set_products(products)`. With no argument, a setter raises `SelectionError`. |
| Setting products reset the geographies, groups and variables | Only the levels, groups and variables of products no longer selected are dropped | |
| `logic=all` / `logic=any` (the built-in functions) | `logic="all"` / `logic="any"` | The built-in functions are still accepted. |
| A setter given bad input printed, cleared that selection and marked it failed; `get_data` then refused to run | A setter given bad input raises and changes nothing; `query()`, `plan()`, `start()` and `get_data()` refuse to run until a setter of that kind succeeds or `dismiss_failed_edit()` is called | |
| `copy.deepcopy(helper)`, pickling a helper | `helper.clone()` | A helper cannot be copied or pickled: it holds a key. To keep a selection, save its query. |

### `get_data`

| 0.9 | 1.0 | Notes |
|---|---|---|
| `within="us"`, a dict, or a list of dicts | The same, or `Clause` objects; the default is `None` | A clause applies to the selected levels whose hierarchy holds every key it names. A selected level that no clause reaches is an error, `ScopeError`. `None` means `"us"`, or the scope of a query the helper was made from. |
| `max_workers=25` | `max_workers=25`, keyword-only | The most requests a run may have in flight at once. `None` is refused. |
| `timeout=30` | `timeout=30.0`, keyword-only | The seconds a request may go without receiving a byte. |
| `preview_only=True` | `helper.plan(...)` | |
| `include_names`, `include_geoids`, `include_attributes`, `include_geometry` | The same names, keyword-only | Names, identifiers or attributes that a product does not have are an error, not ignored. A run does not fetch boundaries yet: with `include_geometry=True`, the rows come back without them and the result is incomplete. |
| `in_place=True` | Removed | `get_data` always returns the result. |
| `verbose` | `verbose` | Adds a line per request to the progress report. |
| `auto_retry`, `max_retries`, `min_workers` | `retries=3` | `auto_retry=False` is `retries=0`. `min_workers` has no equivalent. |
| Returned `None` with `in_place=True`, and otherwise a response whose `complete` could be `False` | Returns a `Result`, or raises | By default (`strict="all"`) a result that lacks anything asked for raises `IncompleteResultError`, with the result as `.result`. `strict="data"` raises only for missing data, `strict="none"` never for what is missing. A key the API refused raises `CredentialError` under every `strict`. |
| A second thread calling `get_data` on the same helper waited for the first | Each call is its own run, and none waits on another | A helper is for one thread at a time: give each thread its own `clone()`, or use `start()`. |

### The response

| 0.9 | 1.0 | Notes |
|---|---|---|
| `CenDatResponse(data)` | Not constructed directly | A result comes from `get_data()`, `start()` or `load_result()`. `CenDatResponse` is the same type as `Result`, for `isinstance` checks. |
| `response[i]`, a dict (`product`, `vintage`, `sumlev`, `desc`, `schema`, `data`, ...) | `result[i]`, a `ResultSet` | `.target` (what it answers), `.columns`, `.n_rows`, `.state`, `.page(start, stop)` for rows. |
| `response._data` | Removed | Read rows with the conversions, or with a set's `page()`. |
| `response.all_columns`, a set | `result.column_names`, a tuple in order | |
| `response.failures`, `response.complete` | `result.failures`, `result.complete` | Each failure is a read-only mapping. Its `product` is now `"acs/acs5@2023"` and its `vintage` an int; `level`, `work_id`, `attempts` and `retryable` are new. `data_complete`, `coverage` and `notices` are new. |
| `response[i]["names"]`, `["labels"]`, `["values"]`, `["types"]`, `["attributes"]`, `["group_name"]`, `["url"]`, `["geometry"]` | `result[i].columns`, `.target`, `.geometry` | Each column carries its label, concept, group, declared and effective type, value labels and the variable it is an attribute of. |
| `repr(response)` | `repr(result)` | A summary: sets, rows, complete or not. |
| `to_polars(schema_overrides, concat, destring)` | `to_polars(*, concat=False, typed=True, schema_overrides=None, context=True, sentinels="keep", sets=None, allow_incomplete=False)` | Every argument is keyword-only. Numbers are typed by default; `destring` is gone. The context columns `product`, `vintage`, `sumlev` and `desc` come first: `product` is the dataset path, such as `"acs/acs5"`, and `vintage` an integer. A set with no rows is an empty frame (0.9 left it out). A missing package raises `ConversionError` (0.9 returned `[]`). |
| `to_pandas(dtypes, concat, destring)` | `to_pandas(*, concat=False, typed=True, dtypes=None, context=True, sentinels="keep", sets=None, allow_incomplete=False)` | As for `to_polars`. |
| `to_gpd(dtypes, destring, join_strategy="left")` | `to_geopandas(...)` | Not available in 1.0 yet: it raises `ConversionError`. |
| `tabulate(*variables, strat_by, weight_var, weight_div, where, logic, digits)` | `tabulate(*variables, strat_by=None, weight_var=None, weight_div=None, where=None, logic="all", digits=1, sets=None, allow_incomplete=False, ...)` | Returns a `Tabulation`, which prints as the table. `weight_div` may be fractional. `logic` takes `"all"` or `"any"`; the built-in functions still work. |
| `OPERATOR_MAP`, `ALLOWED_OPERATORS` | Removed | |

### The package

| 0.9 | 1.0 |
|---|---|
| `import cendat.CenDatHelper` or `import cendat.CenDatResponse` as modules | `from cendat import CenDatHelper, CenDatResponse`; the modules are gone, and importing them raises `ModuleNotFoundError` |
| Extras `[pandas]`, `[polars]`, `[geopandas]`, `[all]` | The same names, each with a minimum version |
| Status lines printed with symbols | A progress report from `get_data`, in plain lines; `reporter=None` for silence |
| A pickled helper | Not supported; save the query instead |
| Python 3.9 and 3.10 | Python 3.11 or later; `cendat<1` stays installable |

### New in 1.0

- `Listing`, the value a `list_` method returns.
- `codes()`, the codes of one geography level, such as the counties of a state.
- `plan()`, a preview of the requests; `start()` and its run handle.
- Saved queries (`query.save()`, `load_query()`, `CenDatHelper.from_query()`) and `Query.to_python()`, the query as a script.
- Saved results (`result.save()`, `load_result()`).
- `where_available`, `strict`, `clone()`, `close()` and the helper as a context manager.
- `to_records()` and `to_csv()`, which need no optional package.

---

## Before and after

The 0.9 code below is shown as it was written; it does not run on 1.0.
On each side, the examples continue from the quick start: they use its helper, `cdh` in 0.9 and `h` in 1.0.

### The quick start

0.9:

<!-- not run: 0.9 code, which 1.0 no longer runs -->
```python
from cendat import CenDatHelper

cdh = CenDatHelper(years=[2023], key="your-api-key")
cdh.list_products(patterns=r"acs/acs5\)")
cdh.set_products()
cdh.set_geos(["050"])
cdh.set_variables(["B01001_001E"])
response = cdh.get_data(within={"state": "10"})
df = response.to_polars(concat=True, destring=True)
```

1.0:

```python
import os

from cendat import CenDatHelper

h = CenDatHelper(years=2023, key=os.environ.get("CENSUS_API_KEY"))
products = h.list_products(patterns=r"acs/acs5\)")
h.set_products(products)
h.set_geos("050")
h.set_variables("B01001_001E")
result = h.get_data(within={"state": "10"})
df = result.to_polars(concat=True)
```

The listing is passed to `set_products`, and `destring` is gone: `B01001_001E` is already an integer column.

### A preview

0.9:

<!-- not run: 0.9 code, which 1.0 no longer runs -->
```python
cdh.get_data(within={"state": "10"}, preview_only=True)
print(cdh["n_calls"])
```

1.0:

```python
plan = h.plan(within={"state": "10"})
print(plan.summary().data_requests)
```

### An incomplete result

0.9:

<!-- not run: 0.9 code, which 1.0 no longer runs -->
```python
response = cdh.get_data(within={"state": ["10", "44"]})
if not response.complete:
    for failure in response.failures:
        print(failure["kind"], failure["reason"])
```

1.0:

```python
from cendat import IncompleteResultError

try:
    result = h.get_data(within={"state": ["10", "44"]})
except IncompleteResultError as err:
    result = err.result
    for failure in result.failures:
        print(failure["kind"], failure["reason"])
```

To check by hand instead, as in 0.9, pass `strict="none"` and read `result.complete`.
A conversion of a set that lacks data needs `allow_incomplete=True`.

### Choosing where with `within`

0.9:

<!-- not run: 0.9 code, which 1.0 no longer runs -->
```python
cdh.set_geos(["140"])
response = cdh.get_data(within=[{"state": "10"}, {"state": "44", "county": "007"}])
```

1.0:

```python
h.set_geos("140")
result = h.get_data(within=[{"state": "10"}, {"state": "44", "county": "007"}])
```

The same shapes work: here, every tract of Delaware and the tracts of one county of Rhode Island.
A `within` that reaches none of the selected levels raises `ScopeError`.

### A group

0.9:

<!-- not run: 0.9 code, which 1.0 no longer runs -->
```python
cdh.set_geos(["050"])
cdh.set_groups("B19013")
cdh.describe_groups()
response = cdh.get_data(within={"state": "10"})
```

1.0:

```python
h.set_geos("050")
h.set_groups("B19013")
print(h.describe_groups())
result = h.get_data(within={"state": "10"})
```

`describe_groups()` returns the description, which prints as the hierarchy of the group's variables.

### A weighted tabulation

0.9:

<!-- not run: 0.9 code, which 1.0 no longer runs -->
```python
cdh = CenDatHelper(years=[2022], key="your-api-key")
cdh.list_products(patterns=r"acs/acs1/pums\)")
cdh.set_products()
cdh.set_geos("795")
cdh.set_variables(["AGEP", "SEX", "PWGTP"])
response = cdh.get_data(within={"state": "10"})
response.tabulate("SEX", weight_var="PWGTP", where="AGEP > 17")
```

1.0:

```python
pums = CenDatHelper(years=2022, key=os.environ.get("CENSUS_API_KEY"))
pums.set_products(pums.list_products(patterns=r"acs/acs1/pums\)"))
pums.set_geos("795")    # public use microdata areas
pums.set_variables(["AGEP", "SEX", "PWGTP"])
people = pums.get_data(within={"state": "10"})
table = people.tabulate("SEX", weight_var="PWGTP", where="AGEP > 17")
print(table)
```

`tabulate()` returns a `Tabulation`; print it for the table, or call `table.to_polars()` for a frame.

### Several years

0.9:

<!-- not run: 0.9 code, which 1.0 no longer runs -->
```python
cdh.list_products(years=[2022, 2023], patterns=r"acs/acs5\)")
cdh.set_products()
cdh.set_geos(["050"])
cdh.set_variables(["B01001_001E"])
response = cdh.get_data(within={"state": "10"})
df = response.to_polars(concat=True, destring=True)
```

1.0:

```python
h.set_years([2022, 2023])
h.set_products("acs/acs5")       # the dataset, in each of the years
h.set_geos("050")
h.set_variables("B01001_001E")
result = h.get_data(within={"state": "10"})
df = result.to_polars(concat=True)
by_year = result.tabulate("county", strat_by="vintage", weight_var="B01001_001E")
```

Each year is a set of the result; `concat=True` stacks them, and the `vintage` column, an integer, tells them apart.
