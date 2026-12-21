"""Every error message the contracts and the engine build keeps a value
the caller supplied out of its text, unless it is shortened first.

An error keeps at most :data:`~cendat.contracts.errors.TEXT_SHOWN`
characters of a rejected value. ``Issue.value`` and ``Issue.path`` shorten
what they are given, but a message is built by the code that raises: this
test reads that code. Wherever a message is given to an ``Issue``, or to a
function that takes a ``message`` (a helper that builds an issue or an
error from it), every value interpolated into the message (an f-string
part, a ``%`` operand, a ``.format`` argument, a part joined with ``+``)
must be one of:

* a literal, or arithmetic on safe values;
* a value written with a numeric format (``{n:,}``, ``{n:d}``), which a
  text cannot take;
* ``len(...)``, or ``type(...).__name__``;
* a name written in capitals, or a module-level name bound to a literal (a
  constant of the library), or a name or attribute in the short allowlists
  below;
* an id of the library's own (``pid``, ``x.id``, ``x.run_id``: see
  :func:`_is_id`);
* a call to one of the shortening functions (:data:`SHORTENERS`), or to a
  function of the same module whose every return is a safe message;
* a parameter of a private function (its name, or its module's, starts
  with ``_``; or it is nested in another): then every call of that
  function is checked the same way for that argument, so a label such as
  ``what`` is followed to where it is written. A parameter of a public
  function is what a user passes, and is never safe as it is;
* a loop variable over something safe.

A message held in a local variable is checked where it is assigned."""

import ast
import pathlib

import pytest

import cendat

SRC = pathlib.Path(cendat.__file__).parent
PACKAGES = ("contracts", "engine")

#: The functions that shorten a value for an error (``errors.py``, and the
#: filters' own quoting, which calls them).
SHORTENERS = {"shown_text", "describe_value", "quoted", "clipped", "_q"}

#: Names known to hold safe values. Keep this list small: each entry says
#: why what it holds can never be a long text the caller supplied.
ALLOW_NAMES = {
    "schema",  # a schema number, checked to be an integer before it is named
}
#: Attributes known to hold safe values.
ALLOW_ATTRS = {
    "__name__",  # a type or function name
    "message",  # an issue's message: built where the issue was made, and checked there by this test
    "code",  # an issue code of the library's own closed list
    # an archive's data file names (a set's ``file``, its ``geometry``):
    # checked against the archive's fixed file-name pattern when its
    # manifest is read, and at most 22 characters
    "file", "geometry",
}


def _is_id(name: str) -> bool:
    """Whether ``name`` holds an id of the library's own: a partition, work,
    intent, fragment or run id (``pid``, ``wid``, ``x.id``, ``x.work_id``).
    Every id is made by the library (:mod:`~cendat.contracts.ids`) or, read
    from a file or a retry selector, checked against its fixed pattern (a
    letter and digits) before it is used, so it cannot hold a text the
    caller typed."""
    return name in ("id", "pid", "wid") or name.endswith("_id")


# --------------------------------------------------------------------------
# Reading the source
# --------------------------------------------------------------------------

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


class Function:
    """One function or method: its parameters, and which of them flow into
    a message."""

    def __init__(self, module: str, node, method: bool, outer: "Function" = None, private_class: bool = False):
        self.module = module
        self.node = node
        self.outer = outer
        args = node.args
        positional = [a.arg for a in args.posonlyargs + args.args]
        if method and positional and positional[0] in ("self", "cls"):
            positional = positional[1:]
        self.positional = positional
        self.params = set(positional) | {a.arg for a in args.kwonlyargs}
        self.message_params = {"message"} & self.params
        self.why: dict = {}  # a parameter that flows into a message -> (module, line) of that message
        self.private = (node.name.startswith("_") or module.rsplit("/", 1)[-1].startswith("_") or outer is not None
                        or private_class)

    def owner_of(self, name: str):
        """The function of this one's scope chain whose parameter ``name``
        is (the closest), or None."""
        here = self
        while here is not None:
            if name in here.params:
                return here
            here = here.outer
        return None

    def deferred(self) -> set:
        """The names a message here may hold as they are: parameters known
        to flow into a message (checked at the callers), along the scope
        chain."""
        out: set = set()
        here = self
        while here is not None:
            out |= here.message_params
            here = here.outer
        return out

    def argument(self, call: ast.Call, param: str):
        for keyword in call.keywords:
            if keyword.arg == param:
                return keyword.value
        if param in self.positional:
            index = self.positional.index(param)
            if index < len(call.args) and not any(isinstance(a, ast.Starred) for a in call.args[: index + 1]):
                return call.args[index]
        return None


class _Issue(Function):
    """The ``Issue`` dataclass, whose fields are its parameters."""

    def __init__(self):
        self.module = "contracts/errors.py"
        self.node = None
        self.outer = None
        self.positional = ["code", "message"]
        self.params = {"code", "message"}
        self.message_params = {"message"}
        self.why = {}
        self.private = False


def _files() -> list:
    return sorted(p for package in PACKAGES for p in (SRC / package).rglob("*.py"))


class Source:
    def __init__(self, texts: dict):
        """``texts``: module path (``contracts/x.py``) -> source text. A key
        is read as a path whatever its separator (``contracts\\x.py`` on
        Windows), and kept in its POSIX form."""
        self.trees = {}
        self.texts = {pathlib.PureWindowsPath(module).as_posix(): text for module, text in texts.items()}
        self.functions: dict = {}  # module -> name -> [Function]
        self.methods: dict = {}  # name -> [Function]
        self.imports: dict = {}  # module -> local name -> (module, name)
        self.aliases: dict = {}  # module -> local name -> module (``from . import errors as E``)
        self.constants: dict = {}  # module -> names bound to a literal at module level
        self.modules: dict = {}  # module -> names bound by ``import x`` (another package's module)
        self.by_node: dict = {}
        self.classes: set = set()
        self.issue = _Issue()
        for module, text in self.texts.items():
            self.trees[module] = ast.parse(text)
            self._index(module, self.trees[module])

    @classmethod
    def of_package(cls) -> "Source":
        return cls({p.relative_to(SRC).as_posix(): p.read_text(encoding="utf-8") for p in _files()})

    def _index(self, module, tree):
        self.functions[module], self.imports[module], self.aliases[module] = {}, {}, {}
        self.constants[module] = {
            t.id for node in tree.body if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for t in node.targets if isinstance(t, ast.Name)
        }
        package = module.split("/")[0]
        self.modules[module] = {(a.asname or a.name).split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                                for a in node.names}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level in (1, 2):
                # ``from . import errors as E``, ``from ..contracts import errors``,
                # ``from .errors import Issue``, ``from ..contracts.errors import Issue``
                base = package if node.level == 1 else ""
                parts = [p for p in [base] + (node.module or "").split(".") if p]
                for alias in node.names:
                    local = alias.asname or alias.name
                    as_module = "/".join(parts + [alias.name]) + ".py"
                    if (SRC / as_module).is_file():
                        self.aliases[module][local] = as_module
                    else:
                        self.imports[module][local] = ("/".join(parts) + ".py", alias.name)

        def visit(node, outer, in_class):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, FUNCTIONS):
                    function = Function(module, child, bool(in_class), outer,
                                        private_class=bool(in_class) and in_class.startswith("_"))
                    function.cls = in_class or None
                    self.by_node[id(child)] = function
                    if in_class:
                        self.methods.setdefault(child.name, []).append(function)
                    else:
                        self.functions[module].setdefault(child.name, []).append(function)
                    visit(child, function, False)
                elif isinstance(child, ast.ClassDef):
                    self.classes.add(child.name)
                    visit(child, outer, child.name)
                else:
                    visit(child, outer, False)

        visit(tree, None, False)

    def all_functions(self):
        return list(self.by_node.values())

    def resolve(self, module, call: ast.Call) -> list:
        func = call.func
        if isinstance(func, ast.Name):
            if func.id == "Issue":
                return [self.issue]
            if func.id in self.functions[module]:
                return self.functions[module][func.id]
            if func.id in self.imports[module]:
                other, name = self.imports[module][func.id]
                if name == "Issue":
                    return [self.issue]
                return self.functions.get(other, {}).get(name, [])
            return []
        if isinstance(func, ast.Attribute):
            if func.attr == "Issue":
                return [self.issue]
            if isinstance(func.value, ast.Name) and func.value.id in self.aliases[module]:
                other = self.aliases[module][func.value.id]
                return self.functions.get(other, {}).get(func.attr, [])
            if isinstance(func.value, ast.Name) and func.value.id in self.modules[module]:
                return []  # os.open, json.dumps: not ours
            if isinstance(func.value, ast.Name) and func.value.id in self.classes:
                return [f for f in self.methods.get(func.attr, []) if f.cls == func.value.id]  # Segment.open
            return self.methods.get(func.attr, [])
        return []


def _looks_like_text(call: ast.Call, argument) -> bool:
    """For a method found by its name alone (``x.add(...)``, which may be
    ``Problems.add`` or a method of another class): whether the argument
    in the message's place is written as text, so the call is one that
    passes a message."""
    if not isinstance(call.func, ast.Attribute):
        return True
    return isinstance(argument, (ast.JoinedStr, ast.Constant, ast.BinOp, ast.IfExp, ast.Call)) or (
        isinstance(argument, ast.Name) and argument.id in ("message", "text", "msg"))


def _names(node: ast.AST) -> set:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _bindings(function) -> dict:
    """Local names of ``function`` (not of functions nested in it) -> the
    expressions bound to them; a loop variable is bound to what it loops
    over."""
    out: dict = {}

    def bind(target, value):
        for name in _names(target):
            out.setdefault(name, []).append(value)

    def bind_loop(target, iterable):
        # ``for i, x in enumerate(xs)``: ``i`` is a position (an int), ``x``
        # an item of ``xs``; ``for i in range(n)``: a position;
        # ``for a, b in zip(xs, ys)``: an item of each
        if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name):
            name = iterable.func.id
            if name == "range":
                return bind(target, ast.Constant(0))
            if name == "enumerate" and isinstance(target, ast.Tuple) and len(target.elts) == 2 and iterable.args:
                bind(target.elts[0], ast.Constant(0))
                return bind_loop(target.elts[1], iterable.args[0])
            if name == "zip" and isinstance(target, ast.Tuple) and len(target.elts) == len(iterable.args):
                for t, a in zip(target.elts, iterable.args):
                    bind_loop(t, a)
                return None
        return bind(target, iterable)

    def visit(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FUNCTIONS + (ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Assign):
                for target in child.targets:
                    bind(target, child.value)
            elif isinstance(child, (ast.AnnAssign, ast.AugAssign)) and child.value is not None:
                bind(child.target, child.value)
            elif isinstance(child, (ast.For, ast.AsyncFor, ast.comprehension)):
                bind_loop(child.target, child.iter)
            elif isinstance(child, ast.NamedExpr):
                bind(child.target, child.value)
            visit(child)

    visit(function)
    return out


def _returns(function) -> list:
    out = []

    def visit(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FUNCTIONS + (ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Return) and child.value is not None:
                out.append(child.value)
            visit(child)

    visit(function)
    return out


# --------------------------------------------------------------------------
# What is safe
# --------------------------------------------------------------------------


def _callee(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _numeric_format(spec) -> bool:
    if not isinstance(spec, ast.JoinedStr) or not all(isinstance(v, ast.Constant) for v in spec.values):
        return False
    text = "".join(v.value for v in spec.values)
    return bool(text) and text[-1] in ",dfgeExXob%"


class Checker:
    """Judges expressions inside one function (or at module level)."""

    def __init__(self, source: Source, module: str, function, safe: set, *, seen: frozenset = frozenset()):
        self.source = source
        self.module = module
        self.function = function
        self.safe = safe  # parameters checked at the callers
        self.chain = []
        here = function
        while here is not None:
            self.chain.append(_bindings(here.node))
            here = here.outer
        self.constants = source.constants.get(module, set())
        self.seen = seen  # names and functions being resolved: no endless recursion

    def value(self, node) -> bool:
        """Whether ``node``, interpolated into a message, is safe."""
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, ast.Name):
            return (node.id.isupper() or node.id in ALLOW_NAMES or node.id in self.constants or _is_id(node.id)
                    or node.id in self.safe or self._local(node.id))
        if isinstance(node, ast.Attribute):
            return node.attr in ALLOW_ATTRS or node.attr.isupper() or _is_id(node.attr)
        if isinstance(node, ast.BinOp):
            return self.value(node.left) and self.value(node.right)
        if isinstance(node, ast.UnaryOp):
            return self.value(node.operand)
        if isinstance(node, ast.IfExp):
            return self.value(node.body) and self.value(node.orelse)
        if isinstance(node, ast.BoolOp):
            return all(self.value(v) for v in node.values)
        if isinstance(node, ast.JoinedStr):
            return self.message(node)
        if isinstance(node, ast.Subscript):
            # an item of something safe (a table of the library's own) is
            # safe, whatever chose it
            return self.value(node.value)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return all(self.value(e) for e in node.elts)
        if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
            # each item shortened, or every item drawn from something safe
            return self.value(node.elt) or (all(self.value(g.iter) for g in node.generators)
                                            and self._with_loop(node).value(node.elt))
        if isinstance(node, ast.Call):
            name = _callee(node)
            if name in SHORTENERS or name == "len":
                return True
            if name == "join" and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Constant):
                return len(node.args) == 1 and self.value(node.args[0])
            if name in ("str", "sorted", "tuple", "list", "next") and len(node.args) == 1 and isinstance(node.func, ast.Name):
                return self.value(node.args[0])
            if name == "map" and len(node.args) == 2 and isinstance(node.args[0], ast.Name) and node.args[0].id == "str":
                return self.value(node.args[1])
            if isinstance(node.func, ast.Name):
                return self._returns_safe(node)
            return False
        return False

    def _with_loop(self, node) -> "Checker":
        inner = Checker(self.source, self.module, self.function, self.safe, seen=self.seen)
        names = set()
        for g in node.generators:
            names |= _names(g.target)
        inner.safe = self.safe | names
        return inner

    def _local(self, name: str) -> bool:
        key = ("name", id(self.function.node) if self.function else None, name)  # a name is local to its function
        if key in self.seen:
            return False
        for scope in self.chain:
            if name in scope:
                inner = Checker(self.source, self.module, self.function, self.safe, seen=self.seen | {key})
                return all(inner.value(v) for v in scope[name])
        return False

    def _returns_safe(self, call: ast.Call) -> bool:
        """A call of a function of this module whose every return is a safe
        message (for example a nested helper that words a message)."""
        targets = self.source.functions.get(self.module, {}).get(call.func.id, [])
        if not targets:
            return False
        for target in targets:
            if ("function", id(target.node)) in self.seen:
                return False
            inner = Checker(self.source, self.module, target, target.deferred() - target.params,
                            seen=self.seen | {("function", id(target.node))})
            returns = _returns(target.node)
            if not returns or not all(inner.message(r) for r in returns):
                return False
        return True

    def message(self, node) -> bool:
        """Whether the message expression ``node`` is safe."""
        if isinstance(node, ast.JoinedStr):
            for part in node.values:
                if isinstance(part, ast.FormattedValue):
                    if part.format_spec is not None and _numeric_format(part.format_spec):
                        continue
                    if not self.value(part.value):
                        return False
            return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.message(node.left) and self.message(node.right)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            operands = node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
            return self.message(node.left) and all(self.value(o) for o in operands)
        if isinstance(node, ast.IfExp):
            return self.message(node.body) and self.message(node.orelse)
        if isinstance(node, ast.BoolOp):
            return all(self.message(v) for v in node.values)
        if isinstance(node, ast.Call) and _callee(node) == "format" and isinstance(node.func, ast.Attribute):
            return (self.message(node.func.value) and all(self.value(a) for a in node.args)
                    and all(self.value(k.value) for k in node.keywords))
        return self.value(node)


# --------------------------------------------------------------------------
# The check
# --------------------------------------------------------------------------


def _calls(source: Source):
    """``(module, enclosing function or None, call)`` for every call."""
    for module, tree in source.trees.items():

        def visit(node, function):
            for child in ast.iter_child_nodes(node):
                inner = source.by_node.get(id(child), function) if isinstance(child, FUNCTIONS) else function
                if isinstance(child, ast.Call):
                    yield module, function, child
                yield from visit(child, inner)

        yield from visit(tree, None)


def unsafe_messages(source: Source) -> list:
    """``(module, line, text)`` of every message that interpolates a value
    not known to be safe."""
    calls = list(_calls(source))
    # Which parameters flow into a message, followed to a fixed point: a
    # parameter of a private function flows when the message would not be
    # safe without counting it as checked at the callers.
    changed = True
    while changed:
        changed = False
        for module, function, call in calls:
            if function is None:
                continue
            for target in source.resolve(module, call):
                for param in list(target.message_params):
                    argument = target.argument(call, param)
                    if argument is None or not _looks_like_text(call, argument):
                        continue
                    for name in sorted(_names(argument) - function.deferred()):
                        owner = function.owner_of(name)
                        if owner is None or not owner.private:
                            continue
                        candidates = function.deferred() | {
                            p for f in _chain(function) if f.private for p in f.params}
                        if not Checker(source, module, function, candidates - {name}).message(argument):
                            owner.message_params.add(name)
                            owner.why[name] = target.why.get(param, (module, call.lineno))
                            changed = True
    found = []
    for module, function, call in calls:
        for target in source.resolve(module, call):
            for param in sorted(target.message_params):
                argument = target.argument(call, param)
                if argument is None or not _looks_like_text(call, argument):
                    continue
                safe = function.deferred() if function is not None else set()
                if not Checker(source, module, function, safe).message(argument):
                    text = ast.get_source_segment(source.texts[module], argument)
                    if param in target.why:  # a value passed to a helper that puts it in a message
                        text += " (into the message at {}:{})".format(*target.why[param])
                    found.append((module, call.lineno, text))
    return sorted(set(found))


def _chain(function):
    while function is not None:
        yield function
        function = function.outer


def test_no_message_interpolates_an_unshortened_value():
    found = unsafe_messages(Source.of_package())
    assert found == [], "\n" + "\n".join(f"{m}:{line}: {text}" for m, line, text in found)


def test_module_keys_are_posix_paths():
    """A module key is the POSIX form of the module's path on every
    platform: the check reads a key as a ``/``-separated path."""
    source = Source.of_package()
    expected = {p.relative_to(SRC).as_posix() for p in _files()}
    assert set(source.texts) == expected
    assert not [key for key in source.texts if "\\" in key]


def test_the_check_does_not_depend_on_the_separator_of_its_keys():
    """Keys built the way a Windows machine builds them (``contracts\\x.py``)
    give exactly the findings the POSIX keys give: the analysis reads its
    keys as paths whatever their separator."""
    texts = {p.relative_to(SRC).as_posix(): p.read_text(encoding="utf-8") for p in _files()}
    # one finding of a known kind, so the two are not compared empty
    texts["engine/sample.py"] = "def f(item):\n    return Issue(code='x', message=f'No column {item!r}.')\n"
    windows = {key.replace("/", "\\"): text for key, text in texts.items()}
    assert all("\\" in key for key in windows)
    as_posix = unsafe_messages(Source(texts))
    as_windows = unsafe_messages(Source(windows))
    assert as_posix == [("engine/sample.py", 2, "f'No column {item!r}.'")]
    normalised = sorted({(pathlib.PureWindowsPath(m).as_posix(), line,
                          text.replace("\\", "/")) for m, line, text in as_windows})
    assert normalised == as_posix, "\n" + "\n".join(f"{m}:{line}: {text}" for m, line, text in as_windows)
    # and the two report alike, with no backslash in what either shows
    assert as_windows == as_posix


# --------------------------------------------------------------------------
# The check itself has teeth
# --------------------------------------------------------------------------


def _check_text(text):
    return unsafe_messages(Source({"contracts/sample.py": text}))


@pytest.mark.parametrize(
    "text",
    [
        "def f(item):\n    return Issue(code='x', message=f'No column is named {item!r}.')\n",
        "def f(item):\n    return Issue(code='x', message='No column %s.' % item.name)\n",
        "def f(item):\n    return Issue(code='x', message='No column {}.'.format(item.name))\n",
        "def f(item):\n    text = f'No column {item.name}.'\n    return Issue(code='x', message=text)\n",
        "def bad(message):\n    return Issue(code='x', message=message)\n"
        "def f(item):\n    return bad(f'No column {item.name}.')\n",
        "def _bad(what):\n    return Issue(code='x', message=f'{what} is wrong.')\n"
        "def f(item):\n    return _bad(item.name)\n",
        "def label(what):\n    return Issue(code='x', message=f'{what} is wrong.')\n",
        "class P:\n    def add(self, code, message):\n        pass\n"
        "def f(problems, ref):\n    problems.add('x', f'{ref.dataset} is not selected.')\n",
        "def f(items):\n    for item in items:\n        raise Issue(code='x', message=f'{item} is wrong.')\n",
        "def f():\n    try:\n        pass\n    except ValueError as exc:\n        raise Issue(code='x', message=f'Invalid: {exc}')\n",
    ],
)
def test_the_check_finds_a_value_written_whole(text):
    assert len(_check_text(text)) == 1


@pytest.mark.parametrize(
    "text",
    [
        "def f(item):\n    return Issue(code='x', message=f'No column is named {quoted(item)}.')\n",
        "def f(n):\n    return Issue(code='x', message=f'At most {n:,} values; {MAX_CODES} codes; {len(n)} here.')\n",
        "def _bad(what):\n    return Issue(code='x', message=f'{what} is wrong.')\n"
        "def f(item):\n    return _bad('The column')\n",
        "def f(value):\n    return Issue(code='x', message=f'A {type(value).__name__} is not text.')\n",
        "def f(what):\n    def plain():\n        return 'The value is not plain.'\n"
        "    return Issue(code='x', message=plain())\n",
        "def f():\n    for name in ('a', 'b'):\n        raise Issue(code='x', message=f'{name} is wrong.')\n",
        "def f(w, pid):\n    return Issue(code='x', message=f'Work {w.id} and partition {pid}; run {w.run_id}.')\n",
    ],
)
def test_the_check_accepts_what_is_shortened_or_safe(text):
    assert _check_text(text) == []
