# Python because it runs inside the app's own runtime (see __init__.py).
"""
FastAPI (or any Starlette app) with SQLAlchemy or SQLModel. Where the app is made:

    from crumbtrail_app.fastapi import Crumbtrail
    app.add_middleware(Crumbtrail, engine=engine)

FastAPI leaves sign-in to the app, so two lines go into its own function that finds the user, here for the user table User:

    if user := crumbtrail.run_as(lambda id: session.get(User, id)): return user     # first; None unless on a private copy
    crumbtrail.signed_in(user.id)                                                     # last, once the user is known

Where requests are signed with keys of the app's own, two more go where it finds a key: see shared.py.

A queue worker calls listen(engine) once at its start.
"""

from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from . import files_ran, shared

_listening = False


def listen(engine):
    global _listening
    if _listening:
        return
    _listening = True
    if not hasattr(engine, "sync_engine"):

        def look_for_mark():
            with engine.connect() as connection:
                return _look_for_mark(connection)

        shared.look_for_mark = look_for_mark
    shared.warn_of_key()
    files_ran.listen()
    event.listen(Engine, "begin", lambda conn: shared.new_transaction(conn.info.setdefault("crumbtrail", {})))
    event.listen(Engine, "before_cursor_execute", _statement)
    try:
        from . import jobs  # noqa: F401
    except ImportError:
        pass  # the app has no Celery


def _statement(conn, cursor, statement, parameters, context, executemany):
    if conn.dialect.name == "postgresql":
        shared.before(statement, conn.info.setdefault("crumbtrail", {}), False, lambda mark, id: conn.execute(_text(mark), {"id": id} if "%(id)s" in mark else {}), conn.engine.url)


def _text(mark):
    return text(mark.replace("%(id)s", ":id"))


def signed_in(user_id):
    if (now := shared.now()) is not None:
        now.user = user_id


def run_as(find):
    """The user a replayed request is to run as, found by `find`; None in every other case, so always on a live app."""
    now = shared.now()
    if now is None or now.run_as is None or now.as_key is not None:
        return None  # one that was signed with a key is let in by that key
    try:
        user = find(now.run_as)
    except Exception:
        user = None  # not an id of this app: nobody
    if user is not None:
        now.user = now.run_as
    return user


def _look_for_mark(connection):
    """The second lock: the app's database holds the mark of this key."""
    try:
        holds = connection.dialect.name == "postgresql" and connection.execute(_text(shared.COPY_MARK), {"id": shared.digest()}).first() is not None
    except SQLAlchemyError:
        holds = False  # no such table: not a copy
    return shared.copy_seen(holds)


class Crumbtrail:
    def __init__(self, app, engine):
        self.app, self.engine = app, engine
        listen(engine)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        given = {}
        for name, value in scope["headers"]:
            if name.startswith(b"x-crumbtrail-"):
                given[name.decode("latin-1")] = value.decode("latin-1")  # of several, the last
        sent = given.get("x-crumbtrail-request")
        if shared.must_ask(sent):
            await self.look_for_mark()
        now = shared.request_of(sent, given.get("x-crumbtrail-run-as"), given.get("x-crumbtrail-replay-key"))
        if (now.run_as is not None or now.as_key is not None) and not any(name == b"authorization" for name, _ in scope["headers"]):
            # The recorded token is not here. The app looks for one before it asks who the user is.
            scope = {**scope, "headers": [*scope["headers"], (b"authorization", b"Bearer of-a-replay")]}

        async def tell(message):
            if message["type"] == "http.response.start":
                told = [(name.lower().encode(), value.encode()) for name, value in shared.answer_headers(now).items()]
                message = {**message, "headers": [*message.get("headers", []), *told]}
            await send(message)

        token, files = shared.begin(now), files_ran.begin(now)
        try:
            await self.app(scope, receive, tell)
        finally:
            files_ran.end(files, now)
            shared.end(token)

    async def look_for_mark(self):
        if hasattr(self.engine, "sync_engine"):
            async with self.engine.connect() as connection:
                await connection.run_sync(_look_for_mark)
        else:
            await run_in_threadpool(shared.look_for_mark)
