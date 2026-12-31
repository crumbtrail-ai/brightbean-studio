# Python because it runs inside the app's own runtime: thin hooks into Django, FastAPI, SQLAlchemy and Celery, no logic of
# Crumbtrail's own. What the marks they write mean is decided by Crumbtrail, elsewhere. Needs nothing the app does not have.
#
# For whoever checks this folder before it goes into an app:
#   shared.py     the locks, the request's id, and the marks in the database. Read this one first.
#   identity.py   Django: who is signed in, and running as a user on a private copy.
#   fastapi.py    the same for FastAPI, and the marks for SQLAlchemy.
#   tracing.py    Django: the marks for what the ORM saves.
#   jobs.py       Celery: a job carries the id of the request that queued it.
#   files_ran.py, lines_ran.py and run_aside.py: used only on a private copy.
