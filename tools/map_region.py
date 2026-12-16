#!/usr/bin/env python3
"""Stand up a map region in three measured steps -- cut, register, upload.

    tools/map_region.py cut --source PLANET.pmtiles --out REGION.pmtiles --bbox W,S,E,N
        Runs `pmtiles extract <source> <out> --bbox=W,S,E,N` (the pmtiles command on PATH, or --pmtiles) and prints
        how long it took and the size of the file it made. Refuses to write over an existing file.

    tools/map_region.py register --id ID --name NAME --bbox W,S,E,N --file REGION.pmtiles --source-build URL
        Adds {id, name, bbox, file, bytes, sha256, source_build, cut_at} to tools/map_regions.json (or --regions).
        `file` is the file's own name (the object key it is uploaded under), `bytes` and `sha256` are read from the
        file, `cut_at` is --cut-at or the file's modified time (UTC, with its offset). Refuses an id already there.

    tools/map_region.py upload --id ID --bucket BUCKET [--data-dir DIR] [--yes-upload]
        Prints the exact `wrangler r2 object put` command for the registered file and stops. Only with
        --yes-upload does it check the file against its registered size and sha256 and then run the command. The
        upload is a separate, approved step; this tool never runs it without --yes-upload.

Standard library only. Exit 0 done, 1 refused or failed, 2 bad arguments.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REGIONS = HERE / "map_regions.json"
DATA_DIR = Path("map-data")
FIELDS = ("id", "name", "bbox", "file", "bytes", "sha256", "source_build", "cut_at")
NOTE = ("Map regions: one entry per cut map extract, added by `tools/map_region.py register` with the fields "
        "id, name, bbox [west, south, east, north], file, bytes, sha256, source_build and cut_at. "
        "Empty in this repository; see docs/map.md.")


class Refused(Exception):
    """A plain sentence for the person running the tool. Nothing was changed."""


def parse_bbox(raw: str) -> list[float]:
    """[west, south, east, north] from `W,S,E,N`: four finite numbers on the globe, west below east, south below
    north."""
    parts = raw.split(",")
    if len(parts) != 4:
        raise Refused("the box must be four numbers: west,south,east,north")
    try:
        west, south, east, north = (float(p) for p in parts)
    except ValueError:
        raise Refused("the box must be four numbers: west,south,east,north") from None
    if not all(math.isfinite(v) for v in (west, south, east, north)):
        raise Refused("the box must be four finite numbers")
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise Refused("the box must lie on the globe with west below east and south below north")
    return [west, south, east, north]


def _bbox_arg(box: list[float]) -> str:
    return ",".join(f"{v:g}" for v in box)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_regions(path: Path) -> dict:
    if not path.is_file():
        return {"_note": NOTE, "regions": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("regions"), list):
        raise Refused(f"{path.name} is not a region list")
    return data


def save_regions(path: Path, data: dict) -> None:
    data["regions"] = sorted(data["regions"], key=lambda r: r["id"])
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _find_region(data: dict, region_id: str) -> dict:
    for region in data["regions"]:
        if region.get("id") == region_id:
            return region
    raise Refused(f"no region {region_id!r} in the list")


# ---------------------------------------------------------------------------
# The three steps.
# ---------------------------------------------------------------------------

def cut(source: Path, out: Path, box: list[float], *, pmtiles: str | None = None, out_print=print) -> dict:
    tool = pmtiles or shutil.which("pmtiles")
    if not tool:
        raise Refused("the pmtiles command is not on PATH (or name it with --pmtiles)")
    if not source.is_file():
        raise Refused(f"no source file at {source}")
    if out.exists():
        raise Refused(f"{out} already exists; name a new file")
    command = [tool, "extract", str(source), str(out), f"--bbox={_bbox_arg(box)}"]
    started = time.monotonic()
    done = subprocess.run(command, check=False)
    seconds = time.monotonic() - started
    if done.returncode != 0:
        raise Refused(f"pmtiles extract failed (exit {done.returncode}) after {seconds:.1f} s")
    if not out.is_file():
        raise Refused("pmtiles extract finished but made no file")
    size = out.stat().st_size
    out_print(f"cut {out.name}: {size} bytes in {seconds:.1f} s (bbox {_bbox_arg(box)})")
    return {"seconds": seconds, "bytes": size, "command": command}


def register(regions: Path, *, region_id: str, name: str, box: list[float], file: Path, source_build: str,
             cut_at: str | None = None, out_print=print) -> dict:
    if not region_id or not region_id.replace("-", "").isalnum() or region_id != region_id.lower():
        raise Refused("the id must be lower-case letters, digits and hyphens")
    if not name.strip():
        raise Refused("the region needs a name")
    if not source_build.strip():
        raise Refused("name the source build the extract was cut from")
    if not file.is_file():
        raise Refused(f"no file at {file}")
    data = load_regions(regions)
    if any(r.get("id") == region_id for r in data["regions"]):
        raise Refused(f"region {region_id!r} is already in the list")
    if cut_at is None:
        cut_at = datetime.fromtimestamp(file.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
    else:
        parsed = datetime.fromisoformat(cut_at)
        if parsed.tzinfo is None:
            raise Refused("--cut-at needs its offset (a time without one is ambiguous)")
        cut_at = parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    entry = {"id": region_id, "name": name.strip(), "bbox": box, "file": file.name, "bytes": file.stat().st_size,
             "sha256": sha256_of(file), "source_build": source_build.strip(), "cut_at": cut_at}
    data["regions"].append(entry)
    save_regions(regions, data)
    out_print(f"registered {region_id}: {entry['file']}, {entry['bytes']} bytes, sha256 {entry['sha256']}")
    return entry


def upload_command(region: dict, bucket: str, data_dir: Path) -> list[str]:
    if not bucket or "/" in bucket:
        raise Refused("name the bucket alone (no slash)")
    return ["wrangler", "r2", "object", "put", f"{bucket}/{region['file']}",
            f"--file={data_dir / region['file']}", "--remote"]


def upload(regions: Path, *, region_id: str, bucket: str, data_dir: Path, yes_upload: bool = False,
           out_print=print) -> bool:
    """Print the command; run it only with yes_upload, after checking the file. True when it ran."""
    region = _find_region(load_regions(regions), region_id)
    command = upload_command(region, bucket, data_dir)
    out_print(shlex.join(command))
    if not yes_upload:
        out_print("Not run. The upload is a separate, approved step: add --yes-upload to run it.")
        return False
    path = data_dir / region["file"]
    if not path.is_file():
        raise Refused(f"no file at {path}")
    if path.stat().st_size != region["bytes"] or sha256_of(path) != region["sha256"]:
        raise Refused(f"{path.name} does not match its registered size and sha256; nothing was uploaded")
    done = subprocess.run(command, check=False)
    if done.returncode != 0:
        raise Refused(f"the upload failed (exit {done.returncode})")
    out_print(f"uploaded {region['file']} to {bucket}")
    return True


# ---------------------------------------------------------------------------
# The CLI.
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="map_region.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="step", required=True)

    c = sub.add_parser("cut", help="cut a region out of a larger PMTiles file, timed")
    c.add_argument("--source", required=True, type=Path)
    c.add_argument("--out", required=True, type=Path)
    c.add_argument("--bbox", required=True)
    c.add_argument("--pmtiles", default=None, help="the pmtiles command (default: the one on PATH)")

    r = sub.add_parser("register", help="add a cut file to the region list")
    r.add_argument("--id", required=True, dest="region_id")
    r.add_argument("--name", required=True)
    r.add_argument("--bbox", required=True)
    r.add_argument("--file", required=True, type=Path)
    r.add_argument("--source-build", required=True)
    r.add_argument("--cut-at", default=None, help="ISO time with its offset (default: the file's modified time)")
    r.add_argument("--regions", default=REGIONS, type=Path)

    u = sub.add_parser("upload", help="print the upload command (run it only with --yes-upload)")
    u.add_argument("--id", required=True, dest="region_id")
    u.add_argument("--bucket", required=True)
    u.add_argument("--data-dir", default=DATA_DIR, type=Path)
    u.add_argument("--regions", default=REGIONS, type=Path)
    u.add_argument("--yes-upload", action="store_true")

    # A box west of Greenwich starts with a minus sign, which argparse reads as an option ("--bbox -71.9,41.3,..."
    # exits 2): the value after --bbox is joined to it, so the documented form works as well as --bbox=W,S,E,N.
    argv = list(sys.argv[1:] if argv is None else argv)
    for i, arg in enumerate(argv[:-1]):
        if arg == "--bbox":
            argv[i:i + 2] = [f"--bbox={argv[i + 1]}"]
            break
    args = ap.parse_args(argv)
    try:
        if args.step == "cut":
            cut(args.source, args.out, parse_bbox(args.bbox), pmtiles=args.pmtiles)
        elif args.step == "register":
            register(args.regions, region_id=args.region_id, name=args.name, box=parse_bbox(args.bbox),
                     file=args.file, source_build=args.source_build, cut_at=args.cut_at)
        else:
            upload(args.regions, region_id=args.region_id, bucket=args.bucket, data_dir=args.data_dir,
                   yes_upload=args.yes_upload)
        return 0
    except Refused as refusal:
        print(f"Refused: {refusal}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
