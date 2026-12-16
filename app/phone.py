"""One shape for every phone and fax number the directory stores: 262-555-0123.

Real submissions varied on nothing but phone punctuation, and even that in
two forms -- most numbers already dashed, a few in the (262) 555-0123 shape.
So this is the only normalizer that gets built; whitespace, casing and
acronym rules stay out because nothing observed needs them.

The rule is deliberately narrow: a value that is exactly a ten-digit North
American number (a leading country-code 1 allowed) is re-punctuated, and
anything else is stored as typed, trimmed. "262-555-0123 ext 4" keeps its
extension; a nine-digit typo is kept for the reviewer to see rather than
silently reshaped into something that looks right. Search already compares
numbers with separators stripped, so this changes what is stored, never what
matches.

Applied server-side at every write: change-request submission (so the queue
shows what will be stored), approval (so requests submitted before this rule
still land canonical) and the two direct steward routes.
"""
import re

PHONE_FIELDS = ("phone", "fax")
_NOT_A_DIGIT = re.compile(r"\D")
CANONICAL = re.compile(r"^\d{3}-\d{3}-\d{4}$")


def canonical_phone(value):
    """`262-555-0123` for a ten-digit number in any punctuation; otherwise the
    value as typed, trimmed. None stays None."""
    if value is None:
        return None
    text = str(value).strip()
    digits = _NOT_A_DIGIT.sub("", text)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return text
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"


def canonicalise_fields(fields: dict) -> dict:
    """A copy of `fields` with every phone-shaped key canonicalized. Keys that
    are absent stay absent -- a change request that does not mention the fax
    must not start mentioning it."""
    out = dict(fields)
    for key in PHONE_FIELDS:
        if key in out and isinstance(out[key], str):
            out[key] = canonical_phone(out[key])
    return out
