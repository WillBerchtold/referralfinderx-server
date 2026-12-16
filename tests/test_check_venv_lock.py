"""tools/check_venv_lock.py: the python has exactly the versions requirements.lock pins,
or the check fails naming each package that is missing or at another version; a marker that does not hold here
skips its line, and extra packages are fine."""
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "check_venv_lock.py"


def _tool():
    spec = importlib.util.spec_from_file_location("check_venv_lock", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


H = "a" * 64
LOCK = f"""# header comment
fastapi==0.162.0 \\
    --hash=sha256:{H}
Typing_Extensions==4.15.0 \\
    --hash=sha256:{H}
colorama==0.4.6 ; sys_platform == 'never-this' \\
    --hash=sha256:{H}
"""


def test_matching_venv_passes_and_extras_are_fine():
    ok, lines = _tool().check(LOCK, {"fastapi": "0.162.0", "typing-extensions": "4.15.0", "pytest": "9.0.0"})
    assert ok and lines == []


def test_other_version_and_missing_package_are_named():
    ok, lines = _tool().check(LOCK, {"fastapi": "0.141.1"})
    assert not ok
    assert lines == ["fastapi: lock 0.162.0, installed 0.141.1", "Typing_Extensions: lock 4.15.0, not installed"]


def test_marker_that_does_not_hold_skips_the_line():
    assert [n for n, _ in _tool().pins(LOCK)] == ["fastapi", "Typing_Extensions"]


def test_cli_exit_codes(tmp_path):
    lock = tmp_path / "requirements.lock"
    lock.write_text("surely-not-installed-rfx==1.0 \\\n    --hash=sha256:" + H + "\n", encoding="utf-8")
    run = subprocess.run([sys.executable, str(TOOL), str(lock)], capture_output=True, text=True)
    assert run.returncode == 1
    assert "surely-not-installed-rfx: lock 1.0, not installed" in run.stderr
    missing = subprocess.run([sys.executable, str(TOOL), str(tmp_path / "nope.lock")], capture_output=True, text=True)
    assert missing.returncode == 2
