"""The guided tour's chapters, as the API names them (training
layer 1). The one place in the API that knows them.

Copied from the web app's `src/lib/tutorial.ts` (`CHAPTERS` and `OLD_CHAPTER_IDS`):
`CHAPTERS` (id and title, in tour order) and `OLD_CHAPTER_IDS` (an id an
older tour saved in `ui_prefs.tour.chapter`, to the chapter of this tour that
does the same job). `tests/test_tour_chapters.py` pins both tables, so a
change in the app's tour is a change here in the same reviewed step.

`chapter_of` is the app's `tourChapterOf`: a current id is itself, an old id
is its row, and an id with no row is `start` (Getting around).
"""
from __future__ import annotations

# (id, title), in tour order.
CHAPTERS: tuple[tuple[str, str], ...] = (
    ("start", "Getting around"),
    ("search", "Searching"),
    ("record", "Reading a record"),
    ("groups", "Groups and practices"),
    ("results", "Columns and export"),
    ("saved", "Saved searches"),
    ("help", "Help and tickets"),
    ("settings", "Settings"),
    ("maintain", "Keeping records right"),
    ("add", "Adding offices and many at once"),
    ("review", "Reviewing updates"),
    ("lists", "Advanced settings"),
    ("history", "Directory history"),
    ("analytics", "Analytics"),
    ("dashboard", "The dashboard"),
    ("master-settings", "Master settings"),
    ("finish", "All done"),
)

TITLES: dict[str, str] = dict(CHAPTERS)

# An older tour's chapter id -> the chapter of this tour that does the same job.
OLD_CHAPTER_IDS: dict[str, str] = {
    "start": "start",
    "search": "search",
    "results": "results",
    "saved": "saved",
    "groups": "groups",
    "record": "record",
    "maintain": "maintain",
    "add": "add",
    "help": "help",
    "team": "help",
    "review": "review",
    "lists": "lists",
    "history": "history",
    "analytics": "analytics",
    "master": "dashboard",
    "settings": "settings",
}

FALLBACK = "start"


def chapter_of(saved_id) -> str:
    """A saved chapter id as a chapter of this tour."""
    if isinstance(saved_id, str):
        if saved_id in TITLES:
            return saved_id
        if saved_id in OLD_CHAPTER_IDS:
            return OLD_CHAPTER_IDS[saved_id]
    return FALLBACK


def chapter_ref(saved_id) -> dict:
    """`{"id", "title"}` for a saved chapter id."""
    cid = chapter_of(saved_id)
    return {"id": cid, "title": TITLES[cid]}
