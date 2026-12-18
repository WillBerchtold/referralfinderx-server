"""A yes or no cell, read by one closed rule: a plan taken or not, new patients, children, Spanish.

An answer is stored only when the WHOLE cell is a plain answer from the closed lists below ("Y", "No",
"Accepting", "Not taken", "In-network", a check mark), compared with case, accents, spacing and a final period set
aside. Anything else is unknown: a plain answer followed by more words ("Y - 3 month wait", "Si - solo ingles"),
"N/A", "Not sure", "Closed Saturdays", "0+". A cell holding anything but letters, digits, spaces, hyphens and
apostrophes is never a plain answer, so no note is ever split off and read. The web app asks the person about each
value left unknown, and sends the answer as a plain yes or no.

A lone 0 or 1 is an answer only in a column that holds nothing but 0 and 1 (`binary`).

The web app reads cells by the same rule (src/lib/plainAnswers.ts), and both test suites read one file of cases
(tests/data/plain-answers.json here, src/test/plain-answers.json there).
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable

YES, NO, UNKNOWN = "Y", "N", "U"
KINDS = ("insurer", "new_patients", "pedi", "spanish")

_WORD = re.compile(r"[a-z0-9]+")
_YES_MARKS = {"✓", "✔", "☑", "✅", "🗸"}
_NO_MARKS = {"✗", "✘", "☒", "❌", "✕", "✖"}

_COMMON_YES = {"y", "yes", "yes yes", "true", "x", "si", "accepting", "accepted", "accepts", "open", "taken",
               "taking", "takes"}
_COMMON_NO = {"n", "no", "false", "closed", "full", "not accepting", "not accepted", "not taken", "not taking",
              "declined", "does not take", "doesn't take", "do not take"}

_YES_IN = {
    "insurer": {"in network", "in-network", "in net", "inn", "par", "participating", "contracted", "credentialed",
                "accept", "take"},
    "new_patients": {"accepting new patients", "taking new patients", "open to new patients", "accepting new",
                     "accepting patients", "taking new", "open panel", "panel open", "accepting new pts",
                     "yes accepting", "new patients welcome"},
    "pedi": {"kids only", "children only", "child only", "pediatric only", "pediatrics only", "peds only",
             "pedi only", "pediatric", "pediatrics", "peds", "all ages", "sees children", "children", "kids",
             "children welcome"},
    "spanish": {"s", "se habla", "habla espanol", "se habla espanol", "spanish", "espanol", "bilingual",
                "spanish spoken", "speaks spanish", "si se habla"},
}
_NO_IN = {
    "insurer": {"out of network", "out-of-network", "oon", "non-par", "nonpar", "non par", "non-participating",
                "non participating", "not participating", "not in network", "not contracted", "termed", "terminated",
                "not credentialed"},
    "new_patients": {"not accepting new patients", "not taking new patients", "closed to new patients",
                     "panel closed", "closed panel", "panel full", "full panel", "not accepting patients",
                     "no new patients"},
    "pedi": {"adults only", "adult only", "18 and over", "18 and up", "18 and older", "over 18", "21 and over",
             "no kids", "no children", "no peds", "no pediatrics", "adults"},
    "spanish": {"english only", "no spanish"},
}

# "18+" in a children column: adults only.
_PLUS_AGE = re.compile(r"^\s*(\d{1,2})\s*\+\s*$")
# The only characters a plain answer holds; anything else ("-" with spaces, ":", "(", "/") makes it more than one.
_PLAIN_TEXT = re.compile(r"[a-z0-9' -]+")

# Cells that say plainly the answer is not known: unknown, and not counted as a cell that was not plain.
_SAID_UNKNOWN = {"u", "unknown"}
# Whole cells that are no answer, read before any note is looked for ("N/A" is not an N with a note).
_NOT_ANSWERS = _SAID_UNKNOWN | {"n a", "na", "not applicable", "not sure", "unsure", "tbd", "idk", "maybe",
                                "varies", "pending", "call", "ask", "y n", "yes no", "yes or no", "y or n"}


def fold(text: str) -> str:
    """A cell's words, lower case, accents and punctuation set aside: "Sí." is "si", "N/A" is "n a"."""
    plain = unicodedata.normalize("NFKD", (text or "").replace("’", "'"))
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    return " ".join(_WORD.findall(plain.casefold()))


def _whole(raw: str) -> str:
    """The whole cell as the lists hold it: lower case, accents set aside, spacing collapsed, a final period off;
    '' when it holds anything else ("Y - 3 month wait", "Y/N", "Yes (waitlist)")."""
    plain = unicodedata.normalize("NFKD", raw.replace("’", "'"))
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch)).casefold()
    if "\n" in plain or "\r" in plain:
        return ""  # two lines are more than one answer
    plain = " ".join(plain.split()).rstrip(".").strip()
    return plain if _PLAIN_TEXT.fullmatch(plain) else ""


def _plain(key: str, kind: str) -> str:
    if key in _COMMON_YES or key in _YES_IN.get(kind, ()):
        return YES
    if key in _COMMON_NO or key in _NO_IN.get(kind, ()):
        return NO
    return ""


def answer(cell: str, kind: str, binary: bool = False) -> str:
    """Y, N or U for one cell of a yes or no column of `kind` (insurer, new_patients, pedi, spanish); '' for a
    blank cell. `binary`: the column holds nothing but 0 and 1, so 1 is a yes and 0 a no."""
    raw = (cell or "").strip()
    if not raw:
        return ""
    if raw in _YES_MARKS:
        return YES
    if raw in _NO_MARKS:
        return NO
    if "?" in raw or "¿" in raw:
        # A question mark is doubt: "Yes?", "Spanish/Portuguese?".
        return UNKNOWN
    if binary and raw in ("0", "1"):
        return YES if raw == "1" else NO
    key = fold(raw)
    if key in _NOT_ANSWERS:
        return UNKNOWN
    if kind == "pedi":
        age = _PLUS_AGE.match(raw)
        if age and int(age.group(1)) >= 18:
            return NO
    whole = _whole(raw)
    return (_plain(whole, kind) or UNKNOWN) if whole else UNKNOWN


def is_binary(cells: Iterable[str]) -> bool:
    """Whether a column holds nothing but 0 and 1 (blanks aside), and at least one of them."""
    seen = False
    for cell in cells:
        t = (cell or "").strip()
        if not t:
            continue
        if t not in ("0", "1"):
            return False
        seen = True
    return seen


def not_plain(cell: str, kind: str, binary: bool = False) -> bool:
    """A filled cell left unknown because it is not a plain answer (counted for the review)."""
    return answer(cell, kind, binary) == UNKNOWN and fold(cell) not in _SAID_UNKNOWN


def counted(counter: Counter) -> list[dict]:
    """The cells that were not plain, most often first: [{text, count}]."""
    return [{"text": t, "count": n} for t, n in sorted(counter.items(), key=lambda x: (-x[1], x[0].casefold()))]
