"""Directory sources: where an organization's directory can be fed from (docs/directory-source.md).

    DIRECTORY_SOURCE=none            the default: no source (NullSource)
    DIRECTORY_SOURCE=file            a folder of JSON files (FileSource)
    DIRECTORY_SOURCE_PATH=/srv/rfx/directory-source

`configured_source()` reads those two settings and fails closed: an unknown value, or `file` without a folder
that holds `offices.json`, raises `SourceConfigError` rather than falling back to no source.
"""
from __future__ import annotations

import os
from pathlib import Path

from .base import (
    FINDING_FIELDS,
    STATUS_VALUES,
    Candidate,
    CheckRequest,
    ClosedState,
    Closure,
    DirectorySource,
    Finding,
    Match,
    NullSource,
    SourceOffice,
)
from .file_source import OFFICES_FILE, FileSource, FileSourceError

SETTING = "DIRECTORY_SOURCE"
PATH_SETTING = "DIRECTORY_SOURCE_PATH"
KINDS = ("none", "file")


class SourceConfigError(RuntimeError):
    """The settings name no source this server can use. One plain sentence; never a value from a file."""


def source_from_settings(kind: str | None, path: str | None = None) -> DirectorySource:
    """The source `kind` names ('none' when blank), with its folder for 'file'."""
    kind = (kind or "").strip().lower() or "none"
    if kind == "none":
        return NullSource()
    if kind == "file":
        folder = (path or "").strip()
        if not folder:
            raise SourceConfigError(f"{SETTING}=file needs {PATH_SETTING}, the folder that holds {OFFICES_FILE}.")
        if not (Path(folder) / OFFICES_FILE).is_file():
            raise SourceConfigError(f"{PATH_SETTING} must be a folder that holds {OFFICES_FILE}.")
        return FileSource(folder)
    raise SourceConfigError(f"{SETTING} must be one of: {', '.join(KINDS)}.")


def configured_source(environ=None) -> DirectorySource:
    """The source the server's settings name (`DIRECTORY_SOURCE`, `DIRECTORY_SOURCE_PATH`)."""
    environ = os.environ if environ is None else environ
    return source_from_settings(environ.get(SETTING), environ.get(PATH_SETTING))


__all__ = [
    "Candidate", "CheckRequest", "ClosedState", "Closure", "DirectorySource", "FINDING_FIELDS", "FileSource", "FileSourceError",
    "Finding", "KINDS", "Match", "NullSource", "PATH_SETTING", "SETTING", "STATUS_VALUES", "SourceConfigError",
    "SourceOffice", "configured_source", "source_from_settings",
]
