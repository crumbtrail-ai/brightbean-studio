# Python because it runs inside the app's own runtime (see __init__.py).
"""
On the copy of a check only: runs what the app does beside its requests. For .crumbtrail/scan.json, where PROJECT is what
"celery -A" is given:
    "jobs":   "python -m crumbtrail_app.run_aside PROJECT jobs"     every job that is queued, and those they queue; then ends
    "timers": "python -m crumbtrail_app.run_aside PROJECT timer"    the scheduled task or Django command whose name follows
A job that is to wait is not run. An app takes seconds to load and a check calls this often, so the first call leaves a
process behind that does the work for the next ones. It listens on a socket only this user can open, and ends when nobody
asked it anything for ten minutes. So that the first call need not wait either, the app leaves such a process ready at the
first request of a replay; a call uses it only when it has the settings of that call.
"""

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import traceback

from . import shared

IDLE_SECONDS = 600
LOAD_SECONDS = 240
OTHER = "other settings"
_left = False


def main(*words):
    if not shared.key():
        sys.exit("This runs only on a private copy made by Crumbtrail.")
    # One process for each copy and app: both are told by the environment, and each check has a key of its own.
    about = json.dumps([sorted(os.environ.items()), os.getcwd(), words[0]])
    folder = os.path.join(tempfile.gettempdir(), "crumbtrail-" + hashlib.sha256(about.encode()).hexdigest()[:24])
    if words[1] == "serve":
        return serve(words[0], folder)
    if words[1] == "ready":
        return wait_ready(words[0])
    answer = ask(ready_folder(), [settings(), *words]) if words[1] in ("jobs", "timer") else None
    if not answer or answer == OTHER:
        answer = ask(folder, words[1:]) or start_and_ask(folder, words)
    if answer != "done":
        sys.exit(answer)


def settings():
    """What a process is told by its environment, but for what a shell notes there by itself."""
    return {name: value for name, value in os.environ.items() if name not in ("PWD", "OLDPWD", "SHLVL", "_")}


def ready_folder():
    return os.path.join(tempfile.gettempdir(), "crumbtrail-ready-" + hashlib.sha256(json.dumps([shared.key(), os.getcwd()]).encode()).hexdigest()[:24])


def leave_ready():
    """Called at each request of a replay; the first of them leaves the process behind, whichever of the app's processes takes it."""
    global _left
    if _left or "celery" not in sys.modules:
        return
    _left = True
    try:
        folder = ready_folder()
        os.mkdir(folder, 0o700)
        with open(os.path.join(folder, "log"), "w") as log:
            subprocess.Popen([sys.executable, "-W", "ignore", "-m", __name__, folder, "ready"], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    except OSError:
        pass  # another process did, or it cannot be done here: the first call loads the app then


def ask(folder, words):
    try:
        with socket.socket(socket.AF_UNIX) as line:
            line.connect(os.path.join(folder, "line"))
            line.sendall(json.dumps(words).encode() + b"\n")
            return line.makefile().read()
    except (FileNotFoundError, ConnectionError):
        return None


def start_and_ask(folder, words):
    os.makedirs(folder, mode=0o700, exist_ok=True)
    said = os.path.join(folder, "log")
    with open(said, "w") as log:
        served = subprocess.Popen([sys.executable, "-m", __spec__.name, words[0], "serve"], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    ends = time.monotonic() + LOAD_SECONDS
    while time.monotonic() < ends and served.poll() is None:
        if answer := ask(folder, words[1:]):
            return answer
        time.sleep(0.05)
    with open(said) as log:
        return "The app did not load.\n" + log.read()[-2000:]


def load(project):
    from celery.app.utils import find_app

    app = find_app(project)
    app.loader.import_default_modules()
    return app


def serve(project, folder):
    app = load(project)
    listen(folder, lambda asked: run(app, *asked))


def wait_ready(folder):
    """What takes longest is loaded before anyone asks; which project it is, the first call says. Who asks meanwhile waits."""
    apps = {}

    def asked(words):
        theirs, project, *what = words
        if any(os.environ.get(name) != value for name, value in theirs.items()):
            return OTHER
        if project not in apps:
            apps[project] = load(project)
        run(apps[project], *what)

    def before():
        import celery  # noqa: F401

        if os.environ.get("DJANGO_SETTINGS_MODULE"):
            import django

            django.setup()
            sys.modules["django.db"].connections.close_all()

    listen(folder, asked, before)


def listen(folder, does, before=lambda: None):
    place = os.path.join(folder, "line")
    with socket.socket(socket.AF_UNIX) as line:
        if os.path.exists(place):
            os.remove(place)
        line.bind(place)
        line.listen()
        line.settimeout(IDLE_SECONDS)
        before()
        while True:
            try:
                asked, _ = line.accept()
            except TimeoutError:
                return
            with asked:
                try:
                    answer = does(json.loads(asked.makefile().readline())) or "done"
                except Exception:
                    answer = traceback.format_exc()
                asked.sendall(answer.encode())


def on_copy():
    """The key alone opens nothing: here every job of a queue is taken, which must never be the live one's."""
    return shared.is_copy_known() or (shared.look_for_mark is not None and shared.look_for_mark())


def run(app, what, name=None):
    try:
        if not on_copy():
            raise RuntimeError("This runs only on a private copy made by Crumbtrail, and this app's database is none.")
        if what == "jobs":
            while run_queued(app):
                pass
        elif name in app.tasks:
            app.tasks[name].apply(throw=True)
        else:
            from django.core.management import call_command

            token = shared.begin(shared.Request(shared.command_id(name, False)))
            try:
                call_command(name)
            finally:
                shared.end(token)
    finally:
        if "django.db" in sys.modules:
            sys.modules["django.db"].connections.close_all()  # the copy may be put back before the next call


def run_queued(app):
    from celery.app.trace import trace_task

    ran = False
    with app.connection_for_read() as connection:
        for queue in app.amqp.queues.values():
            while (message := queue(connection.default_channel).get(no_ack=True)) is not None:
                headers = message.headers
                args, kwargs, embed = message.decode()
                if headers.get("eta") is None and headers["task"] in app.tasks:
                    request = {**headers, **embed, "args": args, "kwargs": kwargs, "is_eager": False, "delivery_info": message.delivery_info}
                    trace_task(app.tasks[headers["task"]], headers["id"], args, kwargs, request, app=app)
                    ran = True
    return ran


if __name__ == "__main__":
    main(*sys.argv[1:])
