"""Check a person's or a clinic's name as it was typed, and spell it in plain letters for the short names made from it.

Run by `./setup` inside the pinned Python image: a shell cannot tell an accented letter from a part of one.

    RFX_NAME="José Muñoz" python deploy/check_name.py

A name is 2 to 80 letters of any language, digits, spaces and . , ' & ( ) / + -. Exit 0 prints two lines: the name,
and the same name in lowercase a to z (empty for a name in another script). Exit 3 prints nothing: it is no such name.
"""
from __future__ import annotations

import os
import sys
import unicodedata

SIGNS = " .,'’&()/+-"
# Letters that do not come apart into a plain letter and an accent.
SPELLED = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ð": "d", "þ": "th", "ß": "ss", "æ": "ae", "œ": "oe", "ı": "i",
                         "’": "'"})
NOT_A_NAME = 3


def is_name(name: str) -> bool:
    return 2 <= len(name) <= 80 and all(
        c in SIGNS or c.isalpha() or c in "0123456789" or unicodedata.category(c) in ("Mn", "Mc") for c in name)


def in_plain_letters(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", name.lower().translate(SPELLED)) if c.isascii())


def main() -> int:
    try:
        name = unicodedata.normalize("NFC", os.environb.get(b"RFX_NAME", b"").decode("utf-8"))
    except UnicodeDecodeError:  # half a letter, left by a backspace in some terminals
        return NOT_A_NAME
    if not is_name(name):
        return NOT_A_NAME
    sys.stdout.buffer.write(f"{name}\n{in_plain_letters(name)}\n".encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
