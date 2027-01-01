"""Regression tests for the bugs fixed in 1.20.2: a damaged photo stopping the preview saver, and a scan
locking the index so Move to Trash froze the window."""

import io
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import tests  # noqa: F401  keeps the real app data out of reach
from onthisday.core import database, indexer, media
from onthisday.core.indexer import MediaIndexer
from onthisday.core.models import PreviewItem
from onthisday.core.thumbnail_warmer import warm_thumbnails


class IsolatedAppData(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        app_dir = self.root / "app-data"
        self.thumbnails = app_dir / "thumbnails"
        self.patches = [
            patch.object(database, "APP_DIR", app_dir),
            patch.object(database, "DB_FILE", app_dir / "photo_index.sqlite3"),
            patch.object(database, "THUMBNAIL_DIR", self.thumbnails),
            patch.object(media, "THUMBNAIL_DIR", self.thumbnails),
        ]
        for item in self.patches:
            item.start()
        self.library = self.root / "library"
        self.library.mkdir()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def item(self, path: Path) -> PreviewItem:
        stat = path.stat()
        return PreviewItem(path, "image", stat.st_size, stat.st_mtime_ns, 1, 1)


def damaged_heic(path: Path) -> None:
    """A HEIC whose header claims an absurd height, which makes pillow-heif raise RuntimeError."""
    buffer = io.BytesIO()
    Image.new("RGB", (300, 200), "red").save(buffer, "HEIF")
    data = bytearray(buffer.getvalue())
    size_box = data.find(b"ispe")
    data[size_box + 12:size_box + 16] = (14_155_976).to_bytes(4, "big")
    path.write_bytes(bytes(data))


class DamagedPhotoTests(IsolatedAppData):
    def test_unexpected_error_is_remembered_as_a_failure(self):
        photo = self.library / "odd.jpg"
        Image.new("RGB", (8, 8)).save(photo)
        item = self.item(photo)
        with patch.object(media, "_image_thumbnail", side_effect=RuntimeError("decoder gave up")):
            self.assertIsNone(media.get_cached_thumbnail(photo, "image", item.file_size, item.modified_ns))
        self.assertTrue(media.failure_marker_path(photo, item.file_size, item.modified_ns).exists())

    @unittest.skipUnless(media.HEIC_ENABLED, "pillow-heif is not installed")
    def test_damaged_heic_gets_a_failure_marker(self):
        photo = self.library / "IMG_0001.HEIC"
        damaged_heic(photo)
        item = self.item(photo)
        self.assertIsNone(media.get_cached_thumbnail(photo, "image", item.file_size, item.modified_ns))
        self.assertTrue(media.failure_marker_path(photo, item.file_size, item.modified_ns).exists())

    @unittest.skipUnless(media.HEIC_ENABLED, "pillow-heif is not installed")
    def test_corrupt_heic_does_not_crash_the_app(self):
        # Opening this file crashed pillow-heif 1.5, which no exception handler can catch, so it runs in
        # a process of its own. The picture is random noise, with a few bytes of its header changed.
        sample = Path(__file__).with_name("data") / "corrupt-metadata.heic"
        script = ("import sys; from pathlib import Path; import tests; from onthisday.core import media; "
                  "media.get_image_exif_date(Path(sys.argv[1])); media.display_size(Path(sys.argv[1]))")
        result = subprocess.run([sys.executable, "-c", script, str(sample)], capture_output=True, timeout=60,
                                cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    @unittest.skipUnless(media.HEIC_ENABLED, "pillow-heif is not installed")
    def test_damaged_heic_does_not_stop_the_preview_saver(self):
        damaged = self.library / "IMG_0001.HEIC"
        damaged_heic(damaged)
        items = [self.item(damaged)]
        for number in range(5):
            photo = self.library / f"ok{number}.jpg"
            Image.new("RGB", (64, 64), "blue").save(photo)
            items.append(self.item(photo))
        result = warm_thumbnails(items, self.library, threading.Event(), workers=1)
        self.assertEqual((result.created, result.failed, result.stopped), (5, 1, False))

    def test_any_error_from_one_file_counts_as_one_failure(self):
        photos = []
        for number in range(4):
            photo = self.library / f"p{number}.jpg"
            Image.new("RGB", (8, 8)).save(photo)
            photos.append(photo)
        real = media.get_cached_thumbnail

        def flaky(path, *args):
            if path == photos[0]:
                raise MemoryError
            return real(path, *args)

        with patch.object(media, "get_cached_thumbnail", side_effect=flaky):
            result = warm_thumbnails([self.item(photo) for photo in photos], self.library, threading.Event(),
                                     workers=1)
        self.assertEqual((result.created, result.failed), (3, 1))


class ScanLockTests(IsolatedAppData):
    """While a scan reads dates, the index stays free for other writers such as Move to Trash."""

    FILES = 120

    def setUp(self):
        super().setUp()
        for number in range(self.FILES):
            (self.library / f"IMG_{number:04d}.jpg").write_bytes(b"x")
        for item in (patch.object(indexer, "METADATA_WORKERS", 1),
                     patch.object(indexer, "get_capture_date", return_value=datetime(2020, 5, 1, 12))):
            item.start()
            self.patches.append(item)

    def indexed(self) -> int:
        connection = database.open_database()
        try:
            return connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        finally:
            connection.close()

    def test_index_can_be_written_while_a_scan_runs(self):
        outcomes = []

        def emit(event):
            # Progress is reported between stored rows, mid-scan.
            if event["type"] == "scan_progress" and not outcomes:
                other = sqlite3.connect(database.DB_FILE, timeout=0.2)
                try:
                    other.execute("DELETE FROM photos WHERE file_path = 'not-there'")
                    other.commit()
                    outcomes.append("written")
                except sqlite3.OperationalError as error:
                    outcomes.append(str(error))
                finally:
                    other.close()

        MediaIndexer(self.library, threading.Event(), 1, emit).run()
        self.assertEqual(outcomes, ["written"])
        self.assertEqual(self.indexed(), self.FILES)

    def test_rows_read_before_a_cancel_are_kept(self):
        stop = threading.Event()
        events = []

        def emit(event):
            events.append(event["type"])
            if event["type"] == "scan_progress":
                stop.set()

        MediaIndexer(self.library, stop, 1, emit).run()
        self.assertIn("scan_cancelled", events)
        self.assertGreater(self.indexed(), 0)


if __name__ == "__main__":
    unittest.main()
