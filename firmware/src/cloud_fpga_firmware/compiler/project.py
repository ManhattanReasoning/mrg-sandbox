"""Multi-file source bundles: validation (at submit) and unpacking (in the build).

A bundle is a zip with a ``manifest.json`` naming its entrypoint; the SDK
builds one for a multi-file design. ``read_project`` validates it without
extracting (the cloud service calls it when a design is submitted);
``unpack_project`` extracts it for the build. The limits below are the
contract.
"""

import io
import json
import re
import stat
import zipfile
import zlib
from pathlib import Path, PurePosixPath

MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_FILES = 128
MANIFEST = "mrg-project.json"
SUFFIXES = {".py", ".v", ".vh", ".sv", ".svh", ".mem", ".hex"}


def _valid_path(name: str) -> bool:
    """A safe relative path: allowed characters only, no empty/./.. parts."""
    return bool(re.fullmatch(r"[A-Za-z0-9_./-]+", name)) and all(
        part not in ("", ".", "..") for part in name.split("/")
    )


def _read_project(data: bytes) -> tuple[str, dict[str, bytes], list[str]]:
    """Validate a bundle and return (entrypoint, files, Verilog units).

    Reads everything into memory and executes nothing, so it's safe to run
    before reserving a build slot. Every failure is a ValueError with a
    user-facing message.
    """
    if len(data) > MAX_ARCHIVE_BYTES:
        raise ValueError("Source bundle exceeds the 8 MiB upload limit")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if not 2 <= len(entries) <= MAX_FILES + 1:
                raise ValueError("Bundle must contain a manifest and 1–128 files")
            total = 0
            files = {}
            for entry in entries:
                name = entry.filename
                mode = entry.external_attr >> 16
                if (
                    not _valid_path(name)
                    or entry.orig_filename != name
                    or entry.is_dir()
                    or (stat.S_IFMT(mode) not in (0, stat.S_IFREG))
                    or entry.flag_bits & 1
                    or entry.compress_type
                    not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or name.casefold() in {key.casefold() for key in files}
                ):
                    raise ValueError("Bundle contains an unsafe or duplicate file path")
                if name != MANIFEST and PurePosixPath(name).suffix not in SUFFIXES:
                    raise ValueError(f"Unsupported source file: {name}")
                if name == MANIFEST and entry.file_size > 4096:
                    raise ValueError("Source manifest exceeds 4 KiB")
                total += entry.file_size
                if total > MAX_SOURCE_BYTES:
                    raise ValueError("Bundle exceeds the 16 MiB expanded limit")
                with archive.open(entry) as source:
                    content = source.read(entry.file_size + 1)
                if len(content) != entry.file_size:
                    raise ValueError("Invalid source file size")
                files[name] = content
            names = {name.casefold() for name in files}
            if any(
                str(parent).casefold() in names
                for name in files
                for parent in PurePosixPath(name).parents
                if str(parent) != "."
            ):
                raise ValueError("Bundle contains conflicting file/directory paths")
            manifest = json.loads(files.pop(MANIFEST))
            if not isinstance(manifest, dict) or manifest.get("version") != 1:
                raise ValueError("Unsupported source manifest version")
            main = manifest.get("entrypoint")
            if (
                not isinstance(main, str)
                or main not in files
                or PurePosixPath(main).suffix not in {".py", ".v", ".sv"}
            ):
                raise ValueError("Entrypoint must name a bundled .py, .v or .sv file")
            units = manifest.get(
                "verilog_sources",
                sorted(
                    name
                    for name in files
                    if name != main and name.endswith((".v", ".sv"))
                ),
            )
            if (
                not isinstance(units, list)
                or any(
                    not isinstance(name, str)
                    or name not in files
                    or name == main
                    or not name.endswith((".v", ".sv"))
                    for name in units
                )
                or len(set(units)) != len(units)
            ):
                raise ValueError("Invalid Verilog compilation unit list")
            return main, files, units
    except (
        zipfile.BadZipFile,
        zlib.error,
        RecursionError,
        KeyError,
        UnicodeError,
        json.JSONDecodeError,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        raise ValueError("Invalid source bundle or missing mrg-project.json") from exc


def read_project(data: bytes) -> tuple[str, dict[str, bytes]]:
    """Validate an uploaded bundle; return its entrypoint and files.

    Raises:
        ValueError: If the bundle breaks any rule of the contract.
    """
    main, files, _ = _read_project(data)
    return main, files


def unpack_project(
    path: Path, destination: Path
) -> tuple[Path, list[Path], list[Path]]:
    """Validate the bundle at ``path`` again and write it into ``destination``.

    ``destination`` must not exist yet. Returns the entrypoint path, the
    Verilog compilation units, and the include directories (every directory
    holding a bundled file).

    Raises:
        ValueError: If the bundle is invalid.
        FileExistsError: If ``destination`` already exists.
    """
    with path.open("rb") as source:
        main, files, units = _read_project(source.read(MAX_ARCHIVE_BYTES + 1))
    # A fresh directory prevents a previous build's files/symlinks from participating.
    destination.mkdir(parents=True, exist_ok=False)
    for name, content in files.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    sources = [destination / name for name in units]
    includes = sorted({destination} | {(destination / name).parent for name in files})
    return destination / main, sources, includes
