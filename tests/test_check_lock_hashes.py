"""tools/check_lock_hashes.py, the `pinned-hashes` CI job: every package line of
requirements.lock is an exact pin, hashes are all or nothing, and each hash is one PyPI publishes for that exact
version (a hash copied from another version fails, naming the package)."""
import importlib.util
import subprocess
import sys
from pathlib import Path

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
