# Python because it runs inside the app's own runtime (see __init__.py).
"""
On the spare app of a check only: writes down which of the app's own files a request ran, so that a check can send only the
requests a change can touch. Off unless CRUMBTRAIL_FILES_RAN_DIR is set, and then only for requests of a replay.

A file counts for a request when a function in it ran. Python runs the rest of a file once, when it is loaded, so these count too:
  - a file that gives one that counts something other than a function: a setting, a constant, a model, a parent class;
  - for every request, a file that hooks into the app as it is loaded, one the framework itself loads, and the settings.
"""

import ast
import functools
import hashlib
import importlib.util
import os
import sys
import sysconfig
import threading
from contextvars import ContextVar

from . import lines_ran

DIR = os.environ.get("CRUMBTRAIL_FILES_RAN_DIR", "")
TOOL = 4  # one of the numbers Python leaves free for tools like this one

#: Decorators that hook a function into what any request may do.
HOOKS_IN = {"receiver", "listens_for", "connect", "register"}

_ran = ContextVar("crumbtrail_files_ran", default=None)
_NOT_THE_APPS = tuple({sysconfig.get_path(name) + os.sep for name in ("stdlib", "platstdlib", "purelib", "platlib")} | {os.path.dirname(__file__) + os.sep, "<"})


@functools.cache
def own(path):
    return not path.startswith(_NOT_THE_APPS) and "-packages" + os.sep not in path


def listen():
    lines_ran.listen()
    if not DIR:
        return
    if sys.version_info >= (3, 12):
        started = sys.monitoring.events.PY_START
        if sys.monitoring.get_tool(TOOL) is None:
            sys.monitoring.use_tool_id(TOOL, "crumbtrail")
            sys.monitoring.register_callback(TOOL, started, _started)
            sys.monitoring.set_events(TOOL, started)
    else:
        threading.setprofile(_called)
        sys.setprofile(_called)


def _started(code, _):
    if not own(code.co_filename):
        return sys.monitoring.DISABLE  # a library's function is asked about once
    ran = _ran.get()
    if ran is not None:
        ran.add(code.co_filename)


def _called(frame, event, _):
    if event == "call":
        ran = _ran.get()
        if ran is not None and own(frame.f_code.co_filename):
            ran.add(frame.f_code.co_filename)


def begin(request):
    if not DIR or not request.replayed:
        return None
    if sys.version_info < (3, 12) and sys.getprofile() is None:
        sys.setprofile(_called)
    return _ran.set(set())


def end(token, request):
    if token is None:
        return
    ran = _ran.get()
    _ran.reset(token)
    try:
        _write(ran, request)
    except OSError:
        pass  # the request stays unknown to the check; the app goes on


def _write(ran, request):
    loaded = len(sys.modules)
    files = set(_of_every_request(loaded)).union(ran, *(_given_to(file, True, loaded) for file in ran))
    text = "\n".join(sorted(files)) + "\n"
    name = hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()
    kept = os.path.join(DIR, name + ".set")
    if not os.path.isfile(kept):
        part = f"{kept[:-4]}.{os.getpid()}-{threading.get_ident()}.part"
        with open(part, "w") as out:
            out.write(text)
        os.replace(part, kept)
    with open(os.path.join(DIR, "ran.log"), "a") as out:
        try:
            import fcntl

            fcntl.flock(out, fcntl.LOCK_EX)
        except ImportError:
            pass  # not on this system: one short write at the end of a file
        out.write(f"{request.id.removesuffix('.j')} {name}\n")


@functools.lru_cache(maxsize=2)
def _modules(_loaded):
    """The app's own modules, by name."""
    return {name: module.__file__ for name, module in list(sys.modules.items()) if getattr(module, "__file__", None) and own(module.__file__)}


@functools.lru_cache(maxsize=2)
def _of_every_request(loaded):
    modules = _modules(loaded)
    files = set(modules.values())
    imported = {modules[name] for file in files for name in _read(file).modules if name in modules}
    settings = modules.get(os.environ.get("DJANGO_SETTINGS_MODULE"))
    hooks_in = {file for file in files if _read(file).hooks_in}
    return (files - imported) | hooks_in | (_given_to(settings, False, loaded) if settings else set())


@functools.lru_cache(maxsize=20000)
def _given_to(file, whole, loaded):
    """The files that give `file` something other than a function; with `whole` also what only its functions use."""
    modules, found, seen = _modules(loaded), set(), set()

    def uses(source, whole):
        for module, name, parts in _read(source).uses if whole else _read(source).uses_as_loaded:
            if f"{module}.{name}" in modules:
                for part in parts:
                    look(f"{module}.{name}", part)
            else:
                look(module, name)

    def look(module, name):
        if (module, name) in seen or module not in modules:
            return
        seen.add((module, name))
        source = _read(modules[module])
        if name == "*":
            for each in source.defined:
                look(module, each)
        elif (what := source.defined.get(name)) is None or what == "value":
            if modules[module] not in found:
                found.add(modules[module])
                uses(modules[module], False)
        elif what != "function":
            look(*what)

    uses(file, whole)
    return found


class _File:
    def __init__(self):
        self.modules = set()  # names of all modules it imports
        self.defined = {}  # its names: "function", "value", or the module and name it has them from
        self.hooks_in = False  # whether loading it does something to others
        self.uses = set()  # what it imports: module, name, and what of that is used where it is a module
        self.uses_as_loaded = set()  # the same, without what only its functions use


@functools.cache
def _read(file):
    read = _File()
    try:
        with open(file, "rb") as source:
            tree = ast.parse(source.read())
    except (OSError, SyntaxError, ValueError):
        return read
    package = next((m.__package__ for m in list(sys.modules.values()) if getattr(m, "__file__", None) == file), None) or ""
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                above, _, last = alias.name.rpartition(".")
                imports.append((alias.asname or alias.name, above, last) if alias.asname or not above else (None, alias.name, "*"))
                read.modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            try:
                base = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
            except ImportError:
                continue
            for alias in node.names:
                imports.append((alias.asname or alias.name, base, alias.name))
                read.modules.update((base, f"{base}.{alias.name}"))
    for body, uses in ((tree, read.uses), (_without_functions(tree), read.uses_as_loaded)):
        named, parts = set(), {}
        for node in ast.walk(body) if isinstance(body, ast.AST) else body:
            if isinstance(node, ast.Name):
                named.add(node.id)
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                parts.setdefault(node.value.id, set()).add(node.attr)
        uses.update((base, name, frozenset(parts.get(known, ()))) for known, base, name in imports if name == "*" or known in named)
    _define(tree.body, read, {known: (base, name) for known, base, name in imports})
    return read


def _without_functions(node):
    """Every node that is run when the file is loaded."""
    for child in ast.iter_child_nodes(node):
        yield child
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for part in [*child.decorator_list, *child.args.defaults, *filter(None, child.args.kw_defaults)]:
                yield from ast.walk(part)
        elif not isinstance(child, ast.Lambda):
            yield from _without_functions(child)


def _define(body, read, imports):
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            read.defined[node.name] = "function" if not isinstance(node, ast.ClassDef) or _only_functions(node) else "value"
            named = {getattr(part, "attr", getattr(part, "id", None)) for decorator in node.decorator_list for part in ast.walk(decorator)}
            read.hooks_in |= bool(named & HOOKS_IN)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                known = alias.asname or alias.name
                if known in imports:
                    read.defined[known] = imports[known]
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                read.defined.update((part.id, "value") for part in ast.walk(target) if isinstance(part, ast.Name))
        elif isinstance(node, ast.If):
            if not any(isinstance(part, ast.Name) and part.id == "__name__" for part in ast.walk(node.test)):
                _define(node.body + node.orelse, read, imports)
        elif isinstance(node, ast.Try):
            _define([*node.body, *(line for handler in node.handlers for line in handler.body), *node.orelse, *node.finalbody], read, imports)
        elif not (isinstance(node, ast.Pass) or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            read.hooks_in = True


def _only_functions(node):
    """Whether a class is nothing but its functions. One with a parent may replace what the parent does."""
    held = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Pass)
    return not (node.bases or node.keywords or node.decorator_list) and all(isinstance(line, held) or isinstance(line, ast.Expr) and isinstance(line.value, ast.Constant) for line in node.body)
