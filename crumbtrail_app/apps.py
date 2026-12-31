# Python because it runs inside the app's own runtime (see __init__.py).
from django.apps import AppConfig


class Crumbtrail(AppConfig):
    """Django: in INSTALLED_APPS as "crumbtrail_app", so that queue workers and commands have the hooks too."""

    name = "crumbtrail_app"

    def ready(self):
        from . import files_ran, shared, tracing

        shared.warn_of_key()
        tracing.listen()
        files_ran.listen()
        try:
            from . import jobs  # noqa: F401
        except ImportError:
            pass  # the app has no Celery
