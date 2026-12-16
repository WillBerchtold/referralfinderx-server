"""The product name the API shows people: mail subjects, mail text and the API's page title.

`APP_NAME` sets it; unset or blank, it is ReferralFinderX. The rule matches the web app's `VITE_APP_NAME`, so
one value works for both. The code is licensed under Apache-2.0; the ReferralFinderX name is not (TRADEMARKS.md).
A deployment that offers the service to other people sets its own name here.
"""
import os
import re

SETTING = "APP_NAME"
DEFAULT_APP_NAME = "ReferralFinderX"

# Plain text, 1 to 40 characters: a letter or digit first, then letters, digits, spaces and . , ' ’ & + -.
# No angle bracket, quote mark or other markup character gets through, so the name is safe in mail text and,
# once escaped, in mail HTML.
_PLAIN_NAME = re.compile(r"[^\W_](?:[^\W_]|[ .,'’&+-]){0,39}")


class AppNameError(ValueError):
    """`APP_NAME` is set to something other than plain text."""


def resolve_app_name(value: str | None) -> str:
    """The name to show: the trimmed value, or the default when unset or blank."""
    raw = (value or "").strip()
    if not raw:
        return DEFAULT_APP_NAME
    if not _PLAIN_NAME.fullmatch(raw):
        raise AppNameError(
            f"{SETTING} must be plain text of 1 to 40 characters (letters, digits, spaces and . , ' & + -)")
    return raw


APP_NAME = resolve_app_name(os.environ.get(SETTING))
