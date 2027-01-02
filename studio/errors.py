"""Errors the HTTP server turns into a status code."""
from __future__ import annotations


class NotFound(KeyError):
    """A project, shot, candidate or reference that doesn't exist: the server answers 404.

    Any other ``KeyError`` inside the studio is a bug (for example a key a shot has but the things
    group doesn't) and is answered 500 with its traceback in the log, so it never looks like
    "Not found"."""
