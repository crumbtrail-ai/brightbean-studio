# Python because it runs inside the app's own runtime (see __init__.py).
"""
Django: says in each answer who was signed in, and on a private copy runs a recorded request as that user.
In the settings, "crumbtrail_app.identity.Identity" goes first into MIDDLEWARE: what the others save, such as the session, is
then tied to the request too. An app with API keys of its own adds two lines where it finds a key: see shared.py.
"""

from django.conf import settings
from django.contrib import auth
from django.contrib.auth import get_user_model
from django.utils.functional import SimpleLazyObject

from . import files_ran, run_aside, shared, tracing


class Identity:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        sent = request.headers.get("X-Crumbtrail-Request")
        if shared.must_ask(sent):
            tracing.look_for_mark()
        now = shared.request_of(sent, request.headers.get("X-Crumbtrail-Run-As"), request.headers.get("X-Crumbtrail-Replay-Key"))
        if now.replayed:
            run_aside.leave_ready()
        token = shared.begin(now)
        files = files_ran.begin(now)
        try:
            if now.as_key is not None:
                # The app's own function that finds the key asks for it (shared.key_given), once it sees that one was sent.
                request.META.setdefault("HTTP_AUTHORIZATION", "Bearer of-a-replay")
                request.__dict__.pop("headers", None)  # Django keeps them from when they were first read, just now
                request._dont_enforce_csrf_checks = True
            elif now.run_as is not None:
                run_as(request, now.run_as)
            response = self.get_response(request)
            now.user = signed_in(request)
            for name, value in shared.answer_headers(now).items():
                response.headers[name] = value
            return response
        finally:
            files_ran.end(files, now)
            shared.end(token)


def run_as(request, user_id):
    """Called only when both locks are open. The app's own sign-in decides whether there is such a user, who may sign in."""
    for path in settings.AUTHENTICATION_BACKENDS:
        backend = auth.load_backend(path)
        try:
            user = backend.get_user(user_id) if hasattr(backend, "get_user") else None
        except (ValueError, TypeError, get_user_model().DoesNotExist):
            user = None
        if user is not None:
            user.backend = path
            request._cached_user = user  # where Django's AuthenticationMiddleware looks before it asks the session
            request._force_auth_user = user  # where Django REST Framework looks for a user it is given
            request._dont_enforce_csrf_checks = True  # the recorded form token belongs to a session that is not here
            return


def signed_in(request):
    """Who the app found to be signed in. A request that never asked is not made to ask."""
    user = getattr(request, "user", None)
    if isinstance(user, SimpleLazyObject):
        user = getattr(request, "_cached_user", None) or getattr(request, "_acached_user", None)
    return user.pk if user is not None and user.is_authenticated else None
