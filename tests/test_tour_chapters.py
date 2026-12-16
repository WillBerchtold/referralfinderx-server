"""The tour's chapter table, pinned.

The web app's tour source is the source: `CHAPTERS` and `OLD_CHAPTER_IDS`.
A change there is a change here, and this test is what says so.
"""
from app import tour_chapters as T


def test_the_current_chapters_in_tour_order():
    assert T.CHAPTERS == (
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


def test_the_old_chapter_ids():
    assert T.OLD_CHAPTER_IDS == {
        "start": "start", "search": "search", "results": "results", "saved": "saved", "groups": "groups",
        "record": "record", "maintain": "maintain", "add": "add", "help": "help", "team": "help",
        "review": "review", "lists": "lists", "history": "history", "analytics": "analytics",
        "master": "dashboard", "settings": "settings",
    }


def test_every_old_id_lands_on_a_current_chapter():
    assert set(T.OLD_CHAPTER_IDS.values()) <= set(T.TITLES)


def test_a_current_id_is_itself():
    for cid, title in T.CHAPTERS:
        assert T.chapter_ref(cid) == {"id": cid, "title": title}


def test_an_old_id_is_its_row():
    assert T.chapter_ref("master") == {"id": "dashboard", "title": "The dashboard"}
    assert T.chapter_ref("team") == {"id": "help", "title": "Help and tickets"}


def test_an_id_with_no_row_is_getting_around():
    for saved in ("no-such-chapter", "", None, 7, ["search"], {"id": "search"}):
        assert T.chapter_ref(saved) == {"id": "start", "title": "Getting around"}
