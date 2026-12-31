# Python because it runs inside the app's own runtime (see __init__.py).
"""Django: writes the id of what is under way into the database's change log, beside what it saves. Postgres only."""

import os
import sys

from django.db import DatabaseError, connection, connections, transaction
from django.db.backends.signals import connection_created

from . import shared

#: Commands that serve others and never end by themselves: what they do is not theirs.
SERVE = {"runserver", "testserver", "shell", "dbshell", "qcluster", "rqworker", "celery"}


def listen():
    connection_created.connect(attach, dispatch_uid="crumbtrail")
    for open in connections.all(initialized_only=True):
        attach(open)
    if os.path.basename(sys.argv[0]) in ("manage.py", "django-admin") and len(sys.argv) > 1 and sys.argv[1] not in SERVE:
        shared.command = shared.Request(shared.command_id(sys.argv[1], len(sys.argv) > 2))
        shared.hold(shared.command.id)


def look_for_mark():
    """The second lock: the app's default database holds the mark of this key."""
    holds = False
    try:
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(shared.COPY_MARK, {"id": shared.digest()})
                holds = cursor.fetchone() is not None
    except DatabaseError:
        pass  # no such table: not a copy
    return shared.copy_seen(holds)


shared.look_for_mark = look_for_mark


def attach(connection, **_):
    if connection.vendor == "postgresql":
        connection.crumbtrail = {}
        if statement not in connection.execute_wrappers:
            connection.execute_wrappers.append(statement)


def statement(execute, sql, params, many, context):
    db = context["connection"]
    text = sql if isinstance(sql, str) else str(sql)

    def run(mark, id):
        with db.connection.cursor() as cursor:  # the driver's own cursor: this does not come back here
            cursor.execute(mark, {"id": id})

    def before():
        idle = db.connection.info.transaction_status == 0
        if idle:
            shared.new_transaction(db.crumbtrail)
        return shared.before(text, db.crumbtrail, idle and db.get_autocommit(), run, db.alias)

    if before():
        # A save outside a transaction gets one of its own. It succeeds or fails exactly as it would alone.
        with transaction.atomic(using=db.alias):
            before()
            return execute(sql, params, many, context)
    return execute(sql, params, many, context)
