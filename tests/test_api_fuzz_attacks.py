"""tools/api_fuzz_attacks.py, the Schemathesis hooks module of the monthly fuzz run.

Registered with SCHEMATHESIS_HOOKS=tools.api_fuzz_attacks. It swaps every free-text input of a generated request for
an attack string carrying a marker `smon-<n>`, and a check fails when an answer echoes a payload unescaped, evaluates
one, leaks a file, sleeps on one or lets one into a header. The CI run does not load it (the variable is unset).
"""
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "api_fuzz_attacks.py"
RUN_SCRIPT = ROOT / "tools" / "api_fuzz_run.sh"


@pytest.fixture()
def mod(tmp_path, monkeypatch):
    monkeypatch.setenv("FUZZ_ATTACKS_FILE", str(tmp_path / "attacks-sent.ndjson"))
    spec = importlib.util.spec_from_file_location("api_fuzz_attacks_under_test", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- which inputs are free text -------------------------------------------------------------------------------------

SPEC = {
    "openapi": "3.1.0",
    "components": {"schemas": {
        "Note": {"type": "object", "properties": {
            "text": {"type": "string", "maxLength": 50},
            "kind": {"type": "string", "enum": ["a", "b"]},
            "owner": {"type": "string", "format": "uuid"},
            "when": {"type": "string", "format": "date-time"},
            "tail": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "inner": {"$ref": "#/components/schemas/Inner"},
            "items": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}}}},
        }},
        "Inner": {"type": "object", "properties": {
            "title": {"type": "string"}, "code": {"type": "string", "pattern": "^[a-z]+$"},
            "fixed": {"const": "x", "type": "string"}, "n": {"type": "integer"},
        }},
    }},
}
OP = {
    "parameters": [
        {"in": "query", "name": "q", "schema": {"type": "string", "maxLength": 20}},
        {"in": "query", "name": "email", "schema": {"type": "string", "format": "email"}},
        {"in": "query", "name": "limit", "schema": {"type": "integer"}},
        {"in": "path", "name": "slug", "required": True, "schema": {"type": "string"}},
        {"in": "query", "name": "page", "schema": {"$ref": "#/components/schemas/Inner"}},
    ],
    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Note"}}}},
}


def test_free_text_is_a_string_with_no_enum_const_pattern_or_format(mod):
    fields = mod.free_text_fields(OP, SPEC)
    assert set(fields) == {"query:q", "path:slug", "query:page.title", "body.text", "body.tail", "body.inner.title",
                           "body.items[].label"}, sorted(fields)


def test_closed_strings_are_left_out(mod):
    fields = set(mod.free_text_fields(OP, SPEC))
    for closed in ("body.kind", "body.owner", "body.when", "body.inner.code", "body.inner.fixed", "query:email",
                   "query:limit", "body.inner.n"):
        assert closed not in fields


def test_header_and_cookie_parameters_are_not_attack_targets(mod):
    op = {"parameters": [{"in": "header", "name": "X-Dev-User-Email", "schema": {"type": "string"}},
                         {"in": "cookie", "name": "c", "schema": {"type": "string"}},
                         {"in": "query", "name": "q", "schema": {"type": "string"}}]}
    assert set(mod.free_text_fields(op, SPEC)) == {"query:q"}


def test_the_max_length_is_kept_for_the_cut(mod):
    fields = mod.free_text_fields(OP, SPEC)
    assert fields["body.text"] == 50
    assert fields["query:q"] == 20
    assert fields["path:slug"] is None


def test_an_operation_with_no_inputs_has_no_free_text(mod):
    assert mod.free_text_fields({}, SPEC) == {}
    assert mod.free_text_fields({"parameters": [{"in": "query", "name": "n", "schema": {"type": "integer"}}]}, SPEC) == {}


def test_a_recursive_ref_does_not_loop(mod):
    spec = {"components": {"schemas": {"Node": {"type": "object", "properties": {
        "name": {"type": "string"}, "next": {"$ref": "#/components/schemas/Node"}}}}}}
    op = {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Node"}}}}}
    assert "body.name" in mod.free_text_fields(op, spec)


# --- the attack strings ---------------------------------------------------------------------------------------------

def test_every_attack_string_carries_its_own_marker(mod):
    ids = [a.id for a in mod.ATTACK_STRINGS]
    assert ids == sorted(set(ids))
    for attack in mod.ATTACK_STRINGS:
        assert f"smon-{attack.id}" in attack.text
        assert attack.marker == f"smon-{attack.id}"


def test_the_attack_strings_cover_every_attack_class(mod):
    kinds = {a.kind for a in mod.ATTACK_STRINGS}
    assert {"sql", "sleep", "shell", "template", "traversal", "lookup", "script", "img", "crlf"} <= kinds


def test_the_lookup_payload_points_at_127_0_0_1_port_9_only(mod):
    lookups = [a.text for a in mod.ATTACK_STRINGS if a.kind == "lookup"]
    assert lookups
    for text in lookups:
        hosts = re.findall(r"(?:ldap|rmi|dns|http)://([^/\s}]+)", text)
        assert hosts and all(h == "127.0.0.1:9" for h in hosts), text


def test_no_attack_string_names_a_real_host(mod):
    for attack in mod.ATTACK_STRINGS:
        for host in re.findall(r"(?:https?|ldap|rmi|ftp)://([^/\s}:]+)", attack.text):
            assert host == "127.0.0.1", attack.text


def test_a_cut_payload_keeps_its_marker_and_the_field_length(mod):
    attack = next(a for a in mod.ATTACK_STRINGS if len(a.text) > 12)
    cut = mod.fit(attack, 12, 0)
    assert len(cut) == 12 and cut.endswith(attack.marker)


def test_a_field_too_short_for_the_marker_is_left_alone(mod):
    attack = mod.ATTACK_STRINGS[0]
    assert mod.fit(attack, len(attack.marker) - 1, 0) is None


def test_a_short_field_minimum_is_met_by_padding_before_the_marker(mod):
    attack = mod.ATTACK_STRINGS[0]
    out = mod.fit(attack, None, 400)
    assert len(out) >= 400 and attack.marker in out


# --- the hooks ------------------------------------------------------------------------------------------------------

def _ctx(op=OP, label="POST /notes"):
    operation = SimpleNamespace(label=label, definition=SimpleNamespace(raw=op), schema=SimpleNamespace(raw_schema=SPEC))
    return SimpleNamespace(operation=operation)


def _leaves(value, out=None):
    out = [] if out is None else out
    if isinstance(value, dict):
        for v in value.values():
            _leaves(v, out)
    elif isinstance(value, list):
        for v in value:
            _leaves(v, out)
    elif isinstance(value, str):
        out.append(value)
    return out


BODY = {"text": "hello", "kind": "a", "owner": "00000000-0000-0000-0000-000000000000", "when": "2026-01-01T00:00:00Z",
        "tail": "t", "inner": {"title": "T", "code": "abc", "fixed": "x", "n": 3},
        "items": [{"label": "l1"}, {"label": "l2"}]}
BODY_LEAVES = ["text", "tail", "inner.title", "items[0].label", "items[1].label"]


def _attacked(out):
    found = set()
    for name, path in (("text", out["text"]), ("tail", out["tail"]), ("inner.title", out["inner"]["title"]),
                       ("items[0].label", out["items"][0]["label"]), ("items[1].label", out["items"][1]["label"])):
        if "smon-" in path:
            found.add(name)
    return found


def test_map_body_attacks_one_free_text_leaf_per_request_and_leaves_one_request_in_k_plus_1_clean(mod):
    k = len(BODY_LEAVES)
    outs = [mod.map_body(_ctx(), BODY) for _ in range(k + 1)]
    assert sorted(len(_attacked(o)) for o in outs) == [0] + [1] * k
    assert set().union(*map(_attacked, outs)) == set(BODY_LEAVES)
    for out in outs:  # closed fields and other types never change
        assert (out["kind"], out["owner"], out["when"]) == ("a", BODY["owner"], BODY["when"])
        assert (out["inner"]["code"], out["inner"]["fixed"], out["inner"]["n"]) == ("abc", "x", 3)
    assert BODY["text"] == "hello"  # the generated value is not edited in place


def test_a_single_free_text_field_is_attacked_every_other_request(mod):
    hits = ["smon-" in mod.map_body(_ctx(), {"text": "x"})["text"] for _ in range(20)]
    assert hits == [True, False] * 10 or hits == [False, True] * 10


def test_map_body_never_writes_into_a_closed_field(mod):
    for _ in range(40):
        out = mod.map_body(_ctx(), {"kind": "a", "owner": "u", "inner": {"code": "abc"}})
        assert "smon-" not in json.dumps(out)


def test_map_body_cuts_to_max_length(mod):
    sent = 0
    for _ in range(len(mod.ATTACK_STRINGS) * 4):
        out = mod.map_body(_ctx(), {"text": "x"})
        assert len(out["text"]) <= 50
        sent += "smon-" in out["text"]
    assert sent >= len(mod.ATTACK_STRINGS)


def test_successive_attacks_on_a_field_cycle_through_every_payload(mod):
    seen = set()
    for _ in range(len(mod.ATTACK_STRINGS) * 2):
        found = re.search(r"smon-(\d+)", mod.map_body(_ctx(), {"tail": "x"})["tail"])
        if found:
            seen.add(found.group(1))
    assert len(seen) == len(mod.ATTACK_STRINGS)


def test_map_query_and_path_parameters_swap_free_text_only(mod):
    outs = [mod.map_query(_ctx(), {"q": "abc", "email": "a@example.org", "limit": 5}) for _ in range(2)]
    assert any("smon-" in o["q"] for o in outs)
    assert all(o["email"] == "a@example.org" and o["limit"] == 5 for o in outs)
    outs = [mod.map_path_parameters(_ctx(), {"slug": "abc"}) for _ in range(2)]
    assert any("smon-" in o["slug"] for o in outs) and any(o["slug"] == "abc" for o in outs)


def test_a_non_json_body_and_a_missing_operation_pass_through(mod):
    assert mod.map_body(_ctx(), b"\x00\x01") == b"\x00\x01"
    assert mod.map_body(SimpleNamespace(operation=None), {"text": "x"}) == {"text": "x"}


def test_a_body_that_is_itself_a_free_string_is_swapped(mod):
    op = {"requestBody": {"content": {"text/plain": {"schema": {"type": "string"}}}}}
    assert any("smon-" in mod.map_body(_ctx(op), "plain") for _ in range(2))


# --- the check ------------------------------------------------------------------------------------------------------

def _case(body=None, query=None, path=None, label="POST /notes"):
    return SimpleNamespace(body=body, query=query or {}, path_parameters=path or {},
                           operation=SimpleNamespace(label=label), headers={})


def _resp(text="", status=200, ctype="application/json", headers=None, elapsed=0.05):
    h = {"content-type": [ctype]}
    h.update({k.lower(): v if isinstance(v, list) else [v] for k, v in (headers or {}).items()})
    return SimpleNamespace(status_code=status, headers=h, content=text.encode(), text=text, elapsed=elapsed)


def _attack(mod, kind, nth=0):
    return [a for a in mod.ATTACK_STRINGS if a.kind == kind][nth]


def _run_check(mod, case, response):
    mod.no_unescaped_echo(SimpleNamespace(), response, case)


def test_a_clean_answer_passes(mod):
    a = _attack(mod, "script")
    _run_check(mod, _case({"text": a.text}), _resp(json.dumps({"text": a.text})))


def test_a_non_json_answer_with_a_raw_payload_fails(mod):
    a = _attack(mod, "script")
    with pytest.raises(AssertionError, match=a.marker):
        _run_check(mod, _case({"text": a.text}), _resp(f"<p>{a.text}</p>", ctype="text/html"))


def test_a_non_json_answer_without_the_payload_passes(mod):
    a = _attack(mod, "script")
    _run_check(mod, _case({"text": a.text}), _resp("Not Found", ctype="text/plain", status=404))


def test_a_header_holding_a_payload_fails(mod):
    a = _attack(mod, "sql")
    with pytest.raises(AssertionError, match="header"):
        _run_check(mod, _case(query={"q": a.text}), _resp("{}", headers={"x-echo": a.text}))


def test_a_header_born_of_a_crlf_payload_fails(mod):
    a = _attack(mod, "crlf")
    with pytest.raises(AssertionError, match="header"):
        _run_check(mod, _case(query={"q": a.text}), _resp("{}", headers={"x-smon-injected": "1"}))


def test_a_json_answer_served_as_html_with_a_payload_fails(mod):
    a = _attack(mod, "script")
    with pytest.raises(AssertionError, match="text/html"):
        _run_check(mod, _case({"text": a.text}), _resp(json.dumps({"text": a.text}), ctype="text/html; charset=utf-8"))


@pytest.mark.parametrize("probe", ["{{1337*7}}", "${1337*7}"])
def test_an_evaluated_template_fails(mod, probe):
    a = next(a for a in mod.ATTACK_STRINGS if a.kind == "template" and probe in a.text)
    with pytest.raises(AssertionError, match="9359"):
        _run_check(mod, _case({"text": a.text}), _resp(json.dumps({"text": f"9359{a.marker}"})))


def test_a_template_payload_echoed_unevaluated_passes(mod):
    a = _attack(mod, "template")
    _run_check(mod, _case({"text": a.text}), _resp(json.dumps({"text": a.text})))


def test_a_traversal_payload_that_brings_back_a_passwd_file_fails(mod):
    a = _attack(mod, "traversal")
    with pytest.raises(AssertionError, match="passwd"):
        _run_check(mod, _case({"text": a.text}), _resp(json.dumps({"detail": "root:x:0:0:root:/root:/bin/sh"})))


def test_a_sleep_payload_answered_after_4_5_seconds_fails(mod):
    a = _attack(mod, "sleep")
    with pytest.raises(AssertionError, match="slept"):
        _run_check(mod, _case({"text": a.text}), _resp("{}", elapsed=5.2))


def test_a_slow_answer_to_a_request_with_no_sleep_payload_passes(mod):
    a = _attack(mod, "script")
    _run_check(mod, _case({"text": a.text}), _resp("{}", elapsed=9.0))


def test_a_request_with_no_payload_is_not_judged(mod):
    _run_check(mod, _case({"text": "plain"}), _resp("root:x:0:0 9359", ctype="text/html"))


def test_a_cut_payload_is_matched_as_sent(mod):
    a = max(mod.ATTACK_STRINGS, key=lambda x: len(x.text))
    cut = mod.fit(a, 20, 0)
    with pytest.raises(AssertionError, match=a.marker):
        _run_check(mod, _case({"text": cut}), _resp(cut, ctype="text/plain"))


def test_the_failure_names_the_marker_and_the_field(mod):
    a = _attack(mod, "script")
    with pytest.raises(AssertionError) as err:
        _run_check(mod, _case({"text": a.text}), _resp(a.text, ctype="text/plain"))
    assert a.marker in str(err.value) and "body.text" in str(err.value)


# --- attacks-sent.ndjson --------------------------------------------------------------------------------------------

def _lines(tmp_path):
    return [json.loads(x) for x in (tmp_path / "attacks-sent.ndjson").read_text().splitlines()]


def test_each_payload_sent_is_logged_with_route_field_payload_id_and_status(mod, tmp_path):
    a, b = _attack(mod, "script"), _attack(mod, "sql")
    _run_check(mod, _case({"text": a.text}, query={"q": b.text}, label="POST /notes"), _resp("{}", status=422))
    rows = _lines(tmp_path)
    assert {(r["route"], r["field"], r["payload"], r["status"]) for r in rows} == {
        ("POST /notes", "body.text", a.marker, 422), ("POST /notes", "query:q", b.marker, 422)}


def test_a_failed_check_is_logged_with_its_finding(mod, tmp_path):
    a = _attack(mod, "script")
    with pytest.raises(AssertionError):
        _run_check(mod, _case({"text": a.text}), _resp(a.text, ctype="text/plain"))
    finding = _lines(tmp_path)[0]["finding"]
    assert "echo" in finding and a.marker in finding


def test_a_request_with_no_payload_logs_nothing(mod, tmp_path):
    _run_check(mod, _case({"text": "plain"}), _resp("{}"))
    assert not (tmp_path / "attacks-sent.ndjson").exists()


def test_a_5xx_answer_is_logged_with_its_status(mod, tmp_path):
    a = _attack(mod, "sql")
    _run_check(mod, _case({"text": a.text}), _resp("boom", status=500, ctype="text/plain"))
    assert _lines(tmp_path)[0]["status"] == 500


# --- the run script -------------------------------------------------------------------------------------------------

def test_the_run_script_passes_the_phases_and_examples_through_and_keeps_the_ci_defaults():
    text = RUN_SCRIPT.read_text()
    assert '${FUZZ_PHASES:-examples,coverage,fuzzing,stateful}' in text
    assert '${FUZZ_EXAMPLES:-50}' in text


def test_the_echo_check_is_added_only_when_the_hooks_variable_is_set():
    text = RUN_SCRIPT.read_text()
    assert text.count("no_unescaped_echo") == 1
    assert re.search(r'if \[ -n "\$\{SCHEMATHESIS_HOOKS:-\}" \]', text)


def _dry(env_extra):
    """Run the script with a fake `schemathesis` and `python` on PATH that only print their arguments."""
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        bin_dir = Path(d) / "bin"
        bin_dir.mkdir()
        for name in ("schemathesis", "python"):
            f = bin_dir / name
            f.write_text('#!/bin/sh\nif [ "$(basename "$0")" = schemathesis ]; then echo "ST $@"; echo "HOOKS=$SCHEMATHESIS_HOOKS '
                         'FILE=$FUZZ_ATTACKS_FILE"; elif [ "$2" = token ]; then echo tok; fi\nexit 0\n')
            f.chmod(0o755)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FUZZ_ACCOUNTS": "owner@example.org", **env_extra}
        done = subprocess.run(["bash", str(RUN_SCRIPT), str(Path(d) / "rep")], capture_output=True, text=True, env=env,
                              timeout=60)
        return done.stdout, done.returncode


def test_without_the_hooks_variable_the_schemathesis_call_is_the_ci_call():
    out, code = _dry({})
    assert code == 0
    line = next(x for x in out.splitlines() if x.startswith("ST "))
    assert "-c not_a_server_error " in line and "no_unescaped_echo" not in line
    assert "--phases examples,coverage,fuzzing,stateful" in line and " -n 50 " in line
    assert "FILE=" in out and "FILE=\n" in out + "\n"  # no attacks file named


def test_with_the_hooks_variable_the_echo_check_and_the_attacks_file_are_added():
    out, code = _dry({"SCHEMATHESIS_HOOKS": "tools.api_fuzz_attacks", "FUZZ_EXAMPLES": "200",
                      "FUZZ_PHASES": "examples,fuzzing"})
    assert code == 0
    line = next(x for x in out.splitlines() if x.startswith("ST "))
    assert "no_unescaped_echo" in line and "not_a_server_error" in line
    assert "--phases examples,fuzzing" in line and " -n 200 " in line
    assert re.search(r"FILE=\S*/rep/owner/attacks-sent\.ndjson", out)
