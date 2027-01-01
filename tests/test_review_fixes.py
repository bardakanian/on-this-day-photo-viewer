"""Regression tests for the bugs fixed in 1.24.1."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import errno
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from PySide6.QtWidgets import QFileDialog

import tests  # noqa: F401  keeps the real app data out of reach
from onthisday.core import database, indexer, media, settings
from onthisday.core.constants import HIGH_THUMBNAIL_EDGE, THUMBNAIL_EDGE, VIDEO_METADATA_VERSION
from onthisday.core.database import MediaRepository
from onthisday.core.indexer import MediaIndexer
from onthisday.core.metadata import probe_video
from onthisday.core.models import ViewerItem
from onthisday.core.settings import AppSettings, SettingsStore
from onthisday.ui.viewer_images import ViewerImageLoader, load_placeholder
from tests.test_auto_refresh import WindowTestCase
from tests.test_bug_fixes import IsolatedAppData, save_with_exif


class LibraryTestCase(IsolatedAppData):
    def setUp(self):
        super().setUp()
        self.library = self.root / "library"
        self.library.mkdir()
        self.patches.append(patch.object(media, "parse_macos_metadata_date", return_value=None))
        self.patches[-1].start()

    def scan(self, **options) -> dict:
        events = []
        MediaIndexer(self.library, threading.Event(), 1, events.append, **options).run()
        return events[-1]

    def rows(self) -> dict[str, tuple]:
        connection = database.open_database()
        try:
            return {Path(path).name: (stamp, version) for path, stamp, version in
                    connection.execute("SELECT file_path, capture_ts, video_metadata_version FROM photos")}
        finally:
            connection.close()

    def photo(self, name: str, size=(16, 12)) -> Path:
        path = self.library / name
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", size, "teal").save(path)
        return path


class KeepWhatCannotBeReadTests(LibraryTestCase):
    def test_a_folder_that_cannot_be_listed_keeps_its_items(self):
        self.photo("a.jpg")
        self.photo("sub/b.jpg")
        self.photo("other/c.jpg")
        self.scan()
        (self.library / "other" / "c.jpg").unlink()
        real = os.scandir

        def scandir(path="."):
            if os.path.basename(os.fspath(path)) == "sub":
                raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
            return real(path)

        with patch.object(os, "scandir", scandir):
            result = self.scan()
        self.assertEqual((result["deleted"], result["errors"]), (1, 1))  # c.jpg really is gone
        self.assertEqual(set(self.rows()), {"a.jpg", "b.jpg"})

    def test_a_file_that_cannot_be_checked_keeps_its_row(self):
        self.photo("a.jpg")
        self.photo("b.jpg")
        self.scan()
        real = Path.stat

        def stat(path, **options):
            if path.name == "b.jpg":
                raise OSError(errno.EIO, "Input/output error")
            return real(path, **options)

        with patch.object(Path, "stat", stat):
            self.assertEqual(self.scan()["deleted"], 0)
        self.assertEqual(set(self.rows()), {"a.jpg", "b.jpg"})

    @unittest.skipUnless(media.HEIC_ENABLED, "pillow-heif is not installed")
    def test_heic_photos_stay_while_heic_support_is_missing(self):
        self.photo("a.jpg")
        self.photo("b.heic")
        self.scan()
        with patch.object(indexer, "HEIC_ENABLED", False):
            self.assertEqual(self.scan()["deleted"], 0)
        self.assertEqual(set(self.rows()), {"a.jpg", "b.heic"})


class UnreadDateTests(LibraryTestCase):
    def test_a_photo_the_drive_failed_to_read_is_read_again(self):
        path = self.library / "a.jpg"
        save_with_exif(path, original="2014:02:03 10:00:00")
        with patch.object(media.Image, "open", side_effect=OSError(errno.EIO, "Input/output error")):
            self.scan()
        self.assertEqual(self.rows()["a.jpg"][1], 0)  # shown by its file date for now
        self.scan()
        self.assertEqual(self.rows()["a.jpg"], ("2014-02-03T10:00:00", VIDEO_METADATA_VERSION))

    def test_a_failed_read_does_not_replace_a_good_date(self):
        path = self.library / "a.jpg"
        save_with_exif(path, original="2014:02:03 10:00:00")
        self.scan()
        with patch.object(indexer, "VIDEO_METADATA_VERSION", VIDEO_METADATA_VERSION + 1), \
                patch.object(media.Image, "open", side_effect=OSError(errno.EIO, "Input/output error")):
            self.scan()
        self.assertEqual(self.rows()["a.jpg"][0], "2014-02-03T10:00:00")

    def test_a_damaged_photo_keeps_its_file_date(self):
        (self.library / "a.jpg").write_bytes(b"not an image")
        self.assertEqual(self.scan()["errors"], 0)
        self.assertEqual(self.rows()["a.jpg"][1], VIDEO_METADATA_VERSION)

    @unittest.skipUnless(media.FFMPEG_ENABLED, "ffmpeg not installed")
    def test_an_ffmpeg_timeout_is_not_an_answer(self):
        path = self.library / "a.mp4"
        path.write_bytes(b"video")
        with patch.object(media.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 10)):
            with self.assertRaises(media.CaptureDateUnread):
                media.get_capture_date(path, "video")
            # The Info panel still gets the best there is.
            self.assertEqual(media.capture_date_with_source(path, "video")[1], media.DATE_FILE)


@unittest.skipUnless(media.FFMPEG_ENABLED, "ffmpeg not installed")
class VideoMetadataTests(LibraryTestCase):
    def video(self, name: str, *metadata: str) -> Path:
        path = self.library / name
        options = [part for entry in metadata for part in ("-metadata", entry)]
        subprocess.run([media.imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=s=64x64:d=1", *options, str(path)], check=True, capture_output=True)
        return path

    def test_text_that_is_not_utf8_does_not_hide_the_video(self):
        path = self.video("a.avi", "title=XXXXCAFE")
        path.write_bytes(path.read_bytes().replace(b"XXXXCAFE", b"Caf\xe9 \x81\x8d."))
        self.assertEqual(self.scan()["errors"], 0)
        self.assertEqual(set(self.rows()), {"a.avi"})
        self.assertEqual(probe_video(path).dimensions, (64, 64))

    def test_an_empty_default_date_does_not_hide_the_video(self):
        self.video("a.mkv", "date=0001-01-01T00:00:00Z")
        self.assertEqual(self.scan()["errors"], 0)
        self.assertEqual(set(self.rows()), {"a.mkv"})

    def test_a_date_local_time_cannot_express_is_skipped(self):
        output = "    creation_time   : 0001-01-01T00:00:00Z\n    date            : 2019-06-01 12:00:00\n"
        self.assertEqual(media.parse_video_date(output), datetime(2019, 6, 1, 12))


class PreviewTests(LibraryTestCase):
    def preview(self, path: Path, edge: int = THUMBNAIL_EDGE, media_type: str = "image") -> Path | None:
        stat = path.stat()
        return media.get_cached_thumbnail(path, media_type, stat.st_size, stat.st_mtime_ns, edge)

    def test_a_full_disk_is_not_a_damaged_photo(self):
        path = self.photo("a.jpg")
        with patch.object(Image.Image, "save", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.assertIsNone(self.preview(path))
        self.assertEqual(list(self.thumb_dir.iterdir()), [])
        self.assertIsNotNone(self.preview(path))

    @unittest.skipUnless(media.FFMPEG_ENABLED, "ffmpeg not installed")
    def test_a_full_disk_is_not_a_damaged_video(self):
        path = self.library / "a.mp4"
        path.write_bytes(b"video")
        frame = subprocess.CompletedProcess([], 0, b"\xff\xd8 a frame", None)
        with patch.object(media.subprocess, "run", return_value=frame):
            with patch.object(Path, "write_bytes", side_effect=OSError(errno.ENOSPC, "No space left on device")):
                self.assertIsNone(self.preview(path, media_type="video"))
            self.assertEqual(list(self.thumb_dir.iterdir()), [])
            self.assertIsNotNone(self.preview(path, media_type="video"))

    def test_sixteen_bit_greys_are_scaled_not_cut_off(self):
        path = self.library / "scan.png"
        Image.new("I;16", (64, 64), 30000).save(path)
        with Image.open(self.preview(path)) as result:
            self.assertAlmostEqual(result.convert("L").getpixel((32, 32)), 117, delta=3)
        self.assertAlmostEqual(media.load_display_image(path, 64).convert("L").getpixel((32, 32)), 117, delta=3)

    def test_the_other_quality_goes_once_the_new_one_is_saved(self):
        done, waiting = self.photo("done.jpg", (1500, 1000)), self.photo("waiting.jpg", (1400, 1000))
        old = [self.preview(path, HIGH_THUMBNAIL_EDGE) for path in (done, waiting)]
        new = self.preview(done, THUMBNAIL_EDGE)
        self.scan(preview_edge=THUMBNAIL_EDGE)
        self.assertEqual([path.exists() for path in (new, *old)], [True, False, True])

    def test_the_viewer_falls_back_to_the_other_quality(self):
        path = self.photo("a.jpg", (1500, 1000))
        stat = path.stat()
        self.preview(path, THUMBNAIL_EDGE)
        path.unlink()
        item = ViewerItem(path, datetime(2020, 1, 1), "image", stat.st_size, stat.st_mtime_ns)
        self.assertIsNotNone(load_placeholder(item, HIGH_THUMBNAIL_EDGE))


class IndexFileTests(LibraryTestCase):
    def test_the_gallery_query_lets_go_of_the_index_before_checking_files(self):
        for number in range(3):
            self.photo(f"{number}.jpg")
        self.scan()
        outcomes = []
        real = Path.exists

        def exists(path, **options):
            if path.suffix == ".jpg" and not outcomes:
                other = sqlite3.connect(database.DB_FILE, timeout=0.1)
                try:
                    other.execute("DELETE FROM photos WHERE file_path = 'not-there'")
                    other.commit()
                    outcomes.append("written")
                except sqlite3.OperationalError as error:
                    outcomes.append(str(error))
                finally:
                    other.close()
            return real(path, **options)

        with patch.object(Path, "exists", exists):
            self.assertEqual(len(MediaRepository().matches_for_date(self.library, date.today(), "All")), 3)
        self.assertEqual(outcomes, ["written"])

    def test_an_item_trashed_while_it_is_read_again_stays_gone(self):
        for number in range(60):
            (self.library / f"{number:02}.mp4").write_bytes(b"x")
        trashed = self.library / "00.mp4"

        def emit(event):
            if event["type"] == "scan_progress" and trashed.exists():
                trashed.unlink()
                self.assertTrue(MediaRepository().remove(self.library, trashed))

        with patch.object(indexer, "get_capture_date", return_value=datetime(2020, 5, 1)):
            self.scan()
            with patch.object(indexer, "VIDEO_METADATA_VERSION", VIDEO_METADATA_VERSION + 1):
                MediaIndexer(self.library, threading.Event(), 2, emit).run()
        rows = self.rows()
        self.assertFalse(trashed.exists())
        self.assertNotIn("00.mp4", rows)
        # Whichever order the folder was listed in, everything else was updated.
        self.assertEqual(({version for _, version in rows.values()}, len(rows)), ({VIDEO_METADATA_VERSION + 1}, 59))

    def test_a_damaged_index_is_set_aside_and_built_again(self):
        self.photo("a.jpg")
        self.scan()
        database.DB_FILE.write_bytes(b"garbage" * 500)
        with self.assertLogs("onthisday.core.indexer", "ERROR"):
            self.assertEqual(self.scan()["type"], "scan_complete")
        self.assertEqual(set(self.rows()), {"a.jpg"})
        self.assertTrue(database.DB_FILE.with_name("photo_index.damaged.sqlite3").exists())

    def test_a_busy_index_is_not_a_damaged_one(self):
        self.assertFalse(database.is_damaged_index(sqlite3.OperationalError("database is locked")))


class SettingsFileTests(unittest.TestCase):
    def test_a_save_that_fails_leaves_the_settings_alone(self):

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            app_dir = Path(temp)
            with patch.object(settings, "APP_DIR", app_dir), \
                    patch.object(settings, "CONFIG_FILE", app_dir / "config.json"), \
                    patch.object(settings, "THUMBNAIL_DIR", app_dir / "thumbnails"):
                SettingsStore().save(AppSettings(Path("/Volumes/Photos")))

                def full(path, *_args, **_options):
                    path.touch()
                    raise OSError(errno.ENOSPC, "No space left on device")

                with patch.object(Path, "write_text", full), self.assertRaises(OSError):
                    SettingsStore().save(AppSettings(Path("/Volumes/Photos"), tile_size=200))
                self.assertEqual(SettingsStore().load().photo_folder, Path("/Volumes/Photos"))
                self.assertEqual([path.name for path in app_dir.glob("config*")], ["config.json"])


class DriveTests(WindowTestCase):
    """The gallery and the viewer follow the library's drive as it goes and comes back."""

    def scan(self, **options) -> None:
        finished = self.window.last_scan_finished
        self.window.start_indexing(**options)
        self.wait_until(lambda: self.window.last_scan_finished != finished)
        self.wait_until(lambda: not self.window.scan_running())

    def unplug(self) -> None:
        # Windows won't rename a folder while one of its files is being read.
        saver = self.window.preview_thread
        self.wait_until(lambda: saver is None or not saver.is_alive())
        self.library.rename(self.unplugged)

    def test_a_scan_that_finds_the_drive_gone_switches_to_saved_previews(self):
        self.scan()
        self.wait_until(lambda: self.shown() == {"first.jpg"})
        self.unplug()
        self.scan(automatic=True)
        self.wait_until(lambda: self.window.library_unavailable and self.window.gallery.grid.offline)
        self.assertEqual(self.shown(), {"first.jpg"})

    def test_an_open_viewer_follows_the_drive(self):
        self.scan()
        self.wait_until(lambda: self.shown() == {"first.jpg"})
        window, viewer = self.window, self.window.viewer
        self.unplug()
        window.refresh_gallery()
        self.wait_until(lambda: window.library_unavailable)
        window._open_from_gallery(window.gallery.records[0])
        viewer.info_button.setChecked(True)
        self.wait_until(lambda: viewer._original_failed and ("Date from", "Library index (file not available)")
                        in viewer.info_panel.rows)
        self.assertFalse(viewer.trash_button.isEnabled())

        self.unplugged.rename(self.library)
        window.refresh_gallery()
        self.wait_until(lambda: viewer._screen_decoded)  # the original, not the failure from before
        self.assertTrue(viewer.trash_button.isEnabled())
        self.assertNotIn("original unavailable", viewer.subtitle.text())
        self.wait_until(lambda: viewer._placeholder_done
                        and any(label == "File size" for label, _ in viewer.info_panel.rows))

        self.unplug()
        window.refresh_gallery()
        self.wait_until(lambda: viewer.offline)
        self.assertFalse(viewer.trash_button.isEnabled())


class StalePagesTests(WindowTestCase):
    def test_another_folder_replaces_the_videos_shown(self):
        other = self.library.with_name("other")
        other.mkdir()
        window = self.window
        for folder, name in ((self.library, "here.mp4"), (other, "there.mp4")):
            (folder / name).write_bytes(b"video")
            MediaIndexer(folder, threading.Event(), 1, lambda event: None).run()
        window.show_videos()
        self.assertEqual([row.path.name for row in window.videos.model.rows], ["here.mp4"])
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(other)), \
                patch.object(window, "start_indexing"):
            window.choose_folder()
        self.assertEqual([row.path.name for row in window.videos.model.rows], ["there.mp4"])

    def test_another_folder_closes_the_viewer(self):
        window = self.window
        window._open_viewer([ViewerItem(self.library / "first.jpg", None, "image", 1, 1)], 0)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.library)), \
                patch.object(window, "start_indexing"):
            window.choose_folder()
        self.assertIs(window.stack.currentWidget(), window.gallery)

    def finish(self, updated: int) -> int:
        window = self.window
        with patch.object(window, "refresh_gallery") as refresh, patch.object(window, "start_saving_previews"):
            window._handle_index_event({"type": "scan_complete", "scan_id": window.active_scan_id, "updated": updated,
                                        "deleted": 0, "errors": 0, "total_indexed": 3, "total_videos": 0})
        return refresh.call_count

    def test_changes_found_by_a_scan_that_was_replaced_are_shown_after_the_next(self):
        self.window.pending_index_start = True  # Rescan was chosen as the scan finished
        self.assertEqual(self.finish(updated=1), 0)
        self.window.pending_index_start = False
        self.assertEqual(self.finish(updated=0), 1)
        self.assertEqual(self.finish(updated=0), 0)  # once is enough


class ViewerCacheTests(unittest.TestCase):
    def test_a_failed_decode_is_not_remembered(self):
        loader = ViewerImageLoader()
        item = ViewerItem(Path("/gone/a.jpg"), None, "image", 1, 1)
        loader._on_loaded((item.key, 800), (None, None))
        self.assertEqual(len(loader._cache), 0)
        loader.shutdown()


if __name__ == "__main__":
    unittest.main()
