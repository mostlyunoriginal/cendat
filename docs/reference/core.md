# Reference

Every name `cendat` exports, grouped as the package root groups them.
Import each one from the package root, for example `from cendat import Query`.
For how the pieces fit together, start with the [home page](../index.md).

---

## The helper

`CenDatHelper` lists products, geographies, groups and variables, holds what you select, and runs it.
`STRICT_MODES` holds the values `get_data(strict=...)` accepts.

::: cendat.CenDatHelper

::: cendat.STRICT_MODES

---

## Results

`get_data` returns a `Result`: one `ResultSet` per product and geography level (and per group, when groups are selected), with the coverage of the run.
`CenDatResponse` is the same type as `Result`, kept under its 0.9 name for `isinstance` checks.
A result is not constructed directly: it comes from `get_data`, from a run handle, or from `load_result`.

::: cendat.Result

::: cendat.ResultSet

::: cendat.CenDatResponse

::: cendat.Tabulation

::: cendat.load_result

::: cendat.archive_info

---

## Queries

A `Query` is what a selection describes: its targets, its scope (`Clause`) and its options (`Options`).
`Listing` is what the `list_` methods return; `ProductRef` and `LevelRef` name a product and a geography level.
`Plan` is the preview that `plan()` returns.

::: cendat.Query

::: cendat.Clause

::: cendat.Options

::: cendat.Listing

::: cendat.Plan

::: cendat.ProductRef

::: cendat.LevelRef

::: cendat.load_query

---

## Running

`start()` returns a `Run`, the handle of one run.
`RunSettings` and `RetrySelector` are for runs started on the engine directly, and `Credential` holds a key.

::: cendat.Run

::: cendat.RunSettings

::: cendat.RetrySelector

::: cendat.Credential

---

## Reporting

A reporter writes what a blocking `get_data` is doing.
`ConsoleReporter` is the default; pass `reporter=None` to the helper for silence.
`GroupDescription` is what `describe_groups()` returns.

::: cendat.Reporter

::: cendat.ConsoleReporter

::: cendat.GroupDescription

---

## Errors

The exceptions below are subclasses of `CendatError`.
Each holds `issues`, the problems found, each with a `code` and a `message`;
`codes` lists the codes, and `str(error)` is the first issue's message.

::: cendat.CendatError

::: cendat.QueryError

::: cendat.QueryFileError

::: cendat.SelectionError

::: cendat.ScopeError

::: cendat.MetadataUnavailableError

::: cendat.CredentialError

::: cendat.PlanLimitError

::: cendat.IncompleteResultError

::: cendat.ConversionError

::: cendat.OperationCancelled

::: cendat.RunStateError

---

## Version

::: cendat.__version__
