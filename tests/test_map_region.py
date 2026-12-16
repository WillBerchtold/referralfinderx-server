"""tools/map_region.py (cut, register, upload).

A fake `pmtiles` on PATH stands in for the real one (it records its arguments and writes a small file), and a fake
`wrangler` on PATH records any call, so a test can prove the upload is never run without --yes-upload. No network,
no real map data.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shlex
import stat
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent.parent / "tools"
BBOX = "-88.9,42.5,-87.8,43.6"


def _load():
    spec = importlib.util.spec_from_file_location("map_region_s0t", TOOLS / "map_region.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def mr():
    return _load()


def _script(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture()
def fakes(tmp_path, monkeypatch):
    """A bin directory first on PATH with a fake pmtiles and a fake wrangler, each logging its argv."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.jsonl"
    _script(bin_dir / "pmtiles", f"""import json, sys, time
from pathlib import Path
with open({str(log)!r}, "a") as fh:
    fh.write(json.dumps(["pmtiles", *sys.argv[1:]]) + "\\n")
time.sleep(0.05)
if sys.argv[1] == "extract":
    Path(sys.argv[3]).write_bytes(b"PMTiles fake extract " * 100)
""")
    _script(bin_dir / "wrangler", f"""import json, sys
with open({str(log)!r}, "a") as fh:
    fh.write(json.dumps(["wrangler", *sys.argv[1:]]) + "\\n")
""")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    source = tmp_path / "planet.pmtiles"
    source.write_bytes(b"fake planet")

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return {"dir": tmp_path, "source": source, "calls": calls}


# ─── cut ──────────────────────────────────────────────────────────────────────────────────────────────────────


def test_cut_runs_pmtiles_extract_with_the_box_and_times_it(mr, fakes, capsys):
    out = fakes["dir"] / "region.pmtiles"
    assert mr.main(["cut", "--source", str(fakes["source"]), "--out", str(out), "--bbox", BBOX]) == 0
    assert fakes["calls"]() == [["pmtiles", "extract", str(fakes["source"]), str(out), f"--bbox={BBOX}"]]
    printed = capsys.readouterr().out
    assert f"cut {out.name}: {out.stat().st_size} bytes in " in printed and " s (bbox " in printed
    result = mr.cut(fakes["source"], fakes["dir"] / "again.pmtiles", mr.parse_bbox(BBOX), out_print=lambda *_: None)
    assert result["seconds"] >= 0.05 and result["bytes"] == out.stat().st_size


def test_cut_refuses_to_write_over_a_file(mr, fakes):
    out = fakes["dir"] / "region.pmtiles"
    out.write_bytes(b"keep me")
    assert mr.main(["cut", "--source", str(fakes["source"]), "--out", str(out), "--bbox", BBOX]) == 1
    assert out.read_bytes() == b"keep me" and fakes["calls"]() == []


def test_cut_refuses_without_pmtiles(mr, fakes, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    assert mr.main(["cut", "--source", str(fakes["source"]), "--out", str(tmp_path / "x.pmtiles"),
                    "--bbox", BBOX]) == 1


@pytest.mark.parametrize("bbox", ["1,2,3", "a,b,c,d", "-70,41,-71,42", "-71,42,-70,41", "-181,41,-70,42",
                                  "nan,41,-70,42"])
def test_a_bad_box_is_refused_before_pmtiles_runs(mr, fakes, bbox):
    assert mr.main(["cut", "--source", str(fakes["source"]), "--out", str(fakes["dir"] / "r.pmtiles"),
                    "--bbox", bbox]) == 1
    assert fakes["calls"]() == []


# ─── register ─────────────────────────────────────────────────────────────────────────────────────────────────


def test_register_writes_the_record(mr, fakes):
    region = fakes["dir"] / "wi-test-20261211.pmtiles"
    region.write_bytes(b"a small fake region")
    regions = fakes["dir"] / "regions.json"
    assert mr.main(["register", "--id", "wi-test", "--name", "Wisconsin (test)", "--bbox", BBOX,
                    "--file", str(region), "--source-build", "https://build.example/20261211.pmtiles",
                    "--cut-at", "2025-01-15T08:00:00-05:00", "--regions", str(regions)]) == 0
    data = json.loads(regions.read_text())
    assert data["regions"] == [{
        "id": "wi-test", "name": "Wisconsin (test)", "bbox": [-88.9, 42.5, -87.8, 43.6],
        "file": "wi-test-20261211.pmtiles", "bytes": len(b"a small fake region"),
        "sha256": hashlib.sha256(b"a small fake region").hexdigest(),
        "source_build": "https://build.example/20261211.pmtiles", "cut_at": "2025-01-15T13:00:00+00:00",
    }]
    assert list(data["regions"][0]) == list(mr.FIELDS)
    # The same id twice is refused, and the list is unchanged.
    before = regions.read_text()
    assert mr.main(["register", "--id", "wi-test", "--name", "Again", "--bbox", BBOX, "--file", str(region),
                    "--source-build", "x", "--regions", str(regions)]) == 1
    assert regions.read_text() == before


def test_the_shipped_region_list_is_empty_and_documented(mr):
    """The repository ships no region: no extract file name, size or storage place."""
    data = json.loads((TOOLS / "map_regions.json").read_text())
    assert data == {"_note": mr.NOTE, "regions": []}
    assert mr.load_regions(TOOLS / "map_regions.json")["regions"] == []


def test_upload_has_no_default_bucket(mr):
    parser_help = (TOOLS / "map_region.py").read_text()
    assert 'u.add_argument("--bucket", required=True)' in parser_help


# ─── upload ───────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture()
def registered(mr, fakes):
    data_dir = fakes["dir"] / "data"
    data_dir.mkdir()
    region = data_dir / "wi-test-20261211.pmtiles"
    region.write_bytes(b"a small fake region")
    regions = fakes["dir"] / "regions.json"
    mr.register(regions, region_id="wi-test", name="Wisconsin (test)", box=mr.parse_bbox(BBOX), file=region,
                source_build="https://build.example/20261211.pmtiles", out_print=lambda *_: None)
    return {"regions": regions, "data_dir": data_dir, "file": region}


def test_upload_prints_the_exact_wrangler_command_and_runs_nothing(mr, fakes, registered, capsys):
    assert mr.main(["upload", "--id", "wi-test", "--bucket", "rfx-map-tiles", "--data-dir",
                    str(registered["data_dir"]), "--regions", str(registered["regions"])]) == 0
    lines = capsys.readouterr().out.splitlines()
    want = shlex.join(["wrangler", "r2", "object", "put", "rfx-map-tiles/wi-test-20261211.pmtiles",
                       f"--file={registered['data_dir'] / 'wi-test-20261211.pmtiles'}", "--remote"])
    assert lines[0] == want
    assert "--yes-upload" in lines[1]
    assert fakes["calls"]() == []  # wrangler was never run


def test_upload_runs_only_with_yes_upload(mr, fakes, registered):
    """The approved path, proven against the fake wrangler only: with --yes-upload the command runs."""
    assert mr.upload(registered["regions"], region_id="wi-test", bucket="rfx-map-tiles",
                     data_dir=registered["data_dir"], yes_upload=True, out_print=lambda *_: None) is True
    assert fakes["calls"]() == [["wrangler", "r2", "object", "put", "rfx-map-tiles/wi-test-20261211.pmtiles",
                                 f"--file={registered['file']}", "--remote"]]


def test_upload_with_yes_refuses_a_file_that_changed(mr, fakes, registered):
    registered["file"].write_bytes(b"something else")
    assert mr.main(["upload", "--id", "wi-test", "--bucket", "rfx-map-tiles", "--data-dir",
                    str(registered["data_dir"]), "--regions", str(registered["regions"]), "--yes-upload"]) == 1
    assert fakes["calls"]() == []


def test_upload_refuses_an_unknown_region_or_a_bucket_with_a_path(mr, fakes, registered):
    common = ["--data-dir", str(registered["data_dir"]), "--regions", str(registered["regions"])]
    assert mr.main(["upload", "--id", "nowhere", "--bucket", "rfx-map-tiles", *common]) == 1
    assert mr.main(["upload", "--id", "wi-test", "--bucket", "rfx-map-tiles/sub", *common]) == 1
    assert fakes["calls"]() == []
