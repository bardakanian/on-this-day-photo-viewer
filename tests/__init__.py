"""Importing this package points the app at a temporary data folder, so no test can reach the real one.

Tests patch the paths they use, but a background thread can outlive its test and its patches.
Import it before anything from `onthisday`, which copies these paths as it loads.
"""

import atexit
import shutil
import tempfile
from pathlib import Path

from onthisday.core import constants

_DATA = Path(tempfile.mkdtemp(prefix="on-this-day-tests-"))
atexit.register(shutil.rmtree, _DATA, ignore_errors=True)
constants.APP_DIR = _DATA
constants.CONFIG_FILE = _DATA / "config.json"
constants.DB_FILE = _DATA / "photo_index.sqlite3"
constants.THUMBNAIL_DIR = _DATA / "thumbnails"
