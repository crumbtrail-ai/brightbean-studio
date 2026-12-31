# Python because it runs inside the app's own runtime (see __init__.py).
"""
Celery: a job takes along the id of the request that queued it, and what it saves is marked with that id and ".j". A task
nobody's request queued, a scheduled one most often, is named by its name, never by what it was called with.
"""

import os
import time

from celery.signals import beat_init, before_task_publish, task_postrun, task_prerun, worker_init

from . import files_ran, shared

_under_way = {}


@worker_init.connect(weak=False)
@beat_init.connect(weak=False)
def rests(**_):
    """An image that holds all of an app starts a worker beside the web server. On a private copy a check runs the jobs of each request
    itself, right after it: this one waits for as long as the copy is there."""
    if shared.key() and "*workers" in os.environ.get("CRUMBTRAIL_HOLD", "").split("\n"):
        while True:
            time.sleep(3600)


@before_task_publish.connect(weak=False)
def queued(sender=None, headers=None, **_):
    now = shared.now()
    if now is not None and now.id is not None and headers is not None:
        headers["crumbtrail"] = now.id.removesuffix(".j")
        now.queued.append(str(sender).replace(",", " "))


@task_prerun.connect(weak=False)
def starts(task_id=None, task=None, args=None, kwargs=None, **_):
    sent = {**(task.request.headers or {}), **vars(task.request)}
    by = sent.get("crumbtrail")
    if by is not None:
        if shared.must_ask(by):
            shared.look_for_mark()
        now = shared.job_of(by)
    elif shared.now() is not None:
        return  # run at once, inside what called it
    else:
        now = shared.Request(shared.command_id(task.name, bool(args or kwargs)))
    _under_way[task_id] = (shared.begin(now), files_ran.begin(now), now)


@task_postrun.connect(weak=False)
def ended(task_id=None, **_):
    if task_id in _under_way:
        token, files, now = _under_way.pop(task_id)
        files_ran.end(files, now)
        shared.end(token)
