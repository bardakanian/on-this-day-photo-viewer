import calendar
import os
import sqlite3
from datetime import date, datetime
from pathlib import Path

from .constants import APP_DIR, DB_FILE, THUMBNAIL_DIR
from .live_photos import repair_live_photos
from .models import AnalyticsResult, MediaRecord, PreviewItem, VideoRecord, YearMediaCount


def ensure_app_dirs() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    THUMBNAIL_DIR.mkdir(parents=True, exist_ok=True)


def open_database() -> sqlite3.Connection:
    """Open the existing database and apply only its established additive upgrades."""
    ensure_app_dirs()
    connection = sqlite3.connect(DB_FILE)
    try:
        _upgrade(connection)
    except BaseException:
        connection.close()  # Windows can't move a damaged index aside while it's open
        raise
    return connection


# SQLite's messages for a file whose contents are malformed, or that isn't a database at all.
# (Its error codes only reach Python from 3.11 on.)
_DAMAGED_MESSAGES = ("malformed", "not a database")


def is_damaged_index(error: BaseException) -> bool:
    """Whether an error means the index file itself is broken, rather than busy or unreadable just now."""
    return isinstance(error, sqlite3.DatabaseError) and any(text in str(error) for text in _DAMAGED_MESSAGES)


def set_damaged_index_aside() -> Path:
    """Rename a broken index so a new one can be built from the library. Returns where it went."""
    target = DB_FILE.with_name(f"{DB_FILE.stem}.damaged{DB_FILE.suffix}")
    os.replace(DB_FILE, target)
    # A journal left behind would be replayed into the new index.
    DB_FILE.with_name(f"{DB_FILE.name}-journal").unlink(missing_ok=True)
    return target


def _upgrade(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS photos (
            folder_root TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            modified_ns INTEGER NOT NULL,
            capture_ts TEXT,
            capture_year INTEGER,
            capture_month INTEGER,
            capture_day INTEGER,
            media_type TEXT DEFAULT 'image',
            video_metadata_version INTEGER DEFAULT 0,
            live_pair TEXT,
            PRIMARY KEY (folder_root, file_path)
        )
    """)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(photos)")}
    if "media_type" not in columns:
        connection.execute("ALTER TABLE photos ADD COLUMN media_type TEXT DEFAULT 'image'")
    if "video_metadata_version" not in columns:
        connection.execute("ALTER TABLE photos ADD COLUMN video_metadata_version INTEGER DEFAULT 0")
    if "live_pair" not in columns:
        try:
            connection.execute("ALTER TABLE photos ADD COLUMN live_pair TEXT")
        except sqlite3.OperationalError as error:
            # At first launch the gallery, Insights and a scan can open the index at the same moment;
            # whichever adds the column first also pairs what's there.
            if "duplicate column" not in str(error).lower():
                raise
        else:
            # Pair the Live Photos already indexed, so they show once without waiting for a rescan.
            for (folder_root,) in connection.execute("SELECT DISTINCT folder_root FROM photos").fetchall():
                repair_live_photos(connection, folder_root)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_photos_date
        ON photos (folder_root, capture_month, capture_day, capture_year)
    """)
    connection.commit()


# A Live Photo's motion clip is shown as part of its photo, never as a video of its own.
VISIBLE = "NOT (media_type = 'video' AND live_pair IS NOT NULL)"


class MediaRepository:
    def remove(self, folder: Path, path: Path) -> bool:
        """Remove one media item from a folder's index. If it was half of a Live Photo, the other
        half is now a photo or video of its own."""
        folder_root, file_path = str(folder.resolve()), str(path.resolve())
        connection = open_database()
        try:
            cursor = connection.execute(
                "DELETE FROM photos WHERE folder_root = ? AND file_path = ?", (folder_root, file_path))
            connection.execute("UPDATE photos SET live_pair = NULL WHERE folder_root = ? AND live_pair = ?",
                               (folder_root, file_path))
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def preview_items(self, folder: Path) -> list[PreviewItem]:
        """Every indexed item in the folder, for saving previews in the background."""
        connection = open_database()
        try:
            rows = connection.execute(f"""
                SELECT file_path, media_type, file_size, modified_ns, capture_month, capture_day
                FROM photos WHERE folder_root = ? AND {VISIBLE}
            """, (str(folder.resolve()),)).fetchall()
        finally:
            connection.close()
        return [PreviewItem(Path(path), media_type or "image", size, modified, month, day)
                for path, media_type, size, modified, month, day in rows]

    def matches_for_date(self, folder: Path, selected_date: date, media_filter: str,
                         check_files: bool = True) -> list[MediaRecord]:
        """Items captured on this month and day in any year, newest first.

        With `check_files` off, files that can't be found are included too: used while the
        library's drive is disconnected, when the gallery shows saved previews instead.
        """
        days = [selected_date.day]
        if (selected_date.month, selected_date.day) == (2, 28) and not calendar.isleap(selected_date.year):
            # There is no February 29 this year, so leap-day media shows up a day early instead.
            days.append(29)
        sql = f"""
            SELECT file_path, capture_ts, media_type, file_size, modified_ns, live_pair
            FROM photos
            WHERE folder_root = ? AND capture_month = ? AND capture_day IN ({", ".join("?" * len(days))})
              AND {VISIBLE}
        """
        params: list[object] = [str(folder.resolve()), selected_date.month, *days]
        if media_filter == "Photos":
            sql += " AND media_type = 'image'"
        elif media_filter == "Videos":
            sql += " AND media_type = 'video'"
        sql += " ORDER BY capture_year DESC, capture_ts DESC"
        connection = open_database()
        try:
            # All at once: a query still open holds the index's read lock, and the checks below can wait
            # for a sleeping drive, which would make a scan or Move to Trash give up on writing to it.
            rows = connection.execute(sql, params).fetchall()
        finally:
            connection.close()
        records = []
        for file_path, capture_ts, media_type, file_size, modified_ns, live_pair in rows:
            path = Path(file_path)
            if check_files and not path.exists():
                continue
            try:
                captured_at = datetime.fromisoformat(capture_ts)
            except (TypeError, ValueError):
                continue
            live_video = Path(live_pair) if live_pair and media_type != "video" else None
            if check_files and live_video is not None and not live_video.exists():
                live_video = None  # the clip is gone: show the still on its own
            records.append(MediaRecord(path, captured_at, media_type or "image", file_size, modified_ns, live_video))
        return records

    def all_videos(self, folder: Path) -> list[VideoRecord]:
        connection = open_database()
        try:
            rows = connection.execute(f"""
                SELECT file_path, capture_ts, file_size, modified_ns
                FROM photos
                WHERE folder_root = ? AND media_type = 'video' AND {VISIBLE}
                ORDER BY capture_year DESC, capture_month DESC, capture_day DESC,
                         capture_ts DESC, file_path ASC
            """, (str(folder.resolve()),)).fetchall()
            return [VideoRecord(Path(path), timestamp, size, modified) for path, timestamp, size, modified in rows]
        finally:
            connection.close()

    def library_analytics(self, folder: Path) -> AnalyticsResult:
        """Return index-only analytics for one folder.

        Ties are deterministic: the earliest calendar day, year, or month wins.
        Each date-based aggregate ignores only rows missing the components it
        needs, so a row with a month but no year still contributes by month.
        """
        folder_root = str(folder.resolve())
        connection = open_database()
        try:
            combined, videos = connection.execute(f"""
                SELECT COUNT(*),
                       COALESCE(SUM(CASE WHEN media_type = 'video' THEN 1 ELSE 0 END), 0)
                FROM photos
                WHERE folder_root = ? AND {VISIBLE}
            """, (folder_root,)).fetchone()

            busiest_row = connection.execute(f"""
                SELECT capture_month, capture_day, COUNT(*) AS media_count
                FROM photos
                WHERE folder_root = ? AND {VISIBLE}
                  AND capture_month IS NOT NULL
                  AND capture_day IS NOT NULL
                GROUP BY capture_month, capture_day
                ORDER BY media_count DESC, capture_month ASC, capture_day ASC
                LIMIT 1
            """, (folder_root,)).fetchone()

            year_rows = connection.execute(f"""
                SELECT capture_year,
                       SUM(CASE WHEN media_type = 'video' THEN 0 ELSE 1 END) AS photos,
                       SUM(CASE WHEN media_type = 'video' THEN 1 ELSE 0 END) AS videos
                FROM photos
                WHERE folder_root = ? AND {VISIBLE} AND capture_year IS NOT NULL
                GROUP BY capture_year
                ORDER BY capture_year ASC
            """, (folder_root,)).fetchall()
            media_by_year = tuple(YearMediaCount(int(year), int(photos), int(year_videos))
                                  for year, photos, year_videos in year_rows)
            largest = min(media_by_year, key=lambda item: (-item.total, item.year), default=None)

            month_row = connection.execute(f"""
                SELECT capture_month, COUNT(*) AS media_count
                FROM photos
                WHERE folder_root = ? AND {VISIBLE} AND capture_month IS NOT NULL
                GROUP BY capture_month
                ORDER BY media_count DESC, capture_month ASC
                LIMIT 1
            """, (folder_root,)).fetchone()

            return AnalyticsResult(
                total_photos=int(combined - videos),
                total_videos=int(videos),
                combined_total=int(combined),
                busiest_day=(int(busiest_row[0]), int(busiest_row[1])) if busiest_row else None,
                busiest_day_count=int(busiest_row[2]) if busiest_row else 0,
                largest_year=largest.year if largest else None,
                largest_year_count=largest.total if largest else 0,
                media_by_year=media_by_year,
                most_active_month=int(month_row[0]) if month_row else None,
                most_active_month_count=int(month_row[1]) if month_row else 0,
            )
        finally:
            connection.close()
