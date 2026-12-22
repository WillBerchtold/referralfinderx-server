"""tools/check_lock_hashes.py, the `pinned-hashes` CI job: every package line of
requirements.lock is an exact pin, hashes are all or nothing, and each hash is one PyPI publishes for that exact
version (a hash copied from another version fails, naming the package)."""
import importlib.util
import io
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "check_lock_hashes.py"


def _tool():
    spec = importlib.util.spec_from_file_location("check_lock_hashes", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


H1, H2, H_OTHER = "a" * 64, "b" * 64, "c" * 64
PUBLISHED = {("fastapi", "0.141.1"): {H1, H2}, ("h11", "0.16.0"): {H2}, ("fastapi", "0.140.0"): {H_OTHER}}


def _fetch(name, version):
    return PUBLISHED.get((name, version), set())


def _check(text, **kw):
    return _tool().check(text, fetch=_fetch, **kw)


def test_exact_pins_without_hashes_pass_and_say_the_lock_has_none():
    ok, lines = _check("# header\nfastapi==0.141.1\ncolorama==0.4.6 ; platform_system == \"Windows\"\n")
    assert ok, lines
    assert any("0 of 2" in line for line in lines)


def test_a_loose_or_unpinned_line_fails_and_is_named():
    for bad in ("fastapi>=0.141.1", "fastapi", "fastapi~=0.141", "fastapi==0.141.*"):
        ok, lines = _check(f"h11==0.16.0\n{bad}\n")
        assert not ok, bad
        assert any("fastapi" in line for line in lines), lines


def test_direct_references_editables_and_extra_indexes_fail():
    for bad in ("-e .", "fastapi @ https://example.com/fastapi.whl", "git+https://example.com/x.git",
                "--extra-index-url https://example.com/simple", "--index-url https://example.com/simple"):
        ok, _ = _check(f"h11==0.16.0\n{bad}\n")
        assert not ok, bad


def test_hashes_are_all_or_nothing():
    text = f"fastapi==0.141.1 --hash=sha256:{H1}\nh11==0.16.0\n"
    ok, lines = _check(text)
    assert not ok
    assert any("h11" in line and "hash" in line for line in lines)


def test_matching_hashes_pass_across_continuation_lines():
    text = f"fastapi==0.141.1 \\\n    --hash=sha256:{H1} \\\n    --hash=sha256:{H2}\nh11==0.16.0 --hash=sha256:{H2}\n"
    ok, lines = _check(text)
    assert ok, lines


def test_hashes_after_a_marker_count_for_that_line():
    text = (f"fastapi==0.141.1 ; sys_platform == 'win32' \\\n    --hash=sha256:{H1}\n"
            f"h11==0.16.0 --hash=sha256:{H2}\n")
    ok, lines = _check(text, require_hashes=True)
    assert ok, lines


def test_a_hash_from_another_version_fails_and_names_the_package():
    text = f"fastapi==0.141.1 --hash=sha256:{H_OTHER}\nh11==0.16.0 --hash=sha256:{H2}\n"
    ok, lines = _check(text)
    assert not ok
    assert any("fastapi==0.141.1" in line for line in lines), lines


def test_require_hashes_fails_a_lock_without_them():
    ok, lines = _check("fastapi==0.141.1\n", require_hashes=True)
    assert not ok
    assert any("fastapi" in line for line in lines)


def _answers(monkeypatch, tool, *answers):
    """PyPI answers with each of these in turn: an exception is raised, anything else is the file list. Returns the
    list of addresses asked."""
    asked, queue = [], list(answers)

    def urlopen(url, timeout):
        asked.append(url)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps({"urls": [{"digests": {"sha256": h}} for h in answer]}).encode())

    monkeypatch.setattr(tool.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tool.time, "sleep", lambda seconds: None)
    return asked


def _http(code):
    return urllib.error.HTTPError("https://pypi.org/", code, "no", None, None)


def test_a_timeout_or_a_server_fault_is_asked_again(monkeypatch):
    tool = _tool()
    asked = _answers(monkeypatch, tool, urllib.error.URLError("timed out"), _http(503), [H1])
    assert tool.pypi_digests("h11", "0.16.0") == {H1} and len(asked) == 3


@pytest.mark.parametrize("answers, times", [([_http(404)], 1), ([TimeoutError("timed out")] * 3, 3)])
def test_a_missing_version_is_final_and_a_lasting_fault_fails_the_check(monkeypatch, answers, times):
    tool = _tool()
    asked = _answers(monkeypatch, tool, *answers)
    ok, lines = tool.check(f"h11==0.16.0 --hash=sha256:{H1}\n")
    assert not ok and len(asked) == times and "could not read PyPI's file list" in lines[0]


def test_the_real_lock_passes_the_pin_check():
    done = subprocess.run([sys.executable, str(TOOL), str(ROOT / "requirements.lock"), "--offline"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_real_lock_carries_a_hash_on_every_line():
    """CI and deployments install in pip's hash-checking mode; a regenerated lock that drops its hashes must fail here
    (and in the pinned-hashes job, which runs the tool with --require-hashes) rather than install unchecked."""
    done = subprocess.run([sys.executable, str(TOOL), str(ROOT / "requirements.lock"), "--require-hashes", "--offline"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
