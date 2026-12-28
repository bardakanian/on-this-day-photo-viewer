import os
import sqlite3
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Callable, Iterator

from .constants import BATCH_COMMIT_SIZE, SUPPORTED_EXTENSIONS, VIDEO_METADATA_VERSION
from .database import VISIBLE, open_database
from .live_photos import live_pair_links, repair_live_photos
from .media import HEIC_ENABLED, get_capture_date, media_type_for_path, prune_thumbnail_cache
from .preview_cache import rename_old_previews

METADATA_WORKERS = min(8, os.cpu_count() or 4)
# System folders that hold copies, caches, or deleted files rather than the user's own media.
# Names starting with "." (.Trashes, .Spotlight-V100, AppleDouble "._" files) are skipped too.
SKIPPED_FOLDERS = {"@eaDir", "#recycle", "#snapshot", "$RECYCLE.BIN", "System Volume Information"}


def media_candidates(folder: Path) -> Iterator[Path]:
    """Every file under `folder`, without descending into hidden or system folders."""
    for root, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if not name.startswith(".") and name not in SKIPPED_FOLDERS]
        for name in files:
            if not name.startswith("."):
                yield Path(root, name)


def write_batch(connection: sqlite3.Connection, batch: list[tuple]) -> None:
    """Write the rows read so far in one short transaction, then empty `batch`.

    The scan collects rows instead of inserting each as its date arrives: an open insert holds the
    index's write lock while the next dates are read (seconds per video), and anything else writing
    to the index meanwhile, such as Move to Trash, would wait five seconds and then fail.
    """
    if not batch:
        return
    connection.executemany("""
        INSERT INTO photos (
            folder_root, file_path, file_size, modified_ns, capture_ts,
            capture_year, capture_month, capture_day, media_type, video_metadata_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(folder_root, file_path) DO UPDATE SET
            file_size=excluded.file_size, modified_ns=excluded.modified_ns,
            capture_ts=excluded.capture_ts, capture_year=excluded.capture_year,
            capture_month=excluded.capture_month, capture_day=excluded.capture_day,
            media_type=excluded.media_type,
            video_metadata_version=excluded.video_metadata_version
    """, batch)
    connection.commit()
    batch.clear()


class MediaIndexer:
    """Framework-neutral scanner. Events are delivered through a callback."""

    def __init__(self, folder: Path, stop_event: threading.Event, scan_id: int, emit: Callable[[dict], None]):
        self.folder = Path(folder)
        self.folder_root = str(self.folder.resolve())
        self.stop_event = stop_event
        self.scan_id = scan_id
        self.emit = emit

    def send(self, event_type: str, **payload: object) -> None:
        self.emit({"type": event_type, "scan_id": self.scan_id, **payload})

    def run(self) -> None:
        connection: sqlite3.Connection | None = None
        batch: list[tuple] = []  # rows read but not yet written; see write_batch
        # Reading capture dates (EXIF, mdls, ffmpeg) is the slow part and mostly waits on
        # disk or subprocesses, so it runs on worker threads. SQLite writes stay on this thread.
        executor = ThreadPoolExecutor(max_workers=METADATA_WORKERS, thread_name_prefix="media-metadata")
        try:
            # An unplugged drive or unmounted share looks like an empty folder, and scanning it
            # would remove every record. Treat it as an error and leave the index alone.
            if not self.folder.is_dir():
                self.send("scan_error", message=f"Media folder is unavailable: {self.folder}")
                return
            try:
                # Before the gallery asks for previews of what this scan finds.
                rename_old_previews()
            except (OSError, sqlite3.Error):
                pass  # tried again next time
            connection = open_database()
            cached = {
                row[0]: (row[1], row[2], row[3], row[4])
                for row in connection.execute("""
                    SELECT file_path, file_size, modified_ns, media_type, video_metadata_version
                    FROM photos WHERE folder_root = ?
                """, (self.folder_root,))
            }
            seen: set[str] = set()
            scanned = updated = unchanged = errors = 0
            in_flight: dict[Future, tuple[str, int, int, str]] = {}

            def store(future: Future) -> None:
                nonlocal updated, errors
                resolved, file_size, modified_ns, media_type = in_flight.pop(future)
                try:
                    captured = future.result()
                except Exception:
                    errors += 1
                    return
                values = (None, None, None, None) if captured is None else (
                    captured.isoformat(timespec="seconds"), captured.year, captured.month, captured.day,
                )
                batch.append((self.folder_root, resolved, file_size, modified_ns, *values,
                              media_type, VIDEO_METADATA_VERSION))
                updated += 1
                if len(batch) >= BATCH_COMMIT_SIZE:
                    write_batch(connection, batch)

            def drain(return_when: str) -> None:
                done, _ = wait(list(in_flight), return_when=return_when)
                for future in done:
                    store(future)

            # The last scan's count stands in for the total, which is only known once the walk ends.
            self.send("scan_started", expected=len(cached))
            for path in media_candidates(self.folder):
                if self.stop_event.is_set():
                    self.send("scan_cancelled")
                    return
                try:
                    if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                        continue
                    if path.suffix.lower() in {".heic", ".heif"} and not HEIC_ENABLED:
                        continue
                    scanned += 1
                    resolved = str(path.resolve())
                    seen.add(resolved)
                    stat = path.stat()
                    media_type = media_type_for_path(path)
                    old = cached.get(resolved)
                    # Re-read unchanged files too when they were indexed by an older date-detection version.
                    stale = old is None or old[2] != media_type or (old[3] or 0) < VIDEO_METADATA_VERSION
                    if old and old[0] == stat.st_size and old[1] == stat.st_mtime_ns and not stale:
                        unchanged += 1
                    else:
                        future = executor.submit(get_capture_date, path, media_type)
                        in_flight[future] = (resolved, stat.st_size, stat.st_mtime_ns, media_type)
                        # Bound the backlog so memory stays flat on huge libraries.
                        if len(in_flight) >= METADATA_WORKERS * 4:
                            drain(FIRST_COMPLETED)
                    if scanned % 50 == 0:
                        self.send("scan_progress", scanned=scanned, updated=updated, unchanged=unchanged, errors=errors)
                except Exception:
                    errors += 1
            while in_flight:
                if self.stop_event.is_set():
                    self.send("scan_cancelled")
                    return
                drain(FIRST_COMPLETED)
            write_batch(connection, batch)
            if not self.folder.is_dir():
                # The folder went away mid-scan; what wasn't seen may still be there.
                self.send("scan_error", message=f"Media folder became unavailable: {self.folder}")
                return
            deleted = 0
            # Finding nothing at all where media used to be is far more likely an empty mount point
            # than a library deleted outside the app, so keep the old records.
            missing = set(cached) - seen if seen else set()
            for file_path in missing:
                if self.stop_event.is_set():
                    self.send("scan_cancelled")
                    return
                connection.execute("DELETE FROM photos WHERE folder_root=? AND file_path=?", (self.folder_root, file_path))
                deleted += 1
            # Pairing can change what the gallery shows (a clip joins or leaves its photo) even when no
            # file was added, changed or removed, so the scan reports whether it did.
            links_before = live_pair_links(connection, self.folder_root)
            live_photos = repair_live_photos(connection, self.folder_root)
            pairs_changed = live_pair_links(connection, self.folder_root) != links_before
            connection.commit()
            total = connection.execute(f"SELECT COUNT(*) FROM photos WHERE folder_root=? AND {VISIBLE}",
                                       (self.folder_root,)).fetchone()[0]
            videos = connection.execute(
                f"SELECT COUNT(*) FROM photos WHERE folder_root=? AND media_type='video' AND {VISIBLE}",
                (self.folder_root,),
            ).fetchone()[0]
            try:
                # Thumbnails of edited, moved, or removed files are never shown again, nor are those of
                # Live Photo clips. Rows of every folder are kept, so switching back to another library
                # doesn't regenerate its previews.
                prune_thumbnail_cache(connection.execute(
                    f"SELECT file_path, file_size, modified_ns FROM photos WHERE {VISIBLE}"))
            except (OSError, sqlite3.Error):
                pass
            self.send("scan_complete", scanned=scanned, updated=updated, unchanged=unchanged,
                      deleted=deleted, errors=errors, total_indexed=total, total_videos=videos,
                      live_photos=live_photos, pairs_changed=pairs_changed)
        except Exception as exc:
            self.send("scan_error", message=str(exc))
        finally:
            # Don't wait for in-progress lookups on cancel; they only read files and finish on their own.
            executor.shutdown(wait=False, cancel_futures=True)
            if connection is not None:
                # Keep rows already indexed before a cancel, so the next scan doesn't redo them.
                try:
                    write_batch(connection, batch)
                    if connection.in_transaction:
                        connection.commit()
                except sqlite3.Error:
                    pass
                connection.close()
