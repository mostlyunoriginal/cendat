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
  This covers the exception message, the request and response URLs it carries,
  and the exceptions chained to it.
- The key is removed wherever it appears in plain text, in any letter case, and percent-encoded.
  Failure records are cleaned at any depth, for example inside a `within` dict in `params`.
- The API key is sent only to `https://api.census.gov`.
  Requests to other hosts, such as TIGERweb, never carry it.
- Redirects are not followed.
  A redirect is reported as a failure, naming its target without the query string.
- Catalog access URLs are checked.
  Only URLs under `api.census.gov/data/` are accepted, and they are always used over https.
  In 0.8.1 any URL that contained the text `api.census.gov/data` was accepted.
- Geography codes taken from an API reply are checked before they are used in another request.
  A code must be 1 to 12 letters or digits, and must not be the API key.
  A value that fails the check is not used. It is reported without being repeated.
- With `include_geometry=True`, codes from `within` are checked the same way
  before they are placed in a TIGERweb query.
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
- A failure while fetching geometry also discarded the data, and `get_data` returned
  an empty response. The data is now kept, and the geometry failure is reported.
- An explicit `"*"` in `within`, such as `{"state": "06", "county": "*"}`, could be sent
  to TIGERweb as a code, so no geometry matched. It now means every value.
- Geometry could contain the same feature more than once, and `to_gpd()` then repeated
  data rows. Each feature is now kept once per result set, matched by `GEOID`.
- A request the API rejected, such as one naming an unknown variable,
  used to look like an empty result. It is now reported with the API's own message.
- Requests that still failed after the last retry were dropped without notice.
  They are now reported.
- When only a few requests in a batch failed with a server error, they were never retried.
  They are now retried.
- A reply that was not valid JSON was treated as "no data". It is now reported.
- A data reply that was not a usable table, such as an error object, JSON `null`,
  a row shorter than the header, or a table without a requested column,
  could be used as data or as an empty result. It is now reported, and none of its rows are used.
- A missing or invalid API key used to produce an empty result with no error.
  It is now reported as a missing or invalid key, with advice on how to load one.
  It is not retried.
- A failed lookup of parent geographies meant some data calls were never made, without notice.
  It is now reported.
- When the geography, group or variable metadata of one of several selected products
  could not be fetched or was unusable, that product dropped out of the query without notice.
  It is still left out, but `get_data` now reports it.
- With groups set and no variables, each group's variables were matched to a product
  by list position. With several products this could use another product's variables
  or raise `IndexError`. They are now matched by product.
- After a failed `set_products`, `set_geos`, `set_groups` or `set_variables` call,
  `get_data` could run the previous selection instead. It now refuses to run.
- An argument-less `set_geos()`, `set_groups()` or `set_variables()` could set a listing
  left over from a failed `list_...` call or from previously selected products.
  It now fails instead.
- A `within` value with an unrecognized string or key ran as a nationwide query.
  It is now rejected.
- An empty or missing code in `within`, such as `{"county": ""}` or `{"county": None}`,
  and an empty `within` list could run as a wildcard or a nationwide query.
  They are now rejected.
- A tuple of codes in `within`, such as `{"state": ("06", "08")}`, now behaves like the same list.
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
  or as an empty result confirmed by the API, and for each part of the query that could not
  be planned.
  Each dict has the keys `stage`, `kind`, `url`, `params`, `status`, `reason`,
  `product`, `vintage` and `sumlev`. It never contains the API key.
  - `stage` is `planning` (never became a request), `discovery` (lookup of parent
    geographies), `data` or `geometry`.
  - `kind` for a failed request is `connection_error`, `server_error`, `http_error`,
    `redirect`, `missing_key`, `invalid_key`, `malformed_reply`, `unexpected_status`
    or `error_object` (a TIGERweb error reply).
  - `kind` for a reply that failed a check is `schema_mismatch`, `invalid_code`
    or `incomplete_geometry`.
  - `kind` for a part of the query that was not planned is `failed_selection`,
    `no_parameters`, `no_calls`, `invalid_scope`, `metadata_unavailable`, `unknown_name`,
    `missing_dependency`, `geometry_unsupported` or `geometry_unavailable`.
  - `kind` is `exception` for an unexpected error.
- `CenDatResponse.complete`: `True` only when `failures` is empty.
- `CenDatHelper.failures`: the failures of the last `get_data` run.
  Use it after `get_data(in_place=True)`, which returns no response object.
- When a run is incomplete, `get_data` prints one line per distinct reason, with a count,
  and ends with a line saying that the result is incomplete.
- Setters now name the values they did not recognize.
  For example, `set_variables(["B01001_001E", "TYPO"])` sets the known variable
  and warns that `'TYPO'` was not found.

`CenDatResponse(data)` is constructed as in 0.8.1. Its `failures` starts empty,
and `get_data` fills it.

Checking a result:

```python
response = cdh.get_data()
if not response.complete:
    for failure in response.failures:
        print(failure["stage"], failure["status"], failure["reason"])
```

### Changed — behavior you may notice

- `get_data` refuses to run after a failed `set_products`, `set_geos`, `set_groups`
  or `set_variables` call, including one that raised an exception.
  It prints why and returns an empty, incomplete response.
  - A failed setter also clears its own selection and the selections that depend on it.
    A failed `set_products` clears the products, geographies, groups and variables.
    A failed `set_groups` clears the groups and variables.
  - To lift the refusal, call the same setter again with valid values.
    A successful `set_products` lifts it for every setter, because it starts a new selection.
    A successful `set_groups` also lifts it for `set_variables`,
    and a successful `set_variables` also lifts it for `set_groups`.
- A successful `set_products` empties the listings made by `list_geos`, `list_groups`
  and `list_variables`. After you switch products, call the `list_...` method again
  before an argument-less `set_geos()`, `set_groups()` or `set_variables()`.
  A `list_...` call that fails, or that is given an invalid pattern or `match_in`,
  also empties its listing.
- A name given to a setter that matches nothing, such as a misspelled variable,
  is still skipped with a warning. Each later `get_data` now also records it as a failure
  of kind `unknown_name`, so the result is marked incomplete.
  This lasts until that setter succeeds again with every name matched,
  or until `set_products` starts a new selection
  (for `set_variables`, a successful `set_groups` also ends it).
- When the metadata of a selected product could not be fetched or was unusable,
  each later `get_data` records a failure of kind `metadata_unavailable`,
  and the result is marked incomplete.
  This lasts until that metadata is fetched successfully or `set_products` succeeds.
  Group metadata counts only when groups are set and no variables are.
- A `within` string other than `"us"` is rejected, where 0.8.1 ran it as a nationwide query.
  `"us"` is now accepted in any case, such as `"US"`.
- A `within` key that does not apply to any selected geography level is rejected,
  where 0.8.1 ignored it and ran a broader query.
  So is a missing or empty code, such as `{"county": ""}`. Use `"*"` for every value.
  Only the rejected clause is skipped. Other clauses in a list still run,
  and the result is marked incomplete.
- `within=[]` is rejected, because it names no scope. Use `"us"` for the whole country.
- Repeated codes no longer repeat rows. If your script removed duplicates itself,
  or relied on the row count, check it.
- When `within` names more than one scope, such as a list of dicts or a list of codes,
  a row of aggregate data that is identical in every column to a row already in the same
  result set is dropped. A line says how many, such as
  ``ℹ️ Dropped 3 duplicate rows: overlapping `within` clauses returned the same geography more than once.``
  Microdata is never de-duplicated.
- With `include_attributes=True`, attribute columns are requested in sorted order.
  The column order is now the same on every run, but it may differ from what you saw before.
- Retryable failures (HTTP 429, 500, 502, 503 and 504, and connection errors) are always
  retried in batch passes, up to `max_retries` times, whatever share of the batch failed.
  A run with intermittent failures can therefore take longer than on 0.8.1.
  The number of threads is still halved only when more than 10% of a batch failed,
  and it never rises above `max_workers`.
- Retry messages and failure reasons say how many times a request was really sent.
  A connection error is reported as `(retry 1/3)` instead of `(attempt 1/3)`,
  and `Connection failed after 4 attempts` instead of `after 3 retries`.
  Batch retries are reported as `Batch retry 1/3` and `Maximum batch retries (3) exceeded`.
  A request that used up its retries has a reason such as
  `HTTP 503 server error; retries exhausted: sent 4 times over 4 batch passes`.
- A data reply is used only if it is an HTTP 200 JSON table: a header row of column names,
  rows as long as the header, and every column the query asked for.
  HTTP 204, or a table with a header and no rows, is an empty result.
  Any other reply is reported as a failure, and none of its rows are used.
  The rows of other requests are kept.
- Replies to the lookup of parent geographies are checked the same way,
  and must include the geography level that was looked up.
  HTTP 204, or a table with no rows, means that there are no geographies in that scope.
  When nothing else was planned and nothing failed, `get_data` then prints
  `ℹ️ The API reports no geographies in this scope; there is no data to fetch.`
  and returns an empty, complete response.
- Geometry is checked against the count TIGERweb reports.
  A count that is not a non-negative integer, or fewer distinct features than counted,
  is reported. The geometry received is still returned.
  No geometry problem discards the data.
- With `include_geometry=True`, a scope whose `within` names a level TIGERweb cannot
  filter by, or a code that is not 1 to 12 letters or digits, gets no geometry.
  This is reported, and the data for that scope is still fetched.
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
  a product left out because its metadata could not be used,
  a name given to a setter that matched nothing,
  geometry that was requested but not fetched
  (for microdata, for an unsupported summary level, or when TIGERweb has no matching layer),
  and geometry that arrived incomplete.
  The data that could be fetched is still returned.
- A query for which no parameters or API calls could be built now returns a response
  whose `failures` names the reason.
- `n_calls` is `0` after a `get_data` call that was refused or planned no API calls.
  In 0.8.1 it kept the count of an earlier run.
- `get_data` calls on one helper run one at a time.
  A call made from another thread while one is running waits for it to finish.
  Different helpers do not wait for each other.
- Any redirect is reported as a failure, including on metadata calls such as
  `list_products`. In 0.8.1 redirects were followed.
- `cendat[polars]` and `cendat[all]` require Polars 1.22 or later.
  `tabulate()` fails on older Polars.
- `cendat` requires `requests` 2.27 or later. 0.8.1 declared no minimum.
- Building `cendat` from its source distribution needs `hatchling` 1.19 or later.
  `pip` fetches it for you.

### Known limitations in 0.8.x

These defects are known and are not fixed in 0.8.2.

- `to_gpd()` raises `KeyError` when the data has no `GEO_ID` column.
  Request it with `include_geoids=True` (which `include_geometry=True` turns on).
- `to_gpd()` leaves out a result set entirely when its geometry is missing,
  even with `join_strategy="left"`.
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
  can still return the same geography twice in microdata, which is never de-duplicated,
  and in rows that differ in any column.
- Two selected summary levels with the same geography name (for example two levels
  both called `county`) can plan the same requests, so the same data is fetched
  and returned once for each level.
- If a server error, such as HTTP 429 or 503, interrupts the lookup of parent geographies,
  that lookup is not retried. The failure is reported, and the data calls beneath it
  are not made.
- Connection errors and timeouts are retried up to 3 times inside each request,
  in addition to the batch retries. A request can therefore be sent more times than
  `max_retries` suggests: up to 4 times in each batch pass.
  The messages and failure reasons state the real number.
- `load_key(None)` and `load_key("")` print a warning but do not clear a key loaded earlier.
  That key is still sent. To stop using it, create a new `CenDatHelper`.
- `get_data` waits for another `get_data` on the same helper, but `list_...` and `set_...`
  calls made from another thread while `get_data` runs are not synchronized with it.
  Do not change a helper's selection while it is fetching data.

### Looking ahead

The next major release, 1.0, will change the public API.
To stay on the current API, pin `cendat` below 1.0:
`pip install "cendat<1"`, or `dependencies = ["cendat<1"]` in `pyproject.toml`.
The 0.8.x series will receive critical fixes for a period to be announced.

## Earlier versions

Changes before 0.8.2 are recorded in the repository's commit history.
