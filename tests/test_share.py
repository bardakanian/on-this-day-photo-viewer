"""The macOS share menu, and the commands that need the file itself, in the real window."""

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

import tests  # noqa: F401  keeps the real app data out of reach
from onthisday.core.models import ViewerItem
from onthisday.ui import main_window, share
from onthisday.ui.main_window import MainWindow
from onthisday.ui.pages.videos_page import VideosPage
from onthisday.ui.pages.viewer_page import ViewerPage

from tests.test_offline import IsolatedAppData

APP = QApplication.instance() or QApplication([])


class ShareTests(unittest.TestCase):
    def test_only_offered_on_macos(self):
        with patch.object(share.sys, "platform", "win32"):
            self.assertFalse(share.share_available())

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_offered_on_macos_with_pyobjc(self):
        self.assertTrue(share.share_available())

    def test_unavailable_platform_is_reported(self):
        with patch.object(share, "share_available", return_value=False):
            self.assertEqual(share.show_share_menu([Path(__file__)], QWidget())[0], False)

    def test_building_the_viewer_opens_no_stray_window(self):
        class Watcher(QObject):
            windows = []

            def eventFilter(self, watched, event):
                if event.type() == QEvent.Type.Show and isinstance(watched, QPushButton) and watched.isWindow():
                    self.windows.append(watched.text())
                return False

        watcher = Watcher()
        APP.installEventFilter(watcher)
        try:
            with patch("onthisday.ui.pages.viewer_page.share_available", return_value=True):
                viewer = ViewerPage()
        finally:
            APP.removeEventFilter(watcher)
        self.assertEqual(watcher.windows, [])
        self.assertFalse(viewer.share_button.isHidden())
        viewer.shutdown()


class VideoLibraryOfflineTests(unittest.TestCase):
    def test_show_in_folder_and_share_need_the_drive(self):
        with patch("onthisday.ui.pages.videos_page.share_available", return_value=True):
            page = VideosPage()

        def enabled():
            return [action.isEnabled() for action in page.table.actions()]

        self.assertEqual(enabled(), [True, True, True])
        page.set_offline(True)
        self.assertEqual(enabled(), [True, False, False])  # Open Video still shows the saved preview
        page.set_offline(False)
        self.assertEqual(enabled(), [True, True, True])


class FileCommandTests(IsolatedAppData):
    def setUp(self):
        super().setUp()
        for name in ("a.jpg", "b.jpg"):
            self.photo(name)
        self.items = [ViewerItem(self.library / name, None, "image", 1, 1) for name in ("a.jpg", "b.jpg")]
        self.window = MainWindow(APP)
        self.window.show()

    def tearDown(self):
        self.window.close()
        self.window.file_pool.waitForDone(5000)
        self.window.deleteLater()
        APP.processEvents()
        super().tearDown()

    def wait_until(self, condition, timeout: float = 10) -> None:
        end = time.time() + timeout
        while time.time() < end and not condition():
            APP.processEvents()
            time.sleep(0.01)
        self.assertTrue(condition(), "timed out")

    def settle(self) -> None:
        self.window.file_pool.waitForDone(5000)
        for _ in range(5):
            APP.processEvents()

    def share_from_viewer(self, meanwhile=lambda: None):
        """Share the first photo from the viewer; `meanwhile` runs while the drive is still answering."""
        window, answered, shared = self.window, threading.Event(), []
        window._open_viewer(self.items, 0)
        real_exists = Path.exists

        def slow_exists(path, *args, **kwargs):
            if path == self.items[0].path:
                answered.wait(5)
            return real_exists(path, *args, **kwargs)

        anchor = window.viewer.more_button  # visible on every system, unlike the Share button
        with patch.object(Path, "exists", slow_exists), \
                patch.object(main_window, "show_share_menu",
                             lambda paths, *args: shared.append(paths) or (True, None)):
            window.share_media(self.items[0].path, anchor, anchor.rect())
            self.assertEqual(shared, [])  # returned at once, though the drive hasn't answered
            meanwhile()
            answered.set()
            self.settle()
        return shared

    def test_share_checks_the_file_off_the_ui_thread(self):
        self.assertEqual(self.share_from_viewer(), [[self.items[0].path]])

    def test_share_is_dropped_after_leaving_the_viewer(self):
        self.assertEqual(self.share_from_viewer(self.window._close_viewer), [])

    def test_share_is_dropped_after_moving_to_another_photo(self):
        self.assertEqual(self.share_from_viewer(lambda: self.window.viewer.step(1)), [])

    def test_show_in_folder_runs_off_the_ui_thread(self):
        threads = []
        with patch.object(main_window, "reveal_in_file_manager",
                          lambda path: threads.append(threading.current_thread()) or (True, None)):
            self.window.reveal_media(self.items[0].path)
            self.settle()
        self.assertEqual(len(threads), 1)
        self.assertIsNot(threads[0], threading.main_thread())

    def test_results_are_handled_on_the_ui_thread(self):
        # Showing a menu or a message from any other thread can crash the app.
        threads = []
        self.window._run_file_task(lambda: None, lambda _result: threads.append(threading.current_thread()))
        self.wait_until(lambda: threads)
        self.assertIs(threads[0], threading.main_thread())

    def test_missing_files_are_reported_for_every_command(self):
        window, missing = self.window, self.library / "gone.jpg"
        for command in (window.open_media, window.reveal_media,
                        lambda path: window.share_media(path, window.stack)):
            with patch.object(window, "_error") as error:
                command(missing)
                self.wait_until(lambda: error.called)
            self.assertIn("gone.jpg", error.call_args.args[1])

    def test_video_library_follows_the_drive(self):
        window = self.window
        window.settings.photo_folder = self.library
        event = {"request_id": window.gallery_request_id, "folder": window.root_folder, "records": [],
                 "date": window.current_date, "filter": "All"}
        window._handle_gallery_event({**event, "unavailable": True})
        self.assertFalse(any(action.isEnabled() for action in window.videos.file_actions))
        window._handle_gallery_event({**event, "unavailable": False})
        self.assertTrue(all(action.isEnabled() for action in window.videos.file_actions))


if __name__ == "__main__":
    unittest.main()
