# Changelog

All notable changes to `cendat` are recorded in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## 1.0.0 (unreleased)

### Changed

- `cendat` 1.0 requires Python 3.11 or later.
  The 0.9.x releases continue to support Python 3.9 and 3.10;
  on those versions, `pip install cendat` installs the latest 0.9.x release.
- The `pandas` and `geopandas` extras now declare minimum versions,
  pandas 2.1.2 and GeoPandas 1.0.0; the Polars minimum stays at 1.22.
- `import cendat` now gives the 1.0 API, and the 0.9 implementation is removed.
  The package root exports the helper (`CenDatHelper`, `STRICT_MODES`);
  results (`Result`, `ResultSet`, `CenDatResponse`, `Tabulation`, `load_result`, `archive_info`);
  queries (`Query`, `Clause`, `Options`, `Listing`, `Plan`, `ProductRef`, `LevelRef`, `load_query`);
  running (`Run`, `RunSettings`, `RetrySelector`, `Credential`);
  reporting (`Reporter`, `ConsoleReporter`, `GroupDescription`);
  and the exceptions, all subclasses of `CendatError`
  (`QueryError`, `QueryFileError`, `SelectionError`, `ScopeError`, `MetadataUnavailableError`,
  `CredentialError`, `PlanLimitError`, `IncompleteResultError`, `ConversionError`,
  `OperationCancelled`, `RunStateError`).
  Each name is imported when it is first used, so `import cendat` alone stays quick.
- The modules `cendat.CenDatHelper` and `cendat.CenDatResponse` are gone:
  `import cendat.CenDatHelper` raises `ModuleNotFoundError`.
  `from cendat import CenDatHelper, CenDatResponse` still works and gives the 1.0 names.
- `CenDatResponse` is now the type of what `get_data` returns, the same object as `Result`.
  It is for `isinstance` checks and cannot be constructed:
  a result comes from `get_data` or `load_result`.
- `cendat.__version__` gives the package's version.
- `Query.to_python()` gives a Python script that rebuilds the query and runs it.
  The script reads the key from `CENSUS_API_KEY` and never holds a key.
- The README, the documentation's home page and the reference describe the 1.0 API,
  and a new page, "Migrating from 0.9", lists every 0.9 operation and what replaces it,
  with before-and-after examples. The tutorial notebooks still show 0.9 calls.
- A preview (`plan()`) whose listing of places could not be read no longer returns a plan of nothing without a word:
  each such listing is a `plan.lookup_failed` warning, counted in `plan.summary().lookups_failed`,
  and a key the service refused, or demanded when none is loaded, raises `CredentialError`.
  The error of an incomplete result now counts the listings of places that could not be read.
- A typed read of a result fetched in many replies no longer parses every cell again:
  a column held as a dictionary of values converts each value once, and other text is read as whole numbers faster.
  At 500,000 rows and 20 columns, 13 of them numbers, `to_polars(concat=True)` takes 0.57 s instead of 3.4 s
  and `to_pandas(concat=True)` 0.69 s instead of 3.9 s, about what `typed=False` takes;
  a weighted `tabulate` takes 0.15 s instead of 0.85 s.
  The values and types are unchanged.

## 0.9.0 (unreleased)

This release fixes defects in 0.8.1 and keeps the same public API:
every method and its signature is unchanged from 0.8.1.
It is a minor release, not a patch, because a number of behaviors change.
The main changes are described under "Security", "Fixed" and "Changed".
This changelog does not list every difference from 0.8.1:
"Changed" lists what a script that worked on 0.8.1 is most likely to notice.
Some results can differ from 0.8.1, because some queries that used to return
wrong or incomplete data now report the problem instead.
Read "Changed" before you upgrade a script that worked on 0.8.1.

### Security

- The API key no longer appears in what `CenDatHelper` prints.
  In 0.8.1 a failed request could print the query parameters, key included.
- The API key no longer appears in exceptions that come from a request `cendat` sends.
  This covers the exception message, the request and response URLs it carries,
  and the exceptions chained to it.
- The key is removed in any letter case and with any of its characters percent-encoded,
  so a partly encoded copy is removed as well as a plain or fully encoded one.
  Every field of every failure record is cleaned, at any depth,
  for example inside a `within` dict in `params`, including inside a set.
  A failure record is a dict whose values, and the values of any dict or list inside it,
  are text, `None`, or exact `bool`, `int` and `float` values: any other value,
  a subclass of a number such as an `IntEnum` included, is stored as text.
  See "Known limitations" for what is not cleaned.
- The API key is sent only to `https://api.census.gov`.
  Requests to other hosts, such as TIGERweb, never carry it.
- Redirects are not followed.
  A redirect is reported as a failure, naming its target without the query string.
- Catalog access URLs are checked.
  Only URLs under `api.census.gov/data/` are accepted, and they are always used over https.
  A URL with a port or user information is refused, and a query string or fragment is dropped.
  In 0.8.1 any URL that contained the text `api.census.gov/data` was accepted and used as written.
- Geography codes taken from an API reply are checked before they are used in another request.
  A code must be a letter or digit followed by up to 19 letters, digits, hyphens,
  underscores, periods or spaces, and must not be a loaded API key.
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
  so patterns anchored at the opening parenthesis, like `r"\(2023/acs/acs5\)"`, match again.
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
  used to look like an empty result. It is now reported.
  For an HTTP error status other than a redirect and other than the retryable 429, 500, 502,
  503 and 504, such as HTTP 400, the reason includes the API's message, shortened to one line
  of at most 300 characters. A retryable status is reported without it, even with
  `auto_retry=False`.
- Data requests that still failed after the last retry were dropped without notice.
  They are now reported.
- When only a few data requests in a batch failed with a server error, they were never retried.
  With `auto_retry=True`, the default, they are now retried.
- A reply that was not valid JSON was treated as "no data". It is now reported.
- A data reply that was not a usable table, or that held data other than what was asked for,
  could be used as data or as an empty result. It is now reported, and none of its rows are used.
  See "Changed" for what makes a data reply usable.
- A missing or invalid API key used to produce an empty result with no error.
  When the API answers with a redirect to its missing-key or invalid-key page, or with a
  redirect that carries its key-error header, this is now reported as a missing or invalid key,
  with advice on how to load one.
  It is not retried.
- A failed lookup of parent geographies meant some data calls were never made, without notice.
  It is now reported.
- A selected product could drop out of the query without notice, for example when its
  geography, group or variable metadata could not be fetched or was unusable while a setter ran.
  It is still left out, but `get_data` now reports it as `product_not_covered`.
- With groups set and no variables, each group's variables were matched to a product
  by list position. With several products this could use another product's variables
  or raise `IndexError`. They are now matched by product.
- After a failed `set_products`, `set_geos`, `set_groups` or `set_variables` call,
  `get_data` could run the previous selection instead. It now refuses to run.
- An argument-less `set_geos()`, `set_groups()` or `set_variables()` could set a listing
  left over from a failed `list_...` call, from other selected products,
  or (for variables) from groups that are no longer selected.
  It now fails instead. See "Changed" for when a listing can be used.
- `describe_groups()` replaced the listings made by `list_variables` and `list_groups`
  with every group of the selected products and every one of their variables
  (only those of the selected groups, if any), so an argument-less `set_variables()`
  or `set_groups()` after it set all of them. A `get_data` call with a group set did the
  same to the variables listing. Both now leave your listings as they were.
- A setter given explicit values, such as `set_variables("B01001_001E")`, also replaced
  its listing with everything available: every product (of the selected years, if any),
  every geography or group of the selected products, or every variable of the selected
  products (only those of the selected groups, if any).
  A later argument-less call then set all of it instead of what you had listed.
  Setters now leave your listings as they were.
- A `within` string other than `"us"` (in any letter case) ran as a nationwide query for
  aggregate data (for microdata, a scope that was not a dict was refused).
  A `within` key that no selected level uses was ignored for aggregate data, so the query ran
  without that restriction and with the others; for microdata it was sent in `in`,
  such as `in=unused:09`. Both are now rejected.
- An empty or missing code in `within`, such as `{"county": ""}` or `{"county": None}`,
  and an empty `within` list could run as a wildcard or a nationwide query.
  They are now rejected.
- A tuple of codes for a parent level in `within`, such as `{"state": ("06", "08")}`
  with counties selected, was sent as Python text, `state:('06', '08')`.
  A tuple now behaves like the same list (see "Changed").
- Repeated codes in `within`, such as `{"state": ["08", "08"]}`, returned duplicate rows.
  Each distinct `within` clause is now planned once, and when planning produces the same
  data request twice for one parameter set (a product, a summary level, and its variables
  or group), it is planned once.
  Parameter sets themselves are not compared: no two are alike, because a selection
  holds each product, level, group and variable once (see the next entry).
- A product title given twice, as in `set_products([title, title])`, selected the product twice.
  The listings made under that selection held each of its geography levels, groups and
  variables twice, and the other setters then selected each of them twice:
  every row was fetched and returned twice, and the result looked complete.
  A selection now holds each product once, and each level, group and variable once
  per product. A listing likewise holds each item once. A name given twice is not an error.
  Two geography levels of one product that share a summary-level code but differ in name
  or in the levels they require, as some products' metadata has, are different levels:
  both are listed and set, as in 0.8.1.
- With `include_geometry=True` and states selected, a nationwide query repeated the
  calls for every other selected geography level once per state. It no longer does.
- With `include_geometry=True` and more than one `within` scope, each scope after the first
  that was planned through wildcards or the lookup of parent geographies lost one more wildcard
  level, so it could be planned deeper than the first. A scope naming the level's own codes
  was not affected.
  For example, with block groups selected and `within={"state": "44", "county": ["001", "007"]}`,
  county 001 took one data request and county 007 took 145, one per tract,
  with a TIGERweb request for each. Every scope is now planned as the first one is.
- With `include_geometry=True`, the TIGERweb filter for a geography level included `within`
  keys that do not apply to that level.
  For example, with states and counties selected and `within={"state": "10", "county": "001"}`,
  the States layer was asked for `STATE IN ('10') AND COUNTY IN ('001')`.
  Each level's filter now holds only the level itself and the parents it requires,
  as its data request does.
- Replies whose columns arrived in a different order were stacked under the wrong columns.
  They are now realigned by column name, also when a name appears more than once,
  as `NAME` and `GEO_ID` can in a group query.
  A reply with different columns is reported and not stacked.
- `get_data(max_workers=None)` raised an error on the first retry. It no longer does.
- Retries could use more threads than `max_workers` allowed.
  A retry pass no longer uses a larger thread pool than `max_workers`.
- The message for a summary level that has no geometry said it "is currently supported".
  It now says it "is not currently supported".
- On Windows, when output was redirected to a file or a pipe that uses a legacy code page
  (such as `python script.py > log.txt`), the status symbols `cendat` prints, such as "✅",
  raised `UnicodeEncodeError` from whatever method printed them.
  Characters the output cannot encode are now replaced with "?" instead.

### Added

- `CenDatResponse.failures`: a list of dicts, each describing something that did not end as
  data or as an empty result confirmed by the API: a request that failed or whose reply
  could not be used, a part of the query that could not be planned, or a result set whose
  data rows lack geometry.
  The records do not correspond one to one with requests.
  For example, metadata that could not be fetched shows up as the product it left out
  (`product_not_covered`), and a geometry summary covers a whole result set.
  Each dict has the keys `stage`, `kind`, `url`, `params`, `status`, `reason`,
  `product`, `vintage` and `sumlev`. The API key is removed from every field.
  - `stage` is `planning` (never became a request), `discovery` (lookup of parent
    geographies), `data` or `geometry`.
  - `kind` for a failed request is `connection_error`, `server_error`, `http_error`,
    `redirect`, `missing_key`, `invalid_key`, `malformed_reply`, `unexpected_status`
    or `error_object` (a TIGERweb error reply).
  - `kind` for a reply that failed a check is `schema_mismatch`, `invalid_code`
    or `incomplete_geometry`.
  - `kind` for a part of the query that was not planned is `failed_selection`,
    `no_parameters`, `no_calls`, `invalid_scope`, `product_not_covered`,
    `name_not_in_product`, `unknown_name`, `missing_dependency`, `geometry_unsupported`,
    `geometry_unavailable` or `reentrant_call`.
    - `product_not_covered`: a selected product contributed nothing to the query.
      The reason says what it lacks, such as a selected geography, variable or group of its own,
      or metadata that could not be used.
    - `name_not_in_product`: a name given explicitly to `set_variables` is not in one of the
      selected products that otherwise contributes to the query, so that product's rows
      lack the column.
    - `reentrant_call`: `get_data` was called from inside a running `get_data`,
      on the same helper or on another helper that was running a `get_data` of its own,
      and refused.
  - `kind` is `exception` for an unexpected error.
- `CenDatResponse.complete`: `True` only when `failures` is empty.
- `CenDatHelper.failures`: the failures of the last `get_data` run.
  Use it after `get_data(in_place=True)`, which, as in 0.8.1, returns `None` once it has
  fetched data and keeps the results on the helper.
  When `get_data` stops before fetching (it refused to run, nothing could be planned,
  `preview_only=True`, or a needed package is missing), or when fetching fails as a whole,
  it returns an empty response carrying the failures, with or without `in_place=True`.
- When a run is incomplete, `get_data` prints, for each distinct stage and reason,
  a line with a count and a line with up to three examples (at most eight reasons;
  the rest are counted on one line), then one line for each result set whose geometry
  is incomplete, and ends with a line saying that the result is incomplete,
  with the number of failure records.
- `set_geos`, `set_groups` and `set_variables` now name the values they did not recognize,
  as `set_products` already did.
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

- Codes in `within` must be text, such as `{"state": "08"}`, or a list or tuple of text.
  A number or a boolean, such as `{"state": 10}` or `{"state": 0}`, is rejected
  with a message that codes are text, usually zero-padded, for example `"08"`.
  0.8.1 did not check them. Depending on where the number was, it:
  - raised `TypeError`, as `{"state": 10}` did with states selected;
  - was sent as written, which works only for codes without a leading zero:
    with counties selected, `{"state": 6}` asked for `state:6`, the API answered
    "no content", and the result was silently empty;
  - or, for `0` and `False`, was treated as if the key were missing, so every value was
    requested: `{"state": 0}` with states selected asked for every state.
  If your script passes numbers, write them as zero-padded strings.
- A tuple of codes now behaves like the same list.
  For the level being fetched, 0.8.1 sent a tuple as one request with comma-separated codes,
  such as `county:001,003`. It is now one request per code, as a list always was,
  so a long tuple makes many more requests.
- `get_data` refuses to run after a failed `set_products`, `set_geos`, `set_groups`
  or `set_variables` call, including one that raised an exception.
  It prints why and returns an empty, incomplete response, with one `failed_selection`
  failure for each setter whose last call failed, and no other failures.
  - A failed setter also clears its own selection and the selections that depend on it.
    A failed `set_products` clears the products, geographies, groups and variables.
    A failed `set_groups` clears the groups and variables.
    It also empties `params`, so the result of an earlier `get_data(in_place=True)`
    does not look current.
  - To lift the refusal, call the same setter again with valid values.
    A successful `set_products` lifts it for every setter, because it starts a new selection.
    A successful `set_groups` also lifts it for `set_variables`,
    and a successful `set_variables` also lifts it for `set_groups`.
- The listings made by `list_geos`, `list_groups` and `list_variables`, which an
  argument-less `set_geos()`, `set_groups()` or `set_variables()` sets,
  are used only while they apply to the current selection.
  - Only your own `list_...` calls make a listing.
    A setter given explicit values leaves every listing as it was (see "Fixed").
    So a setter given explicit values, with nothing listed, leaves nothing for an
    argument-less call to set. In 0.8.1 it left everything available (see "Fixed").
  - A listing of geographies or groups applies while the same products are selected,
    in any order.
    A listing of variables applies under the same condition. A listing made under the
    groups selected now is always usable, even one made with `groups=` for other groups.
    After you change the selected groups, it applies only if no group is selected, or if
    the group of each of its variables has the name of a selected group,
    for any of the selected products.
  - An argument-less setter refuses a listing that does not apply, and says so, such as
    ``❌ Error: The last `list_variables` result was made under a different product or group selection. Run `list_variables` again.``
    With no listing at all, it says ``❌ Error: No variables to set. Run `list_variables` first.``
  - A setter that fails leaves its listing as it was.
    A `list_...` call that fails, raises, or is given an invalid pattern or `match_in`
    empties its listing. (`list_products` checks `match_in` only when patterns are given.)
- A name given to a setter that matches nothing, such as a misspelled variable,
  is still skipped when other names given in the same call match, now with a warning from
  every setter (see "Added").
  Each later `get_data` now also records it as a failure of kind `unknown_name`,
  so the result is marked incomplete.
  This lasts until that setter succeeds again with every name matched,
  or until `set_products` starts a new selection
  (for `set_variables`, a successful `set_groups` also ends it).
  If no name given to a setter matches, the setter fails, and `get_data` refuses to run
  (see above).
  A name that the variable metadata lists only as an attribute of another variable,
  such as a margin of error `B01001_001M`, counts as not found.
  `include_attributes=True` requests it only when the variable it belongs to is selected.
- Names given to a setter are text. An item that is not, such as a number or a dict
  returned by a `list_...` method, is treated as a name that was not found, with a warning
  that names are text: when other names in the call match, it is skipped and recorded as
  `unknown_name`; otherwise the setter fails.
  For a dict, the warning says how to list names as text, such as
  `list_variables(to_dicts=False)`. 0.8.1 skipped such items in a list, and only
  `set_products` warned; a number given on its own raised `TypeError`.
- Completeness follows the selection: every selected product must contribute to the query.
  - A selected product that contributes nothing is recorded as `product_not_covered`,
    with the reason, and the result is marked incomplete.
    This happens, for example, when none of the selected geographies, variables or groups
    belongs to it, or when its metadata could not be fetched or was unusable while a setter ran.
    When the selection as a whole cannot be used, for example because no geography is set,
    the run records `no_parameters` instead.
  - A name given explicitly to `set_variables` that is in at least one selected product,
    but not in another selected product that contributes to the query,
    is recorded as `name_not_in_product`, because that product's rows lack the column.
    This also happens when two different products are selected and a variable belongs to
    only one of them: the data is unaffected, the result is marked incomplete,
    and the failure names the product and the variable.
    An argument-less `set_variables()` never produces it. To select variables that differ
    between products without this report, list them with `list_variables()` and call
    `set_variables()` with no argument.
  - Metadata that cannot be fetched while you only browse with `list_...`
    does not by itself mark a later result incomplete.
- A `within` string other than `"us"`, in any letter case, is rejected, where 0.8.1 ran it
  as a nationwide query for aggregate data.
  `"us"` is now accepted in any case, such as `"US"`.
- A `within` key that does not apply to any selected geography level is rejected,
  where 0.8.1 ignored it and ran a broader query.
  So is a missing or empty code, such as `{"county": ""}`. Use `"*"` for every value.
  Only the rejected clause is skipped. Other clauses in a list still run,
  and the result is marked incomplete.
- Some summary levels share a geography name with another level of the same product.
  For example, in the 2023 ACS 5-year data `county` is level 050, and also 313, 316, 322 and 324.
  A `within` clause that names such a level, but not every parent that the level requires and
  cannot wildcard, is now refused for that level as `invalid_scope`, with a message naming
  the missing parents.
  In 0.8.1 the API answered for the other level, and its rows were returned as the selected one.
  For example, with level 322 (county within a metropolitan or micropolitan area, within a state)
  selected, `within={"state": "10", "county": "*"}` returned the rows of level 050.
  Name the missing parents in `within`, or leave the level's own key out,
  such as `within={"state": "10"}`, so the missing parents are looked up.
  Levels whose name is unique in their product are not affected.
- A `within` key that restricts some of the selected geography levels but not others
  now prints a note naming the key and the levels it does not restrict.
  For example, with states and regions selected and `within={"state": "10"}`,
  the regions are returned for the whole country. This is not a failure.
  0.8.1 ignored the key for those levels without saying so.
  Whether a key restricts a level is decided for each selected product and summary level,
  as the requests are planned: a key restricts the level it names and the levels that require it.
  When two selected levels share a name, the note names each with its summary level,
  such as `county (summary level 050)`. One note is printed per key.
  The note names only levels for which the clause is planned: a level the clause is refused
  for gets its `invalid_scope` failure instead.
- `within=[]` is rejected, because it names no scope. Use `"us"` for the whole country.
- Repeated codes no longer repeat rows. If your script removed duplicates itself,
  or relied on the row count, check it.
- When `within` names more than one scope, such as a list of dicts or a list of codes,
  a row of aggregate data that is identical in every column to a row already in the same
  result set is dropped. A line says how many, such as
  ``ℹ️ Dropped 3 duplicate rows: overlapping `within` clauses returned the same geography more than once.``
  Microdata is never de-duplicated.
- With `include_attributes=True`, attribute columns are requested in sorted order,
  which may differ from what you saw before.
  The column order of a result set follows the first reply used; later replies are
  realigned to it.
- With `auto_retry=True`, the default, data requests and TIGERweb geometry requests that fail
  with a retryable error (HTTP 429, 500, 502, 503 and 504, and connection errors) are retried
  in batch passes, up to `max_retries` times, whatever share of the batch failed.
  A run with intermittent failures can therefore take longer than on 0.8.1.
  Metadata requests, the lookup of parent geographies and the TIGERweb lists of map servers
  and layers get no batch passes (see "Known limitations").
  The number of threads is still halved only when more than 10% of a batch failed,
  and a retry pass never uses a larger thread pool than `max_workers`.
- Retry messages count correctly, and the reason of a request that was sent more than once
  and then failed says how many times it was sent.
  A connection error is reported as `(retry 1/3)` instead of `(attempt 1/3)`,
  and `Connection failed after 4 attempts` instead of `after 3 retries`.
  Batch retries are reported as `Batch retry 1/3` and `Maximum batch retries (3) exceeded`.
  A request that used up its retries has a reason such as
  `HTTP 503 server error; retries exhausted: sent 4 times over 4 batch passes`.
  A request that was retried and then failed for a reason that is not retried,
  such as HTTP 400, has a reason ending in `; sent 2 times`.
  Only data and geometry requests carry these counts. A reply that arrived but failed
  the checks below, the lookup of parent geographies, metadata requests and the TIGERweb lists
  of map servers and layers do not say how often they were sent.
- A data reply is used only if it is an HTTP 200 JSON table that holds what was asked for:
  - a header row of column names, and rows as long as the header;
  - every column the query named, including `NAME` and `GEO_ID` when they are requested
    beside a group;
  - for a group query, at least one column that the group's metadata lists as its variable
    or attribute, or, failing that, a column whose name contains the group's name;
  - the column of the geography level asked for, with only the codes asked for, if any
    (letter case and leading zeros aside);
  - for a parent level that names codes, only those codes, checked only if the reply has
    that level's column.
  HTTP 204, or a table that passes these checks and has no rows, is an empty result.
  Any other reply is reported as a failure of kind `malformed_reply` (or another kind for
  a failed request), and none of its rows are used. The rows of other requests are kept.
- Replies to the lookup of parent geographies are checked as tables too.
  They must include the column of the level looked up, and every value in it must look like
  a geography code (see "Security"). Their `NAME` column and their parent codes are not checked.
  HTTP 204, or a table with no rows, means that there are no geographies in that scope.
  When nothing else was planned and nothing failed, `get_data` then prints
  `ℹ️ The API reports no geographies in this scope; there is no data to fetch.`
  and returns an empty, complete response.
- Geography, group and variable metadata, and TIGERweb replies, are used only when the
  HTTP status is 200. Metadata with any other success status, such as 206, is treated as
  unusable, with a warning. A TIGERweb reply with any other success status is reported
  as `unexpected_status`.
- Geometry is checked against the count TIGERweb reports.
  A count that is not a non-negative integer, or fewer distinct features than counted,
  is reported. The geometry received is still returned.
  No geometry problem discards the data. As in 0.8.1, `include_geometry=True` without
  GeoPandas and pandas installed stops before any data or geometry is fetched
  (metadata requests made while planning may already have been sent).
- A geometry feature with no `GEOID`, or with no geometry, is not stored.
  Geometry counts as complete only when every data row has a feature.
  For each result set whose geometry was planned and fetched, if any data row has none,
  one `incomplete_geometry` failure for that result set says how many rows have none,
  alongside any failures of single geometry requests, and is printed last. The data is kept.
- With `include_geometry=True`, a scope whose `within` names a level TIGERweb cannot
  filter by, or a code that fails the check under "Security", gets no geometry.
  Only the keys that apply to the level being fetched count.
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
  a selected product that contributed nothing,
  a variable named in `set_variables` that a selected product does not have,
  a name given to a setter that matched nothing,
  geometry that was requested but not fetched
  (for microdata, for an unsupported summary level, or when TIGERweb has no matching layer),
  and geometry that arrived incomplete or does not cover every data row.
  The data that could be fetched is still returned.
- A query for which no parameters or API calls could be built now returns a response
  whose `failures` names the reason, unless the API confirmed that the scope holds no
  geographies (see above).
- `n_calls` is `0` after a `get_data` call that was refused after a failed setter or planned
  no API calls. In 0.8.1 it kept the count of an earlier run.
  A call refused as `reentrant_call` leaves the helper's `n_calls` and `failures`
  as the running call sets them.
- `get_data` calls on one helper run one at a time.
  A call made from another thread while one is running waits for it to finish
  (see "Known limitations" for a case where it waits forever).
  Different helpers run side by side.
- A `get_data` call made from inside a running `get_data` never waits.
  On another helper that is idle, it runs. On another helper that is running a `get_data`
  of its own, it is refused at once as `reentrant_call`.
  So two helpers whose runs call each other, for example from overridden methods,
  cannot wait for each other forever. 0.8.1 had no lock, and such calls ran side by side.
- A `get_data` call made from inside a running `get_data` on the same helper,
  for example from a subclass that overrides a method, or from one of that run's
  worker threads, is refused at once instead of waiting for itself.
  It returns an empty, incomplete response with a failure of kind `reentrant_call`,
  and the running call is not affected.
- Any redirect is reported as a failure, including on metadata calls such as
  `list_products`. In 0.8.1 redirects were followed.
- `cendat[polars]` and `cendat[all]` require Polars 1.22 or later,
  the oldest version `cendat` is tested with. 0.8.1 declared no minimum.
- `cendat` requires `requests` 2.27 or later. 0.8.1 declared no minimum.
- Building `cendat` from its source distribution needs `hatchling` 1.19 or later.
  `pip` fetches it for you.
- With `include_geometry=True`, a result set for which TIGERweb returned no features
  holds an empty GeoDataFrame under `geometry`, where 0.8.1 could leave the key out.
- The private request methods no longer add the key to the parameter dict they are given:
  they send a copy, from which a `key` entry is dropped; the helper's own key is added
  only for `https://api.census.gov`.
- Private methods (names starting with `_`) changed. A subclass that overrides one may
  need updating: for example, `_data_fetching` takes a new keyword argument, `dedupe_rows`.
- For packagers and contributors:
  - The source distribution holds only the package, the offline unit tests with their
    recorded replies and `tests/conftest.py`, `pytest.ini`, `pyproject.toml`, `PKG-INFO`,
    `.gitignore`, `README.md`, `LICENSE` and `CHANGELOG.md`.
    0.8.1's held the whole repository, including the documentation and its built site.
  - `requirements.txt` and `requirements.in` are gone. Development dependencies are
    dependency groups in `pyproject.toml`: `test`, `docs`, `release`, `lint`,
    and `dev`, which includes all four. In 0.8.1 `dev` held what is now `docs`.
  - `pytest` skips the tests marked `integration`, which call the live API,
    unless you select them with `-m integration`.

### Known limitations in 0.9.0

These defects are known and are not fixed in 0.9.0.

- The API key is removed from what `CenDatHelper` prints, from the exceptions that come from
  the requests `cendat` sends, and from failure records. The following are not scanned for it
  (in normal use the key does not appear in them, because the API does not return it):
  - data the API returns and that is stored on a response:
    column names, rows, geometry, and metadata kept with each result set,
    such as `sumlev` and variable labels;
  - what the `list_...` methods return;
  - messages printed by `CenDatResponse` methods, such as `tabulate()`.
- A key shorter than 8 characters is removed only where it appears as a `key=` URL parameter,
  not as plain text. Census API keys are 40 characters.
- Every key loaded in a process is kept in memory until the process ends, so that it can be
  removed from output. A key of 8 characters or more is removed from what every helper
  in the process prints, and no helper accepts it as a geography code.
- `max_workers` limits the size of each thread pool, not the number of requests in flight.
  With `include_geometry=True`, data and geometry are fetched by two pools side by side,
  so up to twice `max_workers` requests can be in flight.
  The lookup of parent geographies opens a pool of up to `max_workers` threads for each
  geography it expands, and these pools nest, so a lookup that descends three or more
  levels (for example state, then county, then tract) can have more than `max_workers`
  requests in flight.
- A TIGERweb count lower than the number of features received is accepted without a report.
- The summary of data rows without geometry is recorded only for result sets whose geometry
  was planned and fetched. When the TIGERweb list of map servers or of layers cannot be
  fetched, that failure is recorded, and no summary is.
- TIGERweb can answer the same query differently from one request to the next.
  In December 2026 its block-group layer returned anything from none to all of the features
  for queries that filter by tract or by several counties, while single-state and
  single-county queries were stable.
  `cendat` reports the data rows left without geometry (`incomplete_geometry`),
  but does not retry such answers. Running the query again may fill the gaps.
  0.8.1 returned the partial geometry without notice.
- Time-series datasets, such as `timeseries/poverty/saipe`, are not listed by `list_products`,
  so they cannot be queried. `list_products` keeps only catalog entries marked as aggregate
  data or microdata. This is the same in 0.8.1.
- `to_gpd()` raises `KeyError` when the data has no `GEO_ID` column.
  Request it with `include_geoids=True` (which `include_geometry=True` turns on).
- `to_gpd()` leaves out a result set entirely when its geometry is missing,
  even with `join_strategy="left"`.
- `tabulate()` on the pandas backend leaves rows with a missing group value out of the table
  but keeps them in the totals, so percentages may not add up to 100.
  The Polars backend keeps those rows as their own group.
- `destring=True` converts the columns of the selected variables, of their attributes,
  and of columns whose name contains a selected group's name, by Python's literal rules,
  so zero-padded codes come out inconsistently:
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
- `cendat` does not check which summary level a data reply answers for
  (a `GEO_ID` column, when requested, begins with it).
  When several levels of a product share a geography name, such as `county`,
  an explicit target that the API would answer for another level is refused (see "Changed").
  Otherwise each selected level plans its own requests: with levels 050 and 322 selected and
  `within={"state": "10"}`, level 050 asks for every county in the state, and level 322
  looks up the metropolitan and micropolitan areas in the state and asks for the counties
  within each.
- Metadata requests, the lookup of parent geographies and the TIGERweb lists of map servers
  and layers are not retried in batch passes. A server error, such as HTTP 429 or 503,
  fails them at once (connection errors are still retried inside the request).
  The failure is reported: a product whose metadata failed while a setter ran is left out,
  the data calls beneath a failed lookup are not made, and geometry is skipped
  when a TIGERweb list cannot be fetched.
- Connection errors and timeouts are retried up to 3 times inside each request,
  in addition to the batch retries. A request can therefore be sent more times than
  `max_retries` suggests: up to 4 times in each batch pass.
  For data and geometry requests, the messages and failure reasons state the real number,
  except for a reply that arrived but failed the checks on its contents.
- `load_key(None)` and `load_key("")` print a warning but do not clear a key loaded earlier.
  That key is still sent. To stop using it, create a new `CenDatHelper`.
- `get_data` waits for another `get_data` on the same helper, but `list_...` and `set_...`
  calls, and `load_key`, made from another thread while `get_data` runs are not
  synchronized with it.
  Do not change a helper's selection while it is fetching data.
- A `get_data` call made from a thread that a running `get_data` waits for,
  such as a thread started and joined inside a callback or an overridden method,
  counts as a call from an ordinary thread. On the running helper, it waits for the run
  that is waiting for it, so both wait forever.
  Only calls from a run's own thread and from its worker threads never wait.
- A geography selection assigned to a helper directly, not through `set_geos`, is covered
  by the refusal for levels that share a name only if the product's geography metadata
  can be read at that moment.
- After a `get_data` call with a group set, the helper's `variables` attribute lists that
  group's variables for every selected product that has a group of that name, including
  products the group was not selected for, as in 0.8.1. Only the products the group was
  selected for are queried.
- A geography level that exists in only some of the selected products, such as a level
  in the 2022 geography metadata and not in 2023, is fetched only where it exists.
  No failure is recorded as long as each product contributes something to the query.
- A helper pickled with 0.8.1 cannot be used after it is restored with 0.9.0:
  most of its methods raise `AttributeError`.
  Create a new `CenDatHelper`.
- `tabulate()` with a `where` condition naming a column that one of the result sets lacks
  raises `KeyError`. This can happen when different products are selected.
  This is the same in 0.8.1.

### Looking ahead

The next major release, 1.0, will change the public API.
To stay on the current API, pin `cendat` below 1.0:
`pip install "cendat<1"`, or `dependencies = ["cendat<1"]` in `pyproject.toml`.
The 0.9.x series will receive critical fixes for a period to be announced.

## Earlier versions

Changes before 0.9.0 are recorded in the repository's commit history.
