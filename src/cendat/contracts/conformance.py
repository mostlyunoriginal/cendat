"""Checking that an implementation offers an interface exactly.

:func:`signature_problems` compares an object (or class) with a
``typing.Protocol`` of this package method by method: every method the
interface declares exists, is callable, and has the same parameters, in the
same order, of the same kind, with the same defaults. Attributes and
properties the interface declares must exist. It is how the tests of every
engine prove that its catalog, its transport and its results conform by
signature, beside the tests that prove they conform by behavior.
"""

from __future__ import annotations

import inspect
from typing import Any


def _members(protocol: type) -> tuple:
    """The public methods and attributes a protocol class declares itself
    (its own body and its protocol bases), as ``(methods, attributes)``."""
    methods: dict = {}
    attributes: set = set()
    for cls in reversed(protocol.__mro__):
        if cls is object or not getattr(cls, "_is_protocol", False):
            continue
        for name, value in vars(cls).items():
            if name.startswith("_"):
                continue
            if isinstance(value, property):
                attributes.add(name)
            elif inspect.isfunction(value):
                methods[name] = value
        attributes.update(n for n in getattr(cls, "__annotations__", {}) if not n.startswith("_"))
    return methods, attributes - set(methods)


def _parameters(function: Any, bound: bool) -> list:
    params = list(inspect.signature(function).parameters.values())
    if bound and params and params[0].name in ("self", "cls"):
        params = params[1:]
    return [(p.name, p.kind, p.default) for p in params]


def signature_problems(implementation: Any, protocol: type) -> list:
    """What ``implementation`` (an instance or a class) lacks or declares
    differently from ``protocol``; empty when it conforms by signature."""
    problems: list = []
    methods, attributes = _members(protocol)
    is_class = isinstance(implementation, type)
    for name in sorted(attributes):
        if is_class:
            found = any(name in vars(c) or name in getattr(c, "__annotations__", {}) for c in implementation.__mro__)
        else:
            found = hasattr(implementation, name)
        if not found:
            problems.append(f"{name}: missing")
    for name, declared in sorted(methods.items()):
        own = getattr(implementation, name, None)
        if own is None or not callable(own):
            problems.append(f"{name}(): missing")
            continue
        try:
            got = _parameters(own, bound=is_class)
        except (TypeError, ValueError):  # pragma: no cover - a builtin without a signature
            problems.append(f"{name}(): its signature cannot be read")
            continue
        want = _parameters(declared, bound=True)
        if got != want:
            problems.append(f"{name}(): declared {_show(want)}, implemented {_show(got)}")
    return problems


def _show(params: list) -> str:
    parts = []
    star = False
    for name, kind, default in params:
        if kind == inspect.Parameter.KEYWORD_ONLY and not star:
            parts.append("*")
            star = True
        text = ("*" if kind == inspect.Parameter.VAR_POSITIONAL else "**" if kind == inspect.Parameter.VAR_KEYWORD else "") + name
        if default is not inspect.Parameter.empty:
            text += f"={default!r}"
        parts.append(text)
    return "(" + ", ".join(parts) + ")"
