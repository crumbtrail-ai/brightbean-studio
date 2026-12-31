# Python because it runs inside the app's own runtime (see __init__.py).
"""
In the build with a change, on a check's private copy only: writes down which lines of the changed files ran, so that the check can name those
that nothing recorded runs. Off unless CRUMBTRAIL_LINES_RAN_DIR is set. The folder holds the list of the changed files; what is written beside it
is the usual form of a coverage report (LCOV). Each line is told once, when it first runs, so an app that is killed has told all it ran.

Only lines inside functions are told. The rest of a file runs when it is loaded, which says nothing of what people did.
"""

import ast
import dis
import os
import sys
import threading
import uuid

DIR = os.environ.get("CRUMBTRAIL_LINES_RAN_DIR", "")
TOOL = 3  # one of the numbers Python leaves free for tools like this one
FUNCTION = 1  # the mark of a function's code, which that of a file or a class does not have

_changed = set()  # names of the changed files, without their folders: which of two alike it is, the check knows
_told = set()  # files whose lines were listed
_part = {}  # by file and line, the other lines of the same statement, which Python does not name
_ran = set()  # (file, line)
_out = {}  # by process: a fork writes a file of its own
_lock = threading.RLock()


def listen():
    if not DIR or _changed:
        return
    try:
        with open(os.path.join(DIR, "changed")) as names:
            _changed.update(os.path.basename(name) for name in names.read().splitlines() if name.endswith(".py"))
    except OSError:
        return
    if not _changed:
        return
    if sys.version_info >= (3, 12):
        events = sys.monitoring.events
        if sys.monitoring.get_tool(TOOL) is not None:
            return
        sys.monitoring.use_tool_id(TOOL, "crumbtrail lines")
        sys.monitoring.register_callback(TOOL, events.PY_START, _started)
        sys.monitoring.register_callback(TOOL, events.LINE, _line)
        sys.monitoring.set_events(TOOL, events.PY_START)
    else:
        threading.settrace(_called)
        sys.settrace(_called)
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if file and os.path.basename(file) in _changed:
            _tell(file)


def _started(code, _):
    if os.path.basename(code.co_filename) in _changed:
        _tell(code.co_filename)
        if code.co_flags & FUNCTION:
            sys.monitoring.set_local_events(TOOL, code, sys.monitoring.events.LINE)
    return sys.monitoring.DISABLE  # each piece of code is asked about once


def _line(code, line):
    _did(code.co_filename, line)
    return sys.monitoring.DISABLE


def _called(frame, event, _):
    code = frame.f_code
    if os.path.basename(code.co_filename) not in _changed:
        return None
    _tell(code.co_filename)
    return _step if code.co_flags & FUNCTION else None


def _step(frame, event, _):
    if event == "line":
        _did(frame.f_code.co_filename, frame.f_lineno)
    return _step


def _did(file, line):
    if (file, line) not in _ran:
        _ran.add((file, line))
        _write(file, [f"DA:{line},1", *(f"DA:{part},1" for part in _part.get(file, {}).get(line, ()))])


def _tell(file):
    if file in _told:
        return
    _told.add(file)
    try:
        with open(file, "rb") as source:
            text = source.read()
        whole, tree = compile(text, file, "exec", dont_inherit=True), ast.parse(text)
    except (OSError, SyntaxError, ValueError):
        return
    said = []
    _list(whole, said)
    can = {int(line[3:-2]) for line in said if line.startswith("DA:")}
    _part[file] = {}
    lines = text.decode(errors="replace").splitlines()
    for node in ast.walk(tree):
        # A long text or list is one step for Python, which names its first line alone.
        if isinstance(node, ast.stmt) and not hasattr(node, "body") and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            own = range(node.lineno, node.end_lineno + 1)
            stands_for = next((line for line in own if line in can), None)
            for line in own if stands_for else ():
                if line not in can and any(map(str.isalnum, lines[line - 1])) and not lines[line - 1].lstrip().startswith("#"):
                    _part[file].setdefault(stands_for, []).append(line)
                    said.append(f"DA:{line},0")
    _write(file, said)


def _list(code, said):
    if code.co_flags & FUNCTION:
        if not code.co_name.startswith("<"):
            said.append(f"FN:{code.co_firstlineno},{code.co_name}")
        lines = {line for _, line in dis.findlinestarts(code) if line}
        if len(lines) > 1:
            lines.discard(code.co_firstlineno)  # it only declares the function
        said.extend(f"DA:{line},0" for line in sorted(lines))
    for inner in code.co_consts:
        if hasattr(inner, "co_consts"):
            _list(inner, said)


def _write(file, said):
    if not said:
        return
    try:
        with _lock:
            name = _out.get(os.getpid()) or _out.setdefault(os.getpid(), os.path.join(DIR, f"lines-{uuid.uuid4().hex}.info"))
            with open(name, "a") as out:
                out.write("\n".join([f"SF:{file}", *said, "end_of_record", ""]))
    except OSError:
        pass  # these lines stay unknown to the check; the app goes on
