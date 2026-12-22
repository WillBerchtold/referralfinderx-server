"""deploy/check_name.py: the names `./setup` accepts, and the plain letters it makes the short names from."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "check_name.py"


def check(name: str | bytes) -> tuple[int, list[str]]:
    typed = name if isinstance(name, bytes) else name.encode()
    done = subprocess.run([sys.executable, "-I", str(SCRIPT)], env={**os.environb, b"RFX_NAME": typed},
                          capture_output=True, check=False)
    return done.returncode, done.stdout.decode().splitlines()


@pytest.mark.parametrize("name, plain", [
    ("Pat Rivera", "pat rivera"),
    ("José Muñoz-Peña", "jose munoz-pena"),
    ("Jose\u0301 Pe\u0301rez", "jose perez"),  # an accent typed as a character of its own
    ("Siobhán O’Brien", "siobhan o'brien"),
    ("Łukasz Sørensen-Groß", "lukasz sorensen-gross"),
    ("Smith & Sons (East), 2nd floor", "smith & sons (east), 2nd floor"),
    ("山田 花子", " "),  # no plain letters: the short name then comes from elsewhere
    ("प्रिया", ""),
])
def test_a_name_is_kept_and_spelled_in_plain_letters(name, plain):
    code, lines = check(name)
    assert code == 0 and lines[1] == plain
    assert lines[0] == name.replace("e\u0301", "é")


@pytest.mark.parametrize("name", ["", "P", "x" * 81, "<b>Pat</b>", 'Pat "R"', "Pat; Rivera", "Pat\u202eRivera", "Pat\nRivera",
                                  "pat@example.org", "Pat 🙂", "José".encode()[:-1] + b" Rivera"])
def test_anything_else_is_refused(name):
    assert check(name) == (3, [])
