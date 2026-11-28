"""How much space the saved previews take, and deleting them.

The previews in the thumbnail folder are what the gallery shows while the library's drive is
disconnected, so deleting them is the user's call, made from Settings. Both functions walk a
folder that can hold 100,000+ files: call them off the UI thread.
"""

import os
import threading
from dataclasses import dataclass

from . import media
from .metadata import format_file_size

# Previews, markers for files that couldn't be read, and leftovers of interrupted writes.
CACHE_SUFFIXES = (".jpg", ".failed", ".part")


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

    `indexed` is how many items the library holds. Empty when there is nothing to project from:
    no count, too few previews to average, or every item already has one.
    """
    if not indexed or usage.files < PROJECTION_SAMPLE or usage.files >= indexed:
        return ""
    projected = round(usage.size / usage.files * indexed)
    return f"About {format_file_size(projected)} once all {indexed:,} items have one."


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
