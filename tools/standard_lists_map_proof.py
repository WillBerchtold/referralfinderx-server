#!/usr/bin/env python3
"""Standard-lists mapping proof. Read-only, local Postgres copies only.

For every org: every insurance option, specialty and subspecialty catalog row -> one class (app/standard_map.py)
and its target reference id or vocabulary key; plus every insurance merge conflict (office id, plan ids).

  python3 tools/standard_lists_map_proof.py \
      --db postgresql://postgres@127.0.0.1:54317/<local copy> \
      --reference <data dir>/insurance/insurance-tree-<version>.json \
      --engine <data repo root> \
      --out <results dir>/map-proof.json \
      --owner-dir <results dir>/owner-only

Writes the proof JSON (ids, classes, targets and counts only; the run's sha256) and, under --owner-dir,
insurance-owner-list.csv and specialties-owner-list.csv: the rows of class `owner`, which a person decides by
hand, with their names (the only place names go; never read back into a report).
Stdout: counts only. Passes (exit 0) when every row has a class, each org's class counts sum to its totals, and the
`owner` rows are exactly the CSV's `owner` rows. The session is READ ONLY; a host other than 127.0.0.1/localhost or a
port other than 54317 is refused.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent  # tools/
ROOT = HERE.parent  # the repository root, which holds the `app` package
for _path in (HERE, ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from app import standard_map as sm  # noqa: E402
from app.vocabulary import Vocabulary  # noqa: E402

LOCAL_HOSTS = ("127.0.0.1", "localhost")
LOCAL_PORT = 54317
INS_CSV = "insurance-owner-list.csv"
SPEC_CSV = "specialties-owner-list.csv"
INS_CSV_CLASSES = ("owner", "notes")          # notes rows retire into the notes line; the CSV lists each


def check_local_url(url: str) -> None:
    """The shared guard (db_url_guard.classify_url) must call it a local Postgres, and on the proof's port."""
    import db_url_guard

    try:
        role = db_url_guard.classify_url(url)
    except db_url_guard.DbUrlRefused:
        role = None
    u = urlparse(url)
    if role != db_url_guard.LOCAL_POSTGRES or u.hostname not in LOCAL_HOSTS or u.port != LOCAL_PORT:
        raise SystemExit("refused: the proof reads local copies only (127.0.0.1:%d)" % LOCAL_PORT)


def _sha_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _check_sidecar(path: Path) -> None:
    side = Path(str(path)[:-len(".json")] + ".sha256") if str(path).endswith(".json") else None
    if side is not None and side.exists():
        want = side.read_text(encoding="utf-8").split()[0].strip().lower()
        if want != _sha_file(path):
            raise SystemExit("refused: the reference file does not match its .sha256")


# ---- read (local copy, read only) --------------------------------------------------------------------------------
def collect(url: str) -> dict:
    """{org id: {states, plans, statuses, touched, specialties, subspecialties}}; core organizations left out."""
    import psycopg2

    check_local_url(url)
    conn = psycopg2.connect(url)
    try:
        conn.set_session(readonly=True, autocommit=False)
        cur = conn.cursor()
        cur.execute("select id from organizations where kind::text <> 'core' order by id")
        orgs = {r[0]: {"states": set(), "plans": [], "statuses": [], "touched": {},
                       "specialties": [], "subspecialties": []} for r in cur.fetchall()}
        cur.execute("select distinct o.org_id, coalesce(t.state, '') from offices o "
                    "left join towns t on t.id = o.town_id")
        for org, st in cur.fetchall():
            if org in orgs:
                orgs[org]["states"].add(st)
        cur.execute("select org_id, id, name from insurance_plans order by org_id, id")
        for org, pid, name in cur.fetchall():
            if org in orgs:
                orgs[org]["plans"].append((pid, name))
        cur.execute("select p.org_id, s.office_id, s.plan_id, s.status::text from office_insurance_status s "
                    "join insurance_plans p on p.id = s.plan_id order by 1, 2, 3")
        for org, office, pid, status in cur.fetchall():
            if org in orgs:
                orgs[org]["statuses"].append((office, pid, status))
        cur.execute("select org_id, id, touched_fields from offices where touched_fields is not null")
        for org, office, tf in cur.fetchall():
            if org in orgs:
                tf = json.loads(tf) if isinstance(tf, str) else tf
                t = sm.touched_plan_ids(tf)
                if t:
                    orgs[org]["touched"][office] = t
        for table, key in (("specialties", "specialties"), ("subspecialties", "subspecialties")):
            cur.execute(f"select org_id, id, name, vocab_key from {table} order by org_id, id")
            for org, rid, name, vk in cur.fetchall():
                if org in orgs:
                    orgs[org][key].append((rid, name, vk))
        conn.rollback()
    finally:
        conn.close()
    for o in orgs.values():
        o["states"] = {s for s in o["states"] if s} or set()
    return orgs


# ---- classify (pure) ---------------------------------------------------------------------------------------------
def _block(classes, rows):
    counts = {c: 0 for c in classes}
    for r in rows:
        counts[r["class"]] += 1
    return {"total": len(rows), "counts": counts, "rows": rows}


def build(orgs: dict, inputs: sm.InsuranceInputs, vocab: Vocabulary):
    """-> (proof doc without the run sha, insurance CSV rows, specialty CSV rows)."""
    doc = {"orgs": {}}
    ins_csv, spec_csv = [], []
    for org_id in sorted(orgs):
        o = orgs[org_id]
        rows, targets = [], {}
        for pid, name in o["plans"]:
            m = sm.classify_insurance(name, set(o["states"]), inputs)
            rows.append({"id": pid, "class": m.cls, "targets": list(m.targets), "reason": m.reason})
            if m.targets:
                targets[pid] = m.targets
            if m.cls in INS_CSV_CLASSES:
                ins_csv.append({"org_id": org_id, "row": "plan", "plan_id": pid, "office_id": "", "class": m.cls,
                                "reason": m.reason, "name": name})
        conflicts = sm.merge_conflicts(targets, o["statuses"], o["touched"])
        names = dict(o["plans"])
        for c in conflicts:
            if c.owner:
                ins_csv.append({"org_id": org_id, "row": "conflict", "plan_id": " ".join(map(str, c.plan_ids)),
                                "office_id": c.office_id, "class": "conflict", "reason": c.target,
                                "name": " | ".join(names.get(p, "") for p in c.plan_ids)})
        ins = _block(sm.INSURANCE_CLASSES, rows)
        ins["conflicts"] = [{"office_id": c.office_id, "plan_ids": list(c.plan_ids), "target": c.target,
                             "keep_plan_id": c.keep_plan_id, "resolution": c.resolution, "owner": c.owner}
                            for c in conflicts]
        ins["states_read"] = sorted(o["states"])
        entry = {"insurance": ins}
        for kind, key in (("specialty", "specialties"), ("subspecialty", "subspecialties")):
            srows = []
            for rid, name, vk in o[key]:
                m = sm.classify_specialty(name, vk, vocab, kind)
                srows.append({"id": rid, "class": m.cls, "targets": list(m.targets),
                              "proposal": m.proposal})
                if m.cls == "owner":
                    spec_csv.append({"org_id": org_id, "kind": kind, "row_id": rid, "class": "owner",
                                     "proposal": m.proposal, "name": name})
            entry[key] = _block(sm.SPECIALTY_CLASSES, srows)
        doc["orgs"][org_id] = entry
    return doc, ins_csv, spec_csv


def verify(doc: dict, ins_csv: list, spec_csv: list) -> dict:
    """The pass conditions: every row classed, counts sum to totals, owner rows == CSV owner rows."""
    classed = sums = True
    owner_ins, owner_spec, notes_rows, owner_conf = set(), set(), set(), set()
    for org_id, e in doc["orgs"].items():
        for key, classes in (("insurance", sm.INSURANCE_CLASSES), ("specialties", sm.SPECIALTY_CLASSES),
                             ("subspecialties", sm.SPECIALTY_CLASSES)):
            b = e[key]
            classed &= all(r["class"] in classes for r in b["rows"])
            sums &= sum(b["counts"].values()) == b["total"] == len(b["rows"])
            for r in b["rows"]:
                if r["class"] == "owner":
                    kind = {"insurance": "insurance", "specialties": "specialty",
                            "subspecialties": "subspecialty"}[key]
                    (owner_ins if key == "insurance" else owner_spec).add((org_id, kind, r["id"]))
                if key == "insurance" and r["class"] == "notes":
                    notes_rows.add((org_id, r["id"]))
        owner_conf |= {(org_id, c["office_id"], tuple(c["plan_ids"]))
                       for c in e["insurance"]["conflicts"] if c["owner"]}
    csv_owner_ins = {(r["org_id"], "insurance", r["plan_id"]) for r in ins_csv if r["class"] == "owner"}
    csv_notes = {(r["org_id"], r["plan_id"]) for r in ins_csv if r["class"] == "notes"}
    csv_conf = {(r["org_id"], r["office_id"], tuple(int(x) for x in r["plan_id"].split()))
                for r in ins_csv if r["class"] == "conflict"}
    csv_owner_spec = {(r["org_id"], r["kind"], r["row_id"]) for r in spec_csv if r["class"] == "owner"}
    equal = (csv_owner_ins == owner_ins and csv_owner_spec == owner_spec and csv_notes == notes_rows
             and csv_conf == owner_conf
             and len(ins_csv) == len(owner_ins) + len(notes_rows) + len(owner_conf)
             and len(spec_csv) == len(owner_spec))
    return {"every_row_classed": bool(classed), "counts_sum_to_totals": bool(sums),
            "owner_rows_equal_csv": bool(equal), "passed": bool(classed and sums and equal)}


def _write_csv(path: Path, rows: list, cols: tuple) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def run(orgs: dict, inputs: sm.InsuranceInputs, vocab: Vocabulary, out_json: Path, owner_dir: Path,
        inputs_sha: dict) -> dict:
    """Classify, verify, write the JSON and the two owner CSVs, print counts. Returns the verdict + run sha."""
    doc, ins_csv, spec_csv = build(orgs, inputs, vocab)
    verdict = verify(doc, ins_csv, spec_csv)
    doc = {"plan": "standard-lists mapping proof", "reference_version": inputs.reference.version,
           "inputs_sha256": dict(sorted(inputs_sha.items())), **doc, "verdict": verdict}
    body = json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    run_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    doc["run_sha256"] = run_sha
    out_json = Path(out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_csv(Path(owner_dir) / INS_CSV, ins_csv,
               ("org_id", "row", "plan_id", "office_id", "class", "reason", "name"))
    _write_csv(Path(owner_dir) / SPEC_CSV, spec_csv, ("org_id", "kind", "row_id", "class", "proposal", "name"))
    # stdout: ids and counts only
    for org_id, e in doc["orgs"].items():
        for key in ("insurance", "specialties", "subspecialties"):
            b = e[key]
            counts = " ".join(f"{c}={n}" for c, n in b["counts"].items() if n)
            print(f"{org_id} {key} total={b['total']} {counts}")
        conf = e["insurance"]["conflicts"]
        print(f"{org_id} insurance conflicts={len(conf)} owner={sum(1 for c in conf if c['owner'])}")
    print("csv rows: insurance=%d specialties=%d" % (len(ins_csv), len(spec_csv)))
    print("verdict: " + " ".join(f"{k}={v}" for k, v in verdict.items()))
    print("run_sha256=" + run_sha)
    return {**verdict, "run_sha256": run_sha}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default="postgresql://postgres@127.0.0.1:54317/rfx_geo_prod_base")
    ap.add_argument("--reference", required=True, help="engine data/insurance/insurance-tree-*.json (vendored bytes)")
    ap.add_argument("--engine", required=True, help="engine repo root (vocab/data/insurance-lines.json, "
                                                    "insurer-table.json)")
    ap.add_argument("--vocabulary", default=str(ROOT / "app" / "vocabulary.json"))
    ap.add_argument("--aliases", default=str(ROOT / "app" / "vocabulary_sources" / "insurer-aliases.json"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--owner-dir", required=True)
    a = ap.parse_args(argv)
    check_local_url(a.db)
    ref_path = Path(a.reference)
    if not ref_path.exists():
        raise SystemExit("refused: the reference file does not exist yet")
    _check_sidecar(ref_path)
    lines_path = Path(a.engine) / "vocab" / "data" / "insurance-lines.json"
    table_path = Path(a.engine) / "vocab" / "data" / "insurer-table.json"
    paths = {"reference": ref_path, "insurance_lines": lines_path, "insurer_table": table_path,
             "vocabulary": Path(a.vocabulary), "insurer_aliases": Path(a.aliases)}
    load = {k: json.loads(p.read_text(encoding="utf-8")) for k, p in paths.items()}
    inputs = sm.InsuranceInputs.build(load["reference"], load["insurance_lines"], load["insurer_table"],
                                      load["insurer_aliases"])
    vocab = Vocabulary(load["vocabulary"].get("entries", ()),
                       {e["key"]: e.get("sort_order", 0) for e in load["vocabulary"].get("entries", ())})
    result = run(collect(a.db), inputs, vocab, Path(a.out), Path(a.owner_dir),
                 {k: _sha_file(p) for k, p in paths.items()})
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
