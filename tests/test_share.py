"""The macOS share menu: when it's offered, and that a missing file is reported instead of shared."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget

from onthisday.ui import share

APP = QApplication.instance() or QApplication([])


class ShareTests(unittest.TestCase):
    def test_only_offered_on_macos(self):
        with patch.object(share.sys, "platform", "win32"):
            self.assertFalse(share.share_available())

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_offered_on_macos_with_pyobjc(self):
        self.assertTrue(share.share_available())

    def test_missing_file_is_reported_without_showing_the_menu(self):
        widget = QWidget()
        with patch.object(share, "share_available", return_value=True):
            success, detail = share.show_share_menu([Path("/no/such/file.jpg")], widget)
        self.assertFalse(success)
        self.assertIn("no longer exists", detail)

    def test_unavailable_platform_is_reported(self):
        with patch.object(share, "share_available", return_value=False):
            self.assertEqual(share.show_share_menu([Path(__file__)], QWidget())[0], False)


if __name__ == "__main__":
    unittest.main()
