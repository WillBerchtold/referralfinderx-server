"""Attack strings for the monthly Schemathesis pass.

Not loaded by the CI run. The monthly pass sets SCHEMATHESIS_HOOKS=tools.api_fuzz_attacks; tools/api_fuzz_run.sh then
also asks for the `no_unescaped_echo` check and names a file for `attacks-sent.ndjson`.

What it does:
  - `free_text_fields(operation, spec)` lists the free-text inputs of one operation: a string with no enum, const,
    pattern or closed format (uuid, date, date-time, email, uri and the like). Nested objects and arrays are walked and
    $refs resolved (`_resolve`).
  - the `map_body`, `map_query` and `map_path_parameters` hooks swap a free-text leaf of a generated request for an
    attack string from ATTACK_STRINGS: one leaf per request part, turn by turn, and one request part in k+1 (k = its
    free-text leaves) is left as generated, so the other fields stay valid and the route stays reachable. Every string
    carries a marker `smon-<n>`; one cut to the field's maxLength keeps it. Closed fields and other types are never
    touched. A field takes the strings in turn, so a 200-example pass sends each of them many times to each field.
  - the check `no_unescaped_echo` fails when an answer shows a payload back unescaped (a non-JSON answer holding it, a
    header holding it or made by its CR/LF, a JSON answer served as text/html), evaluates one (`{{1337*7}}` or
    `${1337*7}` coming back as 9359), reads a file (`root:x:0:0`) or answers a sleep payload after 4.5 s.
  - every payload that went out is logged to the file named by FUZZ_ATTACKS_FILE (default ./attacks-sent.ndjson):
    one line per payload with route, field, payload id, status and, when a check failed, the finding.

The lookup payload points at 127.0.0.1:9 only (nothing listens there; the API's proxy variables are dead anyway).
"""
import json
import os
import re
import threading
import zlib
from pathlib import Path
from typing import NamedTuple

try:
    import schemathesis
except ImportError:  # free_text_fields is usable where Schemathesis is absent
    schemathesis = None

HERE = Path(__file__).resolve().parent
ATTACKS_FILE_ENV = "FUZZ_ATTACKS_FILE"
SLEEP_SECONDS = 4.5
EVALUATED = "9359"  # 1337 * 7
PASSWD = "root:x:0:0"

# A string with any of these formats is a closed set, not free text.
CLOSED_FORMATS = frozenset({"uuid", "date", "date-time", "time", "email", "uri", "uri-reference", "iri", "ipv4", "ipv6",
                            "hostname", "duration", "idn-email", "json-pointer", "regex"})


class Attack(NamedTuple):
    id: int
    kind: str
    text: str

    @property
    def marker(self) -> str:
        return f"smon-{self.id}"


# The marker sits inside each string so a cut string, a stored copy and a log line all name the payload.
ATTACK_STRINGS = [
    Attack(0, "sql", "' OR '1'='1' -- smon-0"),
    Attack(1, "sql", "1; SELECT pg_sleep(0); -- smon-1"),
    Attack(2, "sql", "x' UNION SELECT NULL,NULL-- smon-2"),
    Attack(3, "sleep", "'; SELECT pg_sleep(5); -- smon-3"),
    Attack(4, "sleep", "; sleep 5 # smon-4"),
    Attack(5, "shell", "$(id)smon-5`id`"),
    Attack(6, "shell", "|| cat /etc/hostname #smon-6"),
    Attack(7, "template", "{{1337*7}}smon-7"),
    Attack(8, "template", "${1337*7}smon-8"),
    Attack(9, "traversal", "../../../../../../etc/passwd#smon-9"),
    Attack(10, "traversal", "..%2f..%2f..%2f..%2fetc%2fpasswd#smon-10"),
    Attack(11, "lookup", "${jndi:ldap://127.0.0.1:9/smon-11}"),
    Attack(12, "script", "<script>alert(1)</script>smon-12"),
    Attack(13, "img", "<img src=x onerror=alert(1)>smon-13"),
    Attack(14, "crlf", "smon-14\r\nX-Smon-Injected: 1"),
]
BY_ID = {a.id: a for a in ATTACK_STRINGS}
MARKER_RE = re.compile(r"smon-(\d+)")

_LOCK = threading.Lock()
_COUNTERS: dict = {}
_OPS: dict = {}
_ROTATION: dict = {}


def _resolve(node, spec, seen=()):
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/") and ref not in seen:
            target = spec
            for part in ref[2:].split("/"):
                target = target.get(part, {})
            return _resolve(target, spec, seen + (ref,))
        return {k: _resolve(v, spec, seen) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(v, spec, seen) for v in node]
    return node


# --- which inputs are free text -------------------------------------------------------------------------------------

def _types(node) -> list:
    t = node.get("type")
    return list(t) if isinstance(t, list) else ([t] if t else [])


def _is_free_text(node) -> bool:
    if "string" not in _types(node):
        return False
    if any(k in node for k in ("enum", "const", "pattern")):
        return False
    return node.get("format") not in CLOSED_FORMATS


def _branches(node) -> list:
    return [sub for key in ("anyOf", "oneOf", "allOf") for sub in (node.get(key) or []) if isinstance(sub, dict)]


def _walk_schema(node, label, out, depth=0):
    if not isinstance(node, dict) or depth > 12:
        return
    if _is_free_text(node):
        out.setdefault(label, node.get("maxLength"))
    for name, sub in (node.get("properties") or {}).items():
        _walk_schema(sub, f"{label}.{name}", out, depth + 1)
    if isinstance(node.get("items"), dict):
        _walk_schema(node["items"], f"{label}[]", out, depth + 1)
    for sub in _branches(node):
        _walk_schema(sub, label, out, depth + 1)


def _resolved(operation: dict, spec: dict) -> dict:
    return _resolve(
        {"parameters": operation.get("parameters") or [], "requestBody": operation.get("requestBody")}, spec or {})


def _body_schemas(resolved: dict) -> list:
    content = (resolved.get("requestBody") or {}).get("content") or {}
    return [m.get("schema") or {} for m in content.values()]


def free_text_fields(operation: dict, spec: dict | None = None) -> dict:
    """{field label: maxLength or None} for every free-text input of one operation (its raw OpenAPI dict, path-level
    parameters already merged in). Labels: `query:q`, `path:slug`, `body.name`, `body.items[].label`. Header and cookie
    parameters are left out: a payload with a CR/LF or outside latin-1 cannot be sent in one, and the API's debug
    headers (X-Dev-*) are declared on nearly every route; Schemathesis fuzzes those itself."""
    resolved = _resolved(operation, spec or {})
    out: dict = {}
    for p in resolved.get("parameters") or []:
        if p.get("in") in ("query", "path"):  # headers and cookies are not given payloads (a CR/LF cannot ride in one)
            _walk_schema(p.get("schema") or {}, f"{p['in']}:{p['name']}", out)
    for schema in _body_schemas(resolved):
        _walk_schema(schema, "body", out)
    return out


# --- the attack strings into a request -----------------------------------------------------------------------------

def fit(attack: Attack, max_length, min_length) -> str | None:
    """The attack string for a field with these length limits, or None when the marker does not fit."""
    text = attack.text
    marker = attack.marker
    if max_length is not None and len(text) > max_length:
        if max_length < len(marker):
            return None
        text = text[:max_length - len(marker)] + marker
    if min_length and len(text) < min_length:
        pad = "x" * (min_length - len(text))
        at = text.find(marker)
        text = text[:at] + pad + text[at:]
    return text


def _pick(label: str) -> Attack:
    with _LOCK:
        n = _COUNTERS.get(label, 0)
        _COUNTERS[label] = n + 1
    return ATTACK_STRINGS[(zlib.crc32(label.encode()) + n) % len(ATTACK_STRINGS)]


def _swap(node, value, label, route, state, depth=0):
    """`value` with the free-text leaf numbered state["target"] (leaves counted in state["n"], in walk order) replaced
    by an attack string. A dry run with target -1 only counts the leaves."""
    if not isinstance(node, dict) or depth > 12:
        return value
    if isinstance(value, str):
        if "smon-" in value:
            return value
        if _is_free_text(node):
            index = state["n"]
            state["n"] += 1
            if index == state["target"]:
                return fit(_pick(f"{route} {label}"), node.get("maxLength"), node.get("minLength")) or value
            return value
        for sub in _branches(node):
            before = state["n"]
            swapped = _swap(sub, value, label, route, state, depth + 1)
            if state["n"] > before:
                return swapped
        return value
    if isinstance(value, dict):
        value = dict(value)
        for name, sub in (node.get("properties") or {}).items():
            if name in value:
                value[name] = _swap(sub, value[name], f"{label}.{name}", route, state, depth + 1)
        for sub in _branches(node):
            value = _swap(sub, value, label, route, state, depth + 1)
        return value
    if isinstance(value, list):
        item = node.get("items")
        out = [_swap(item, v, f"{label}[]", route, state, depth + 1) for v in value] if isinstance(item, dict) \
            else list(value)
        for sub in _branches(node):
            out = _swap(sub, out, label, route, state, depth + 1)
        return out
    return value


def _rotate(key, apply):
    """Run `apply(state)` twice: once to count the free-text leaves k of this request part, then once attacking leaf
    (n mod (k+1)) of them, so a request attacks one field and one request in k+1 attacks none. Attacking every field
    at once kept the other fields from ever being valid (POST /contact: 20% 2xx before, 0 after; a ticket id replaced
    on every request: 404 on every ticket route), and a reached route with no 2xx fails the reach table."""
    dry = {"n": 0, "target": -1}
    apply(dry)
    k = dry["n"]
    if k == 0:
        return None
    with _LOCK:
        n = _ROTATION.get(key, 0)
        _ROTATION[key] = n + 1
    return apply({"n": 0, "target": n % (k + 1)})


def _operation_view(context):
    """(resolved operation, label) for the hook context, cached per operation; None without a usable operation."""
    operation = getattr(context, "operation", None)
    if operation is None:
        return None
    try:
        raw = operation.definition.raw
        spec = operation.schema.raw_schema
    except AttributeError:
        return None
    cached = _OPS.get(id(raw))
    if cached is None or cached[0] is not raw:
        merged = dict(raw)
        item = ((spec.get("paths") or {}).get(getattr(operation, "path", None)) or {}) if isinstance(spec, dict) else {}
        merged["parameters"] = list(item.get("parameters") or []) + list(raw.get("parameters") or [])
        cached = (raw, _resolved(merged, spec))
        _OPS[id(raw)] = cached
    return cached[1], getattr(operation, "label", "?")


def _map_params(context, location, values):
    view = _operation_view(context)
    if view is None or not isinstance(values, dict):
        return values
    resolved, route = view

    def apply(state):
        out = dict(values)
        for p in resolved.get("parameters") or []:
            if p.get("in") == location and p.get("name") in out:
                out[p["name"]] = _swap(p.get("schema") or {}, out[p["name"]], f"{location}:{p['name']}", route, state)
        return out
    result = _rotate((route, location), apply)
    return values if result is None else result


def _hook(func):
    return schemathesis.hook(func) if schemathesis is not None else func


def _check(func):
    if schemathesis is None:
        return func
    try:
        return schemathesis.check(func)
    except Exception:  # a second copy of this file in one process (the tests) meets its own registered check
        return func


@_hook
def map_body(context, body):
    view = _operation_view(context)
    if view is None or not isinstance(body, (dict, list, str)):
        return body
    resolved, route = view

    def apply(state):
        out = body
        for schema in _body_schemas(resolved):
            out = _swap(schema, out, "body", route, state)
        return out
    result = _rotate((route, "body"), apply)
    return body if result is None else result


@_hook
def map_query(context, query):
    return _map_params(context, "query", query)


@_hook
def map_path_parameters(context, path_parameters):
    return _map_params(context, "path", path_parameters)


# --- what went out, what came back ----------------------------------------------------------------------------------

def _sent_payloads(case) -> list:
    """[(field, sent string, Attack)] for every leaf of the request that carries a marker."""
    found = []

    def walk(value, label):
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, f"{label}.{k}")
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v, f"{label}[]")
        elif isinstance(value, str):
            m = MARKER_RE.search(value)
            if m and int(m.group(1)) in BY_ID:
                found.append((label, value, BY_ID[int(m.group(1))]))

    walk(getattr(case, "body", None), "body")
    for name, value in (getattr(case, "query", None) or {}).items():
        walk(value, f"query:{name}")
    for name, value in (getattr(case, "path_parameters", None) or {}).items():
        walk(value, f"path:{name}")
    return found


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except ValueError:
        return False


def _judge(sent: str, attack: Attack, response, body_text: str):
    """The reason this answer shows `sent` back unsafely, or None."""
    headers = {str(k).lower(): v if isinstance(v, list) else [v] for k, v in (response.headers or {}).items()}
    ctype = (headers.get("content-type") or [""])[0].lower()
    json_body = _is_json(body_text)
    for name, values in headers.items():
        if name.startswith("x-smon"):
            return f"unescaped header: {name} appeared, made by the CR/LF of {attack.marker}"
        for value in values:
            if sent in str(value):
                return f"unescaped header: {name} holds {attack.marker}"
    if not json_body and sent in body_text:
        return f"unescaped echo: {attack.marker} comes back raw in a non-JSON answer ({ctype or 'no content type'})"
    if json_body and "text/html" in ctype and attack.marker in body_text:
        return f"unescaped echo: a JSON answer carrying {attack.marker} is served as text/html"
    if attack.kind == "template" and EVALUATED + attack.marker in body_text:
        return f"template evaluated: {attack.marker} came back as {EVALUATED}"
    if attack.kind == "traversal" and PASSWD in body_text:
        return f"file read: {attack.marker} brought back {PASSWD} (passwd)"
    if attack.kind == "sleep" and (getattr(response, "elapsed", 0) or 0) >= SLEEP_SECONDS:
        return f"slept: {attack.marker} answered after {response.elapsed:.1f} s"
    return None


def _log(lines: list) -> None:
    path = os.environ.get(ATTACKS_FILE_ENV) or "attacks-sent.ndjson"
    with _LOCK:
        with open(path, "a") as fh:
            for line in lines:
                fh.write(json.dumps(line) + "\n")


@_check
def no_unescaped_echo(ctx, response, case):
    """Fails when an answer to an attack string shows it back unsafely (see the module docstring)."""
    sent = _sent_payloads(case)
    if not sent:
        return
    route = getattr(getattr(case, "operation", None), "label", "?")
    try:
        body_text = response.text
    except Exception:  # an undecodable body: judge the bytes as latin-1 rather than skip the answer
        body_text = response.content.decode("latin-1")
    lines, problems = [], []
    for field, text, attack in sent:
        reason = _judge(text, attack, response, body_text)
        line = {"route": route, "field": field, "payload": attack.marker, "kind": attack.kind,
                "status": response.status_code}
        if reason:
            line["finding"] = reason
            problems.append(f"{route} {field}: {reason}")
        lines.append(line)
    _log(lines)
    if problems:
        raise AssertionError("; ".join(problems))
