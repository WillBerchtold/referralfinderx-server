"""Add the standard-name additions (app/vocabulary_sources/standard-names.json) to app/vocabulary.json.

    python3 tools/apply_standard_names.py [--check]

New entries get the key "<kind>:<slug of the name>" and the source "standard-names:<source>"; other spellings are
added to an existing entry's `replaces`. Nothing already in the file is changed or removed. A name (or spelling)
that the vocabulary already gives to another entry of the same kind is refused, and nothing is written. Running it
again on its own output changes nothing. The additions file's sha256 is recorded under `inputs.standard_names`.

--check only says whether the vocabulary already holds every addition (exit 1 when it does not).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VOCAB = ROOT / "app" / "vocabulary.json"
ADDITIONS = ROOT / "app" / "vocabulary_sources" / "standard-names.json"
KINDS = ("specialty", "subspecialty", "procedure", "condition", "test", "service")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def apply(vocab: dict, additions: dict, additions_sha: str) -> tuple[dict, list[str]]:
    entries = [dict(e) for e in vocab["entries"]]
    by_key = {e["key"]: e for e in entries}
    holder: dict[tuple[str, str], str] = {}
    for e in entries:
        for name in [e["canonical"], *e.get("replaces", ())]:
            holder.setdefault((e["kind"], _norm(name)), e["key"])
    problems: list[str] = []
    # A close call (a name left to a person's decision) is never made a spelling here.
    close = {_norm(c["printed"]) for c in vocab.get("close_calls", ())}

    def claim(kind: str, name: str, key: str) -> bool:
        if _norm(name) in close:
            problems.append(f"{name!r} is a close call; it is decided by a person, not added here")
            return False
        held = holder.get((kind, _norm(name)))
        if held is not None and held != key:
            problems.append(f"{name!r} ({kind}) already belongs to {held}")
            return False
        holder[(kind, _norm(name))] = key
        return held is None

    for raw in additions["entries"]:
        kind, name = raw["kind"], raw["canonical"]
        if kind not in KINDS:
            problems.append(f"{name!r}: unknown kind {kind!r}")
            continue
        key = f"{kind}:{_slug(name)}"
        for parent in raw.get("parents", ()):
            if parent not in by_key:
                problems.append(f"{name!r}: parent {parent} is not in the vocabulary")
        if key in by_key:
            continue        # added before
        claim(kind, name, key)
        spellings = [s for s in raw.get("replaces", ()) if claim(kind, s, key)]
        entry = {"abbreviation": raw.get("abbreviation", ""), "canonical": name, "key": key, "kind": kind,
                 "look_alikes": [], "not_same": [], "note": "", "parents": list(raw.get("parents", ())),
                 "replaces": sorted(spellings), "reserved": False, "rule": "canonical",
                 "sort_order": 0, "sources": [f"standard-names:{raw['source']}"], "stands_for": []}
        entries.append(entry)
        by_key[key] = entry
    for raw in additions["spellings"]:
        entry = by_key.get(raw["key"])
        if entry is None:
            problems.append(f"no entry {raw['key']} for the spellings {raw['add']}")
            continue
        new = [s for s in raw["add"] if claim(entry["kind"], s, entry["key"])]
        if new:
            entry["replaces"] = sorted([*entry.get("replaces", ()), *new])
    out = dict(vocab)
    out["entries"] = sorted(entries, key=lambda e: e["key"])
    out["inputs"] = dict(vocab["inputs"], standard_names={
        "path": "app/vocabulary_sources/standard-names.json", "sha256": additions_sha})
    return out, problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    raw = ADDITIONS.read_bytes()
    vocab = json.loads(VOCAB.read_text(encoding="utf-8"))
    out, problems = apply(vocab, json.loads(raw), hashlib.sha256(raw).hexdigest())
    if problems:
        print("refused, nothing written:\n  " + "\n  ".join(problems))
        return 2
    text = json.dumps(out, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    if args.check:
        same = text == VOCAB.read_text(encoding="utf-8")
        print("the vocabulary holds every addition" if same else "the vocabulary lacks additions")
        return 0 if same else 1
    VOCAB.write_text(text, encoding="utf-8")
    kinds = {}
    for e in out["entries"]:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
    print(f"{VOCAB.name}: {len(out['entries'])} entries {kinds}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
