"""The blocks kept beside this file, and how they are made::

    python -m tests.unit.engine.fixtures.blocks.make_blocks

writes them again. That is right only when the format is changed on purpose."""

from pathlib import Path

from cendat.engine import blocks as K
from cendat.engine import store as S

HERE = Path(__file__).resolve().parent


def cells():
    """``{name: (rows, columns of cells)}``: every kind and size of number,
    nulls, text beyond ASCII, odd counts, and no rows at all."""
    n = 67
    many = [f"{i:03d}/{'x' * (i % 7)}" for i in range(300)]
    return {
        "every_kind": (n, [
            ["44"] * 60 + ["09"] * 7,
            [None if i % 5 == 0 else "Ñ" * (i % 3) for i in range(n)],
            [str(i - 30) for i in range(n)],
            [None if i == 3 else str(i * 10**10) for i in range(n)],
            [f"{i}:Peñasco Blanco, 日本 {i * i}" for i in range(n)],
            [None if i % 2 else f"{i}." for i in range(n)],
            [None] * n,
            [""] * n,
        ]),
        "wide_codes": (1200, [[many[i % 300] for i in range(1200)]]),
        "no_rows": (0, [[], []]),
        "one_row": (1, [["a"], [None], ["7"]]),
    }


def make():
    """``{name: bytes}``."""
    out = {}
    for name, (n, columns) in cells().items():
        parts, _layout = K.encode_block([S.encode_column(c) for c in columns], n)
        out[name] = b"".join(parts)
    return out


if __name__ == "__main__":
    for name, data in make().items():
        (HERE / f"{name}.bin").write_bytes(data)
