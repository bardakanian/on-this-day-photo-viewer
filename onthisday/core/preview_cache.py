"""How much space the saved previews take, and deleting them.

The previews in the thumbnail folder are what the gallery shows while the library's drive is
disconnected, so deleting them is the user's call, made from Settings. These functions walk a
folder that can hold 100,000+ files, or the whole index: call them off the UI thread.
"""

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from . import media
from .constants import THUMBNAIL_EDGES
from .database import VISIBLE, open_database
from .metadata import format_file_size
from .models import PreviewItem

# Previews, markers for files that couldn't be read, and leftovers of interrupted writes.
CACHE_SUFFIXES = (".jpg", ".failed", ".part")


# Stored in the index (PRAGMA user_version) once the previews are named by file rather than by full path.
PREVIEW_NAMES_VERSION = 1

# Below this many previews the average size is too rough to say anything about the rest.
PROJECTION_SAMPLE = 50


@dataclass(frozen=True, slots=True)
class CacheUsage:
    size: int   # bytes
    files: int


def usage_summary(usage: CacheUsage) -> str:
    """What the saved previews take on disk."""
    if not usage.files:
        return "Saved previews: none yet"
    noun = "file" if usage.files == 1 else "files"
    return f"Saved previews: {format_file_size(usage.size)} in {usage.files:,} {noun}"


def usage_projection(usage: CacheUsage, indexed: int | None = None) -> str:
    """What the previews will take once every item has one, from the average size so far.

    `indexed` is how many previews the library needs (see `previews_needed`). Empty when there is
    nothing to project from: no count, too few previews to average, or every item already has one.
    """
    if not indexed or usage.files < PROJECTION_SAMPLE or usage.files >= indexed:
        return ""
    projected = round(usage.size / usage.files * indexed)
    return f"About {format_file_size(projected)} once all {indexed:,} items have one."


def previews_needed(items: Iterable[PreviewItem]) -> int:
    """How many previews these items take: copies of the same file share one."""
    return len({media.preview_identity(item.path, item.file_size, item.modified_ns) for item in items})


def rename_old_previews() -> int:
    """Give previews saved before 1.24.0 their new names, so they aren't made again. Runs once.

    Covers every indexed folder, since the drive now in use may be a copy of another one.
    Returns how many were renamed.
    """
    connection = open_database()
    try:
        if connection.execute("PRAGMA user_version").fetchone()[0] >= PREVIEW_NAMES_VERSION:
            return 0
        try:
            with os.scandir(media.THUMBNAIL_DIR) as entries:
                names = {entry.name for entry in entries}
        except FileNotFoundError:
            names = set()
        renamed = failed = 0
        rows = connection.execute(f"SELECT file_path, file_size, modified_ns FROM photos WHERE {VISIBLE}").fetchall()
        for file_path, file_size, modified_ns in rows:
            for edge in THUMBNAIL_EDGES:
                old = media.old_thumbnail_path(Path(file_path), file_size, modified_ns, edge)
                if old.name not in names:
                    continue
                try:
                    os.replace(old, media.thumbnail_cache_path(Path(file_path), file_size, modified_ns, edge))
                    renamed += 1
                except FileNotFoundError:
                    pass  # the gallery got to it first
                except OSError:
                    failed += 1  # in use on Windows: try again next time
        if not failed:
            connection.execute(f"PRAGMA user_version = {PREVIEW_NAMES_VERSION}")
            connection.commit()
        return renamed
    finally:
        connection.close()


def discard_previews(path: Path, file_size: int, modified_ns: int) -> None:
    """Delete the previews of a file that's gone from the index, unless a copy of it still uses them."""
    connection = open_database()
    try:
        rows = connection.execute(
            f"SELECT file_path, file_size, modified_ns FROM photos WHERE file_size = ? AND {VISIBLE}",
            (file_size,)).fetchall()
    finally:
        connection.close()
    in_use = {cached for row in rows for cached in media.thumbnail_cache_files(Path(row[0]), row[1], row[2])}
    for cached in media.thumbnail_cache_files(path, file_size, modified_ns):
        if cached not in in_use:
            cached.unlink(missing_ok=True)


def _cache_entries():
    try:
        with os.scandir(media.THUMBNAIL_DIR) as entries:
            for entry in entries:
                if entry.name.endswith(CACHE_SUFFIXES) and entry.is_file(follow_symlinks=False):
                    yield entry
    except FileNotFoundError:
        return


def cache_usage() -> CacheUsage:
    size = files = 0
    for entry in _cache_entries():
        try:
            size += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        files += 1
    return CacheUsage(size, files)


def delete_previews(stop_event: threading.Event | None = None) -> CacheUsage:
    """Delete every saved preview. Returns what was freed (less, if stopped part-way)."""
    size = files = 0
    for entry in list(_cache_entries()):
        if stop_event is not None and stop_event.is_set():
            break
        try:
            entry_size = entry.stat(follow_symlinks=False).st_size
            os.unlink(entry.path)
        except OSError:
            continue  # already gone, or in use on Windows
        size += entry_size
        files += 1
    return CacheUsage(size, files)
