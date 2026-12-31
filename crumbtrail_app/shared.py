# Python because it runs inside the app's own runtime (see __init__.py). What every framework's hook shares.
"""
A request that came through the recorder has an id. What it saves in Postgres is marked with that id, in the database's own
change log. On a private copy a recorded request can also be run as the user who made it. That needs both of these:

  1. The app's environment holds CRUMBTRAIL_REPLAY_KEY, 32 characters or more, and the request sends the same key.
  2. The app's database holds the mark that Crumbtrail writes into a private copy when it makes one: a digest of that key in
     crumbtrail_scan.copy_mark. Crumbtrail never writes to a live database, so a key set there by mistake opens nothing.

Never set the key where real people use the app all the same: the log says so when it is set.
"""

import hashlib
import hmac
import itertools
import logging
import os
import re
import time
from contextvars import ContextVar

OF_RECORDER = re.compile(r"[0-9a-f]{1,16}\.[0-9]{1,20}")
OF_REPLAY = re.compile(r"s\.[0-9]{1,18}")
OF_COMMAND = re.compile(r"t[0-9a-f]+-[0-9]+\..{1,110}")

COPY_MARK = "select 1 from crumbtrail_scan.copy_mark where key_digest = %(id)s"
MARK = "select pg_logical_emit_message(true, 'crumbtrail:request', %(id)s) where not pg_is_in_recovery()"
# On a private copy the transaction is named too, so that new rows get the same numbers in every run.
NAME = "select set_config('crumbtrail.request', %(id)s, true)"

FIRST = r"(?:\s|/\*.*?\*/|--[^\n]*\n)*"  # a statement may begin with comments, such as the name of what sends it
# The mark never goes before one of these: Postgres takes a transaction's isolation level only ahead of any other statement.
READS = re.compile(FIRST + r"(select|show|set|reset|savepoint|release|begin|commit|rollback|explain|declare|fetch|close|values|table)\b", re.I | re.S)
SAVES = re.compile(FIRST + r"((insert|update|delete|merge)\b|with\b.*\b(insert|update|delete|merge)\b)", re.I | re.S)
UNDONE = re.compile(FIRST + r"rollback\s+to\b", re.I | re.S)


class Request:
    """One request, job or command that is under way."""

    def __init__(self, id=None, replayed=False, run_as=None):
        self.id = id  # None: it did not come through the recorder
        self.replayed = replayed  # both locks are open
        self.run_as = run_as  # the user to run as; only ever set when both locks are open
        self.user = None  # who is signed in, as the app says
        self.queued = []  # names of the jobs it queued


_now = ContextVar("crumbtrail_request", default=None)
#: What this process does by itself, when it is one command: see tracing.py.
command = None


def now():
    return _now.get() or command


def begin(request):
    return _now.set(request)


def end(token):
    _now.reset(token)


def key():
    """The key of a replay. One short enough to be guessed is none."""
    said = os.environ.get("CRUMBTRAIL_REPLAY_KEY", "")
    return said if len(said) >= 32 else ""


def digest():
    return hashlib.sha256(key().encode()).hexdigest()


def warn_of_key():
    if os.environ.get("CRUMBTRAIL_REPLAY_KEY"):
        logging.getLogger("crumbtrail").critical(
            "CRUMBTRAIL_REPLAY_KEY is set for this app. That belongs only on a private copy made by Crumbtrail. "
            "If real people use this app, remove it now."
        )


def last_id(sent):
    """The recorder adds its id after any that a caller sent."""
    return (sent or "").rsplit(",", 1)[-1].strip()


look_for_mark = None  # how to ask the database, set by the framework's hook
_copy_of = None  # the key whose mark the database was seen to hold


def is_copy_known():
    """A yes holds for the life of the process, a no does not."""
    return bool(key()) and _copy_of == key()


def copy_seen(holds_mark):
    global _copy_of
    _copy_of = key() if holds_mark and key() else None
    return is_copy_known()


def must_ask(sent):
    """Whether the database is to be asked for the mark now. Without a key it never is."""
    return bool(key()) and OF_REPLAY.fullmatch(last_id(sent)) is not None and not is_copy_known()


def request_of(sent, run_as=None, sent_key=None):
    """Whatever has another form than an id is none."""
    id = last_id(sent)
    if is_copy_known() and OF_REPLAY.fullmatch(id):
        allowed = hmac.compare_digest(key().encode(), (sent_key or "").encode())
        return Request(id, True, run_as if allowed and run_as else None)
    return Request(id if OF_RECORDER.fullmatch(id) else None)


def job_of(by):
    """A job, by the id it took along."""
    now = request_of(by)
    if now.id is None and OF_COMMAND.fullmatch(by):
        now.id = by
    if now.id is not None:
        now.id += ".j"
    return now


def answer_headers(request):
    """Only a request that came through the recorder is told these, and the recorder takes them off again."""
    if request.id is None:
        return {}
    told = {}
    if request.user is not None and len(str(request.user).encode()) <= 128:
        told["X-Crumbtrail-User"] = str(request.user)
    if request.queued:
        told["X-Crumbtrail-Queued"] = ",".join(request.queued) if request.replayed else str(len(request.queued))
    return told


_runs = itertools.count()


def command_id(name, with_more):
    """Names a command or task that nobody's request started. What it was called with is never written: a password may be in it."""
    return f"t{int(time.time()):x}-{os.getpid() * 1000000 + next(_runs)}.{name[:100]}{' ...' if with_more else ''}"


def hold(id):
    """On a private copy a command that works by the clock, beside the app, waits for as long as the copy is there."""
    if key() and id.split(".", 1)[1] in os.environ.get("CRUMBTRAIL_HOLD", "").split("\n"):
        while True:
            time.sleep(3600)


_takes = {}  # by database: whether it lets the app write a mark


def _mark(place, id, run):
    """Marks the open transaction. The first time on a database it is tried so that the transaction stays as it was if it fails."""
    if place in _takes:
        return run(MARK, id)
    run("savepoint crumbtrail", id)
    try:
        run(MARK, id)
    except Exception:
        run("rollback to savepoint crumbtrail", id)
        _takes[place] = False
    else:
        run("release savepoint crumbtrail", id)
        _takes[place] = True


def before(sql, state, alone, run, place=""):
    """
    Called before each statement on a connection to Postgres. Writes the id once into each transaction that saves something;
    a request that only reads pays nothing, and one on a database that takes no mark saves as ever. `state` is a dict of that
    connection, emptied by `new_transaction`; `run` runs a statement there; `place` tells one database from another. Returns True for a save outside a transaction (`alone`): the caller gives it one, and calls this again.
    """
    request = now()
    if UNDONE.match(sql):
        new_transaction(state)  # the mark may be undone with the rest: the next save writes it again
    if request is None or request.id is None or _takes.get(place) is False:
        return False
    if alone:
        return SAVES.match(sql) is not None
    if state.get("marked") != request.id and not READS.match(sql):
        state["marked"] = request.id
        _mark(place, request.id, run)
        state["marked"] = request.id  # trying it may have undone a savepoint, which forgets this
        if request.replayed:
            run(NAME, request.id)
    return False


def new_transaction(state):
    state.pop("marked", None)
