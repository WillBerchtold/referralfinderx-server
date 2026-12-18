"""`phi_sweep.py` (the command a scheduler runs) reads its settings the way the API does: from the environment only.

A `.env` file beside the script is never read, so a file planted in the checkout cannot choose the database the
sweep clears or set any other setting for that run.
"""
import ast
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_a_planted_env_file_beside_the_script_is_ignored(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    shutil.copy(ROOT / "phi_sweep.py", checkout / "phi_sweep.py")
    (checkout / ".env").write_text(
        f"DATABASE_URL=sqlite:///{tmp_path / 'planted.db'}\nPLANTED_SWEEP_SETTING=1\n", encoding="utf-8")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("PLANTED_SWEEP_SETTING", raising=False)
    path_before = list(sys.path)
    try:
        runpy.run_path(str(checkout / "phi_sweep.py"), run_name="phi_sweep_settings_test")
    finally:
        sys.path[:] = path_before
    assert "PLANTED_SWEEP_SETTING" not in os.environ
    assert "DATABASE_URL" not in os.environ


def test_the_script_reads_no_file_and_sets_no_setting():
    tree = ast.parse((ROOT / "phi_sweep.py").read_text(encoding="utf-8"))
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not names & {"environ", "read_text", "open", "setdefault", "load_dotenv"}


def test_command_uses_the_application_database_in_a_fresh_process(tmp_path):
    from sqlalchemy import create_engine

    from app import migrations

    target = tmp_path / "referralfinderx.db"
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    env.pop("DATABASE_URL", None)
    engine = create_engine(f"sqlite:///{target}")
    try:
        migrations.upgrade(engine)
    finally:
        engine.dispose()
    script = tmp_path / "phi_sweep.py"
    shutil.copy(ROOT / script.name, script)
    other = tmp_path / "other.db"
    (tmp_path / ".env").write_text(f"DATABASE_URL=sqlite:///{other}\n", encoding="utf-8")
    done = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=env, timeout=60,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "total cleared=0" in done.stdout
    assert not other.exists()
