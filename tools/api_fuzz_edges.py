"""
The exact half of the API fuzz pass: every
integer parameter of every GET route, one at a time, at values past what Postgres can hold, signed in as each
account named on the command line. Any 500 fails.

Why exact and not left to Schemathesis: at CI depth its random search can miss a single bad value such as
GET /offices?offset=2**63 (Postgres 22003, a 500 before the API bounded it), even over tens of thousands of
generated requests. A value past bigint is one value, not a search.

    FUZZ_URL=http://127.0.0.1:8790 SUPABASE_JWT_SECRET=... python tools/api_fuzz_edges.py owner@example.org lite@example.org
"""
import os
import subprocess
import sys
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
EDGES = (2 ** 63, -(2 ** 63) - 1, 10 ** 30, 2 ** 31)
FILLERS = {"string": "a", "boolean": "true", "number": "1"}


def _type(param: dict) -> str:
    schema = param.get("schema") or {}
    for option in [schema] + list(schema.get("anyOf") or []):
        if option.get("type") and option.get("type") != "null":
            return "uuid" if option.get("format") == "uuid" else option["type"]
    return "string"


def _filler(param: dict):
    kind = _type(param)
    if kind == "uuid":
        return str(uuid.uuid4())
    if kind == "integer":
        return "1"
    return FILLERS.get(kind, "a")


def cases(spec: dict):
    """(path, params, label) for every integer parameter of every GET operation, at every edge value."""
    for template, item in sorted(spec.get("paths", {}).items()):
        op = item.get("get")
        if not op:
            continue
        params = [p for p in item.get("parameters", []) + op.get("parameters", []) if p.get("in") in ("path", "query")]
        for target in params:
            if _type(target) != "integer":
                continue
            for edge in EDGES:
                path, query = template, {}
                for p in params:
                    value = str(edge) if p is target else (_filler(p) if p.get("in") == "path" or p.get("required")
                                                           else None)
                    if value is None:
                        continue
                    if p["in"] == "path":
                        path = path.replace("{" + p["name"] + "}", value)
                    else:
                        query[p["name"]] = value
                yield path, query, f"GET {template} {target['name']}={edge}"


def main(emails: list[str]) -> int:
    base = os.environ.get("FUZZ_URL", "http://127.0.0.1:8790")
    spec = httpx.get(f"{base}/openapi.json", timeout=30).json()
    todo = list(cases(spec))
    failures = []
    for email in emails:
        token = subprocess.run([sys.executable, str(ROOT / "tools" / "api_fuzz_seed.py"), "token", email],
                               capture_output=True, text=True, check=True).stdout.strip()
        with httpx.Client(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=30) as client:
            for path, query, label in todo:
                status = client.get(path, params=query).status_code
                if status >= 500:
                    failures.append(f"{status} {label} ({email.split('@')[0]})")
    print(f"edge sweep: {len(todo)} requests per account, {len(emails)} accounts, {len(failures)} server errors")
    for line in failures:
        print("  " + line)
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))
