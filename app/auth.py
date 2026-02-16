from __future__ import annotations

import hmac
from functools import wraps
from typing import Any, Callable, TypeVar

from flask import jsonify, redirect, request, session, url_for


SESSION_AUTH_KEY = "videodrop_authenticated"
ViewFunc = TypeVar("ViewFunc", bound=Callable[..., Any])


def verify_pin(submitted_pin: str, expected_pin: str) -> bool:
    submitted = (submitted_pin or "").strip()
    expected = (expected_pin or "").strip()
    return hmac.compare_digest(submitted, expected)


def is_authenticated() -> bool:
    return bool(session.get(SESSION_AUTH_KEY))


def log_in() -> None:
    session[SESSION_AUTH_KEY] = True
    session.permanent = True


def log_out() -> None:
    session.pop(SESSION_AUTH_KEY, None)


def login_required(view: ViewFunc) -> ViewFunc:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if is_authenticated():
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": {
                            "code": "UNAUTHORIZED",
                            "message": "Please log in first.",
                        },
                    }
                ),
                401,
            )
        return redirect(url_for("main.login"))

    return wrapped  # type: ignore[return-value]
