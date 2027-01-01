import errno
import hashlib
import logging
import os
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

from PIL import Image, ImageOps

from .constants import HIGH_THUMBNAIL_EDGE, THUMBNAIL_DIR, THUMBNAIL_EDGE, THUMBNAIL_EDGES, VIDEO_EXTENSIONS
from .database import ensure_app_dirs

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIC_ENABLED = True
except ImportError:
    HEIC_ENABLED = False

try:
    import imageio_ffmpeg
    FFMPEG_ENABLED = True
except ImportError:
    imageio_ffmpeg = None
    FFMPEG_ENABLED = False

Image.MAX_IMAGE_PIXELS = None

LOGGER = logging.getLogger(__name__)

# On Windows, run ffmpeg without a console window. Otherwise, when the app has no console of
# its own (started from a shortcut with pythonw), one would flash up for every video processed.
_NO_CONSOLE = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def media_type_for_path(path: Path) -> str:
    return "video" if path.suffix.lower() in VIDEO_EXTENSIONS else "image"


# Clocks that were never set, and "zero" timestamps, show up as these dates. They are never real
# capture times; treating them as missing lets the next source of a date be used instead.
_PLACEHOLDER_DAYS = {(1904, 1, 1), (1970, 1, 1), (1980, 1, 1)}


def is_placeholder_date(value: datetime) -> bool:
    """True for epoch and unset-clock dates (checked a day either side to allow for time zones)."""
    if value.year < 1900 or value.year > datetime.now().year + 1:
        return True
    for offset in (-1, 0, 1):
        day = value + timedelta(days=offset)
        if (day.year, day.month, day.day) in _PLACEHOLDER_DAYS:
            return True
    return False


def _usable(value: datetime | None) -> datetime | None:
    return value if value is not None and not is_placeholder_date(value) else None


class SourceUnread(Exception):
    """A file couldn't be read just now (a timeout, a drive error), which says nothing about its dates."""


class CaptureDateUnread(Exception):
    """The capture date could not be looked up properly. `fallback` is the best guess without it."""

    def __init__(self, fallback: datetime | None):
        super().__init__("The file could not be read for its capture date")
        self.fallback = fallback


# Errors that last: the file is damaged (Pillow reports those without a code, or seeks somewhere
# impossible) or may not be read at all. Any other error code is the drive or the system failing.
_LASTING_ERRORS = {None, errno.EINVAL, errno.EACCES, errno.EPERM}


_SPOTLIGHT_FIELDS = ("kMDItemContentCreationDate", "kMDItemFSCreationDate")
# Spotlight dates within this many seconds of the file's own creation time carry no extra information.
_SAME_MOMENT_SECONDS = 2


def _parse_spotlight_value(value: str) -> datetime | None:
    value = value.strip()
    if not value or value == "(null)":
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S %z").astimezone().replace(tzinfo=None)
    except ValueError:
        return None


def choose_spotlight_date(content_created: datetime | None, file_created: datetime | None) -> datetime | None:
    """Spotlight's content date, but only when it says more than the file system does.

    For files without embedded dates, Spotlight reports the file's own creation time as the
    content date. That is when the file was copied to this disk (a backup, an export, a
    download), not when the photo was taken, so it must not be used as a capture date.
    """
    if content_created is None:
        return None
    if file_created is not None and abs((content_created - file_created).total_seconds()) <= _SAME_MOMENT_SECONDS:
        return None
    return content_created


def parse_macos_metadata_date(path: Path) -> datetime | None:
    """A capture date Spotlight found inside the file, or None."""
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["mdls", "-raw", *(arg for field in _SPOTLIGHT_FIELDS for arg in ("-name", field)), str(path)],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise SourceUnread from error
    except (OSError, subprocess.SubprocessError):
        return None
    # With -raw, values are separated by NUL characters, in the order requested.
    values = result.stdout.split("\0")
    if len(values) < 2:
        return None
    return choose_spotlight_date(_parse_spotlight_value(values[0]), _parse_spotlight_value(values[1]))


_EXIF_IFD = 0x8769
# (IFD, tag): when the photo was taken, when it was digitized, then when the file was last changed.
_EXIF_DATE_TAGS = ((_EXIF_IFD, 36867), (_EXIF_IFD, 36868), (None, 306))


def get_image_exif_date(path: Path) -> datetime | None:
    """The first usable EXIF date. DateTimeOriginal and DateTimeDigitized live in the Exif
    sub-IFD, not the main one, so they must be read from there; DateTime (306) is in the main
    IFD but is rewritten by photo editors, so it is only a last resort."""
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            if not exif:
                return None
            sub_ifd = exif.get_ifd(_EXIF_IFD)
            for ifd, tag in _EXIF_DATE_TAGS:
                value = (sub_ifd if ifd == _EXIF_IFD else exif).get(tag)
                if not value:
                    continue
                if isinstance(value, bytes):
                    value = value.decode("utf-8", errors="ignore")
                for date_format in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                    try:
                        parsed = datetime.strptime(str(value).strip().rstrip("\0"), date_format)
                    except ValueError:
                        continue
                    if _usable(parsed):
                        return parsed
                    break  # a placeholder: try the next tag
    except OSError as error:
        if error.errno not in _LASTING_ERRORS:
            raise SourceUnread from error
    except (ValueError, TypeError):
        pass
    return None


# QuickTime's creation date (iPhone, many cameras) is the local time where the video was made,
# with its UTC offset: "2024-11-01T22:30:12-0700". It's kept as that wall-clock time, like EXIF
# dates are. creation_time is UTC, so it can only be converted with this computer's time zone,
# which puts a video recorded while travelling on the wrong day.
_LOCAL_DATE_KEYS = {"com.apple.quicktime.creationdate"}
_OTHER_DATE_KEYS = {"date", "date-eng", "creation date"}


def parse_video_date(probe_output: str) -> datetime | None:
    """The best capture date in `ffmpeg -i` output, or None."""
    local, utc, other = [], [], []
    for line in probe_output.splitlines():
        key, separator, value = line.strip().partition(":")
        if not separator:
            continue
        key, value = key.strip().lower(), value.strip()
        if key in _LOCAL_DATE_KEYS:
            local.append(value)
        elif key == "creation_time":
            utc.append(value)
        elif key in _OTHER_DATE_KEYS:
            other.append(value)
    for values, keep_wall_time in ((local, True), (utc, False), (other, False)):
        for value in filter(None, values):
            parsed = _parse_video_timestamp(value)
            if parsed is None:
                continue
            if parsed.tzinfo:
                try:
                    parsed = (parsed if keep_wall_time else parsed.astimezone()).replace(tzinfo=None)
                except (OverflowError, OSError):
                    continue  # an empty default such as 0001-01-01, which local time can't express
            if _usable(parsed):
                return parsed
            # A placeholder (e.g. 1904 from an unset clock): try the next candidate.
    return None


def _parse_video_timestamp(value: str) -> datetime | None:
    normalized = value.replace("Z", "+00:00")
    for parser in (
        datetime.fromisoformat,
        lambda item: datetime.strptime(item, "%Y-%m-%d %H:%M:%S"),
        lambda item: datetime.strptime(item, "%Y/%m/%d %H:%M:%S"),
    ):
        try:
            return parser(normalized)
        except ValueError:
            continue
    return None


def get_video_metadata_date(path: Path) -> datetime | None:
    if not FFMPEG_ENABLED:
        return None
    try:
        result = subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(path)],
            # ffmpeg writes UTF-8 whatever the system's encoding is, and passes on a file's own text as it is.
            capture_output=True, encoding="utf-8", errors="replace", timeout=10, check=False,
            creationflags=_NO_CONSOLE,
        )
    except subprocess.TimeoutExpired as error:
        raise SourceUnread from error
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_video_date(result.stderr)


def get_filesystem_date(path: Path) -> datetime | None:
    """The earlier of the file's creation and modification times.

    Copying a file (to a backup drive, a new Mac, a cloud export) resets its creation time
    to the copy time but keeps its modification time, so the earlier one is closer to when
    the photo or video was actually made.
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    # st_birthtime exists on macOS, and on Windows from Python 3.12; before that Windows
    # reports the creation time as st_ctime (elsewhere st_ctime is the last metadata change).
    created = getattr(stat, "st_birthtime", stat.st_ctime if os.name == "nt" else stat.st_mtime)
    candidates = [datetime.fromtimestamp(stamp) for stamp in (stat.st_mtime, created) if stamp > 0]
    # Ignore zero and unset-clock timestamps some filesystems and memory cards report.
    valid = [value for value in candidates if not is_placeholder_date(value)]
    return min(valid or candidates, default=None)


# Where a capture date came from, as returned by capture_date_with_source.
DATE_EMBEDDED, DATE_SPOTLIGHT, DATE_FILE = "embedded", "spotlight", "file"


def _find_capture_date(path: Path, media_type: str) -> tuple[datetime | None, str | None, bool]:
    """The capture date, where it came from, and whether every better source was really read."""
    complete = True
    # Embedded date first, then a date Spotlight found in the content, then the file's own times.
    for read, source in ((get_image_exif_date if media_type == "image" else get_video_metadata_date, DATE_EMBEDDED),
                         (parse_macos_metadata_date, DATE_SPOTLIGHT)):
        try:
            found = _usable(read(path))
        except SourceUnread:
            complete = False
            continue
        if found:
            return found, source, complete
    filesystem = get_filesystem_date(path)
    return filesystem, DATE_FILE if filesystem else None, complete


def capture_date_with_source(path: Path, media_type: str) -> tuple[datetime | None, str | None]:
    """The capture date and which of DATE_EMBEDDED, DATE_SPOTLIGHT or DATE_FILE it came from."""
    return _find_capture_date(path, media_type)[:2]


def get_capture_date(path: Path, media_type: str) -> datetime | None:
    """The capture date to index. Raises CaptureDateUnread if the file couldn't be read for it just now,
    so a guess made without its metadata isn't kept as the answer."""
    found, _source, complete = _find_capture_date(path, media_type)
    if not complete:
        raise CaptureDateUnread(found)
    return found


# FAT and exFAT drives keep modification times to the even second, rounded up when a file is copied there.
_COARSEST_MTIME_NS = 2_000_000_000


def preview_identity(path: Path, file_size: int, modified_ns: int) -> str:
    """What a saved preview belongs to: the file's name, size and modification time, not its folder.

    A copy of the library on another drive (or in a moved folder) then uses the previews already saved.
    The time is rounded the way FAT and exFAT round it, and the name's accents and capitals are evened
    out, since drives store those differently too.
    """
    name = unicodedata.normalize("NFC", path.name).casefold()
    return f"{name}|{file_size}|{-(-modified_ns // _COARSEST_MTIME_NS)}"


def thumbnail_cache_path(path: Path, file_size: int, modified_ns: int, edge: int = THUMBNAIL_EDGE) -> Path:
    signature = f"preview|{preview_identity(path, file_size, modified_ns)}|edge{edge}"
    return THUMBNAIL_DIR / f"{hashlib.sha256(signature.encode()).hexdigest()}.jpg"


def old_thumbnail_path(path: Path, file_size: int, modified_ns: int, edge: int = THUMBNAIL_EDGE) -> Path:
    """Where versions before 1.24.0 saved the preview, under a name made from the file's full path."""
    signature = f"{path}|{file_size}|{modified_ns}|edge{edge}"
    return THUMBNAIL_DIR / f"{hashlib.sha256(signature.encode()).hexdigest()}.jpg"


def saved_thumbnail(path: Path, file_size: int, modified_ns: int, edge: int = THUMBNAIL_EDGE) -> Path | None:
    """The preview already saved for this file or a copy of it, or None."""
    target = thumbnail_cache_path(path, file_size, modified_ns, edge)
    if target.exists():
        return target
    try:
        # Not renamed yet by preview_cache.rename_old_previews, which may be running right now.
        os.replace(old_thumbnail_path(path, file_size, modified_ns, edge), target)
    except OSError:
        return target if target.exists() else None
    return target


def other_thumbnail_edge(edge: int) -> int:
    """The other quality's edge, whose preview stands in while this one is being made."""
    return THUMBNAIL_EDGE if edge == HIGH_THUMBNAIL_EDGE else HIGH_THUMBNAIL_EDGE


def failure_marker_path(path: Path, file_size: int, modified_ns: int, edge: int = THUMBNAIL_EDGE) -> Path:
    """Marks one file as unreadable. Unlike a preview it belongs to the full path: a file damaged on
    one drive says nothing about its copy on another."""
    return old_thumbnail_path(path, file_size, modified_ns, edge).with_suffix(".failed")


# Thumbnails are written to a ".part" file and renamed into place, so a half-written file
# (the app quit mid-write, or two cards made the same thumbnail at once) is never served.
_PARTIAL_SUFFIX = ".part"
_STALE_PARTIAL_SECONDS = 3600


def _partial_path(target: Path) -> Path:
    return target.with_name(f"{target.stem}.{os.getpid()}-{threading.get_ident()}{_PARTIAL_SUFFIX}")


def thumbnail_cache_files(path: Path, file_size: int, modified_ns: int) -> list[Path]:
    """Every cache file that may exist for one media item, at either preview quality. The previews
    may be shared with copies of the file."""
    files = []
    for edge in THUMBNAIL_EDGES:
        old = old_thumbnail_path(path, file_size, modified_ns, edge)
        files += [thumbnail_cache_path(path, file_size, modified_ns, edge), old, old.with_suffix(".failed")]
    return files


def prune_thumbnail_cache(items: Iterable[tuple[str, int, int]], preview_edge: int | None = None) -> int:
    """Delete cached thumbnails (and failure markers) not belonging to any (path, size, mtime) given.

    With `preview_edge`, the quality in use, an item's preview at the other quality goes too once it
    has one at this quality; until then the other one stands in for it.
    Returns how many files were removed.
    """
    entries = list(THUMBNAIL_DIR.iterdir())
    names = {entry.name for entry in entries}
    keep = set()
    for file_path, file_size, modified_ns in items:
        path = Path(file_path)
        cached = {entry.name for entry in thumbnail_cache_files(path, file_size, modified_ns)}
        if preview_edge is not None and thumbnail_cache_path(path, file_size, modified_ns, preview_edge).name in names:
            cached.discard(
                thumbnail_cache_path(path, file_size, modified_ns, other_thumbnail_edge(preview_edge)).name)
        keep |= cached
    removed = 0
    stale_before = time.time() - _STALE_PARTIAL_SECONDS
    for entry in entries:
        # Leftovers of interrupted writes; recent ones may still be in progress.
        abandoned = entry.suffix == _PARTIAL_SUFFIX and _modified_before(entry, stale_before)
        if abandoned or (entry.suffix in {".jpg", ".failed"} and entry.name not in keep):
            try:
                entry.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _modified_before(path: Path, moment: float) -> bool:
    try:
        return path.stat().st_mtime < moment
    except OSError:
        return False


class PreviewNotSaved(Exception):
    """The source was read, but its preview could not be written (a full disk, for example)."""


def _save_preview(target: Path, write: Callable[[Path], object]) -> None:
    """Have `write` fill a partial file, then rename it into place."""
    partial = _partial_path(target)
    try:
        write(partial)
        os.replace(partial, target)
    except OSError as error:
        raise PreviewNotSaved(str(error)) from error
    finally:
        partial.unlink(missing_ok=True)


def _eight_bit(image: Image.Image) -> Image.Image:
    """Scale a 16-bit greyscale image down to 8 bits. Pillow's own conversion cuts every value over
    255 to white instead."""
    if not image.mode.startswith("I;16"):
        return image
    return image.convert("I").point(lambda value: value * (1 / 256)).convert("L")


def _image_thumbnail(source: Path, target: Path, edge: int = THUMBNAIL_EDGE) -> None:
    with Image.open(source) as image:
        if getattr(image, "is_animated", False):
            try:
                image.seek(0)
            except EOFError:
                pass
        # Let JPEGs decode at a reduced scale. This must happen before exif_transpose
        # loads the full image; a square request covers both rotated orientations.
        image.draft("RGB", (edge, edge))
        image = ImageOps.exif_transpose(image)
        image = _eight_bit(image).convert("RGB")
        # The aspect ratio is kept and nothing is padded, so the gallery crops its own square tiles.
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        _save_preview(target, lambda partial: image.save(partial, "JPEG", quality=88, optimize=True))


def _video_thumbnail(source: Path, target: Path, edge: int = THUMBNAIL_EDGE) -> bool:
    # Prefer a frame one second in (skips black fade-ins); clips shorter than that
    # produce nothing, so fall back to the very first frame.
    for seek in (["-ss", "1"], []):
        try:
            # The frame comes back through a pipe, so a video without one isn't mistaken for a full disk.
            result = subprocess.run([
                imageio_ffmpeg.get_ffmpeg_exe(), *seek, "-i", str(source),
                "-frames:v", "1", "-vf",
                f"scale={edge}:{edge}:force_original_aspect_ratio=decrease",
                "-q:v", "3", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1",
            ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False,
                creationflags=_NO_CONSOLE)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.stdout:
            _save_preview(target, lambda partial: partial.write_bytes(result.stdout))
            return True
    return False


def get_cached_thumbnail(path: Path, media_type: str, file_size: int, modified_ns: int,
                         edge: int = THUMBNAIL_EDGE) -> Path | None:
    ensure_app_dirs()
    saved = saved_thumbnail(path, file_size, modified_ns, edge)
    if saved is not None:
        return saved
    target = thumbnail_cache_path(path, file_size, modified_ns, edge)
    failed = failure_marker_path(path, file_size, modified_ns, edge)
    if failed.exists():
        return None
    if media_type == "video" and not FFMPEG_ENABLED:
        return None
    try:
        if media_type == "video":
            if not _video_thumbnail(path, target, edge):
                raise OSError("ffmpeg produced no frame")
        else:
            _image_thumbnail(path, target, edge)
        return target
    except PreviewNotSaved as error:
        LOGGER.warning("Could not save a preview: %s", error)
        return None  # nothing wrong with the file itself, so it's tried again next time
    except Exception:
        # Not only OSError and ValueError: a damaged HEIC makes pillow-heif raise RuntimeError, and an
        # escaped error would stop the background preview saver at the same file on every run.
        try:
            target.unlink(missing_ok=True)
            # Remember the failure so the file isn't re-decoded every time it is shown.
            # Skip this when the source is missing (e.g. an unmounted drive) so it retries later.
            # The cache key includes size and mtime, so editing the file also retries.
            if path.exists():
                failed.touch()
        except OSError:
            pass
        return None


def is_read_only_folder(path: Path) -> bool:
    """True when the folder's drive is mounted read-only, as macOS mounts NTFS drives."""
    if not hasattr(os, "statvfs"):  # Windows
        return False
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except OSError:
        return False


def read_only_trash_reason() -> str:
    reason = "This drive is read-only on this computer, so files on it can't be moved to the Trash."
    return f"{reason} macOS can read NTFS drives but can't change them." if sys.platform == "darwin" else reason


def missing_file_reason(path: Path) -> str:
    return f"“{path.name}” can't be found."


def open_in_default_app(path: Path) -> tuple[bool, str | None]:
    """Checks the file, which can wait for a sleeping drive: call it off the UI thread."""
    # `open` runs on its own and reports a missing file to nobody, so check first.
    if not path.exists():
        return False, missing_file_reason(path)
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        elif os.name == "nt":
            os.startfile(str(path))
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return True, None
    except OSError as exc:
        return False, str(exc)


def reveal_label(platform: str = sys.platform) -> str:
    """What the file manager is called, for the button and menu item that show a file in it."""
    if platform == "darwin":
        return "Show in Finder"
    if platform.startswith("win"):
        return "Show in File Explorer"
    return "Show in Folder"


def reveal_command(path: Path, platform: str = sys.platform) -> list[str] | str:
    """The command that opens the folder holding `path`, with the file selected where the system can."""
    if platform == "darwin":
        return ["open", "-R", str(path)]
    if platform.startswith("win"):
        # Explorer parses its own command line, so the path is quoted after "/select," by hand.
        return f'explorer /select,"{path}"'
    return ["xdg-open", str(path.parent)]


def reveal_in_file_manager(path: Path) -> tuple[bool, str | None]:
    """Checks the file, which can wait for a sleeping drive: call it off the UI thread."""
    if not path.exists():
        return False, missing_file_reason(path)
    try:
        subprocess.Popen(reveal_command(path), creationflags=_NO_CONSOLE)
        return True, None
    except OSError as exc:
        return False, str(exc)


def load_display_image(path: Path, max_edge: int) -> Image.Image:
    """Decode a photo for the viewer: EXIF-rotated, at most `max_edge` on its longest side."""
    with Image.open(path) as image:
        if getattr(image, "is_animated", False):
            try:
                image.seek(0)
            except EOFError:
                pass
        image.draft("RGB", (max_edge, max_edge))
        image = ImageOps.exif_transpose(image)
        image = _eight_bit(image)
        image = image.convert("RGBA") if image.mode in {"RGBA", "LA", "P"} else image.convert("RGB")
        if max(image.size) > max_edge:
            image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        return image


def format_duration(milliseconds: int) -> str:
    total = max(0, int(round(milliseconds / 1000)))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def display_size(path: Path) -> tuple[int, int] | None:
    """Pixel size of a photo as displayed (EXIF rotation applied), read from the header only."""
    try:
        with Image.open(path) as image:
            width, height = image.size
            orientation = image.getexif().get(0x0112, 1)
    except (OSError, ValueError, TypeError):
        return None
    return (height, width) if orientation in (5, 6, 7, 8) else (width, height)
