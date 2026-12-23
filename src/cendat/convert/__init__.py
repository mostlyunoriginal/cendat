"""A result as data frames: :func:`to_polars` and :func:`to_pandas`.

A column has one type, the effective type the result records for it from
the variable's metadata, and the conversion applies it to the whole column;
no cell's type is guessed. The rules every export shares (order of rows,
context columns, keys of repeated names, incomplete and closed results) are
stated in :mod:`cendat.contracts.convert`.

polars and pandas are optional: each is imported only by the conversion
that needs it, and a missing one raises ``ConversionError``
(``convert.missing_package``) naming the extra to install.
"""

from ._pandas import to_pandas
from ._polars import to_polars

__all__ = ["to_pandas", "to_polars"]
