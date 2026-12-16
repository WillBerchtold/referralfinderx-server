"""Production settings for Turnstile and CORS use `is_production`.
Development sign-in separately requires `app_env` to equal "development".
"""
from __future__ import annotations

import os
from collections.abc import Mapping

SETTING = "APP_ENV"
_NOT_PRODUCTION = frozenset({"", "development", "dev", "local", "test"})


def app_env(environ: Mapping[str, str] | None = None) -> str:
    """The `APP_ENV` value, trimmed and lower-cased ("" when unset)."""
    environ = os.environ if environ is None else environ
    return (environ.get(SETTING) or "").strip().lower()


def is_production(environ: Mapping[str, str] | None = None) -> bool:
    return app_env(environ) not in _NOT_PRODUCTION
