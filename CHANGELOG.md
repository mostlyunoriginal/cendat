# Changelog

All notable changes to `cendat` are recorded in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## 0.8.2 (unreleased)

This release fixes defects in 0.8.1 and keeps the same public API.
Some results can differ from 0.8.1, because some queries that used to return
wrong or incomplete data now report the problem instead.
Read "Changed" before you upgrade a script that worked on 0.8.1.

### Security

- The API key no longer appears in printed output.
  In 0.8.1 a failed request could print the query parameters, key included.
- The API key no longer appears in exceptions raised by `cendat`.
  This covers the exception message and the request and response URLs it carries.
- The API key is sent only to `https://api.census.gov`.
  Requests to other hosts, such as TIGERweb, never carry it.
- Redirects are not followed.
  A redirect is reported as a failure, naming its target without the query string.
- Catalog access URLs are checked.
  Only URLs under `api.census.gov/data/` are accepted, and they are always used over https.
  In 0.8.1 any URL that contained the text `api.census.gov/data` was accepted.
- Known residual: if you enable DEBUG logging for `urllib3`, `urllib3` itself logs
  request paths, and those include the API key.
  Leave that logger at INFO or above when a key is loaded.

### Fixed

- `to_polars(destring=True)` and `tabulate()` raised an error on current Polars.
  They work again.
- Product titles ended in the full access URL, such as
  `(https://api.census.gov/data/2023/acs/acs5)`.
  They end in the short path again, such as `(2023/acs/acs5)`,
  so patterns like `r"acs/acs5\)"` match again.
- `get_data(include_geometry=True)` crashed with `UnboundLocalError` when the TIGERweb
  list of map servers or of layers could not be fetched.
  Geometry is now skipped for that request, with a message, and data retrieval continues.
- A failed TIGERweb layer lookup could reuse the layers found for a previous geography level.
  It no longer does.
- A TIGERweb error reply no longer crashes `get_data` with `KeyError`.
- A request the API rejected, such as one naming an unknown variable,
  used to look like an empty result. It is now reported with the API's own message.
- Requests that still failed after the last retry were dropped without notice.
  They are now reported.
- When only a few requests in a batch failed with a server error, they were never retried.
  They are now retried.
- A reply that was not valid JSON was treated as "no data". It is now reported.
- A missing or invalid API key used to produce an empty result with no error.
  It is now reported as a missing or invalid key, with advice on how to load one.
  It is not retried.
- A failed lookup of parent geographies meant some data calls were never made, without notice.
  It is now reported.
- After a failed `set_products`, `set_geos`, `set_groups` or `set_variables` call,
  `get_data` could run the previous selection instead. It now refuses to run.
- A `within` value with an unrecognized string or key ran as a nationwide query.
  It is now rejected.
- Repeated codes in `within`, such as `{"state": ["08", "08"]}`, returned duplicate rows.
  Each distinct call is now made once.
- With `include_geometry=True` and states selected, a nationwide query repeated the
  calls for every other selected geography level once per state. It no longer does.
- Replies whose columns arrived in a different order were stacked under the wrong columns.
  They are now realigned by column name.
  A reply with different columns is reported and not stacked.
- `get_data(max_workers=None)` raised an error on the first retry. It no longer does.
- Retries could use more threads than `max_workers` allowed. They no longer do.
- The message for a summary level that has no geometry said it "is currently supported".
  It now says it "is not currently supported".

### Added

- `CenDatResponse.failures`: a list with one dict for each request that did not end as data
  or as an empty result confirmed by the API.
  Each dict has the keys `stage`, `kind`, `url`, `params`, `status`, `reason`,
  `product`, `vintage` and `sumlev`. It never contains the API key.
- `CenDatResponse.complete`: `True` only when `failures` is empty.
- `CenDatHelper.failures`: the failures of the last `get_data` run.
  Use it after `get_data(in_place=True)`, which returns no response object.
- When a run is incomplete, `get_data` prints one line per distinct reason, with a count,
  and ends with a line saying that the result is incomplete.
- Setters now name the values they did not recognize.
  For example, `set_variables(["B01001_001E", "TYPO"])` sets the known variable
  and warns that `'TYPO'` was not found.

Checking a result:

```python
response = cdh.get_data()
if not response.complete:
    for failure in response.failures:
        print(failure["stage"], failure["status"], failure["reason"])
```

### Changed — behavior you may notice

- `get_data` refuses to run after a failed `set_products`, `set_geos`, `set_groups`
  or `set_variables` call. It prints why and returns an empty, incomplete response.
  To clear this, call the same setter again with valid values.
  `set_products` also clears it for every setter, because it starts a new selection.
  `set_groups` also clears it for `set_variables`.
- A `within` string other than `"us"` is rejected, where 0.8.1 ran it as a nationwide query.
  `"us"` is now accepted in any case, such as `"US"`.
- A `within` key that does not apply to any selected geography level is rejected,
  where 0.8.1 ignored it and ran a broader query.
  Only the rejected clause is skipped. Other clauses in a list still run,
  and the result is marked incomplete.
- Repeated codes no longer repeat rows. If your script removed duplicates itself,
  or relied on the row count, check it.
- With `include_attributes=True`, attribute columns are requested in sorted order.
  The column order is now the same on every run, but it may differ from what you saw before.
- Retryable failures (HTTP 429, 500, 502, 503 and 504, and connection errors) are always
  retried, up to `max_retries`, whatever share of the batch failed.
  A run with intermittent failures can therefore take longer than on 0.8.1.
  The number of threads is still halved only when more than 10% of a batch failed.
- Product titles end in the short path again, such as `(2023/acs/acs5)`.
  If you changed a pattern to match the full URL on 0.8.1, change it back.
- The `url` of a product is always https, such as `https://api.census.gov/data/2023/acs/acs5`.
  Catalog entries whose access URL is not under `api.census.gov/data/` are no longer listed.
- The message when no key is loaded now says that data queries need a key.
  The Census API currently redirects keyless data queries to a "Missing Key" page.
  You can still list products, geographies, groups and variables without a key.
- A data reply of HTTP 200 that is not valid JSON is now a failure, and the result is
  marked incomplete. In 0.8.1 it was treated as "no data" with an explanatory note.
- Some results are now marked incomplete where 0.8.1 said nothing:
  a query that could not be planned, a `within` clause that was rejected,
  and geometry that was requested but not fetched
  (for microdata, for an unsupported summary level, or when TIGERweb has no matching layer).
  The data that could be fetched is still returned.
- A query for which no parameters or API calls could be built now returns a response
  whose `failures` names the reason.
- Any redirect is reported as a failure, including on metadata calls such as
  `list_products`. In 0.8.1 redirects were followed.
- `cendat[polars]` and `cendat[all]` require Polars 1.22 or later.
  `tabulate()` fails on older Polars.
- `cendat` requires `requests` 2.27 or later. 0.8.1 declared no minimum.

### Known limitations in 0.8.x

These defects are known and are not fixed in 0.8.2.

- `to_gpd()` raises `KeyError` when the data has no `GEO_ID` column.
  Request it with `include_geoids=True` (which `include_geometry=True` turns on).
- `to_gpd()` leaves out a result set entirely when its geometry is missing,
  even with `join_strategy="left"`.
- `to_gpd()` can repeat data rows when the geometry contains the same `GEOID` more than once.
- `tabulate()` on the pandas backend leaves rows with a missing group value out of the table
  but keeps them in the totals, so percentages may not add up to 100.
  The Polars backend keeps those rows as their own group.
- `destring=True` treats zero-padded codes inconsistently:
  `"10"` becomes the number `10`, `"000"` becomes `0`, but `"01"` stays text.
  Pass `schema_overrides` (Polars) or `dtypes` (pandas) to fix the type of code columns.
- Converting a response to a DataFrame can change the raw result stored on the response:
  repeated column names are removed from it.
- The `vintage` column shows only the first year of a multi-year vintage.
- The API accepts at most 50 variables in one query.
  A larger selection is rejected by the API. This is now reported, but the query is not
  yet split into smaller ones for you.
- Overlapping scopes, such as a state together with one of its own counties,
  can return the same geography twice.
- If a server error, such as HTTP 429 or 503, interrupts the lookup of parent geographies,
  that lookup is not retried. The failure is reported, and the data calls beneath it
  are not made.

### Looking ahead

The next major release, 1.0, will change the public API.
To stay on the current API, pin `cendat` below 1.0:
`pip install "cendat<1"`, or `dependencies = ["cendat<1"]` in `pyproject.toml`.
The 0.8.x series will receive critical fixes for a period to be announced.

## Earlier versions

Changes before 0.8.2 are recorded in the repository's commit history.
