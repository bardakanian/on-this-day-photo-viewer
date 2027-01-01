# On This Day

[![CI](https://github.com/bardakanian/on-this-day-photo-viewer/actions/workflows/ci.yml/badge.svg)](https://github.com/bardakanian/on-this-day-photo-viewer/actions/workflows/ci.yml)

A privacy-first desktop app for rediscovering photos and videos captured on the
same calendar day across different years.

On This Day turns a local media folder into a focused daily timeline. It reads
capture dates from media metadata, builds a reusable SQLite index, and presents
matching moments in a polished PySide6 interface. Media inspection, thumbnail
generation, search, and library analytics all stay on your computer.

## Highlights

- Recursively indexes a local folder without uploading its contents.
- Groups matching photos and videos by capture year for the selected month and day.
- Browses the previous day, next day, or today's date from the main toolbar.
- Filters the gallery to all media, photos only, or videos only.
- Shows an iPhone Live Photo (a HEIC or JPG plus a MOV with the same name) once, with a
  Live Photo badge, and plays its motion in the viewer.
- Shows the day as a grid of square tiles, like Photos: the picture fills the tile, with no
  filename or buttons in the way. Zoom in for fewer, larger tiles or out for more.
- Generates Retina-ready previews away from the main interface and reuses cached results.
  **Settings > Preview quality** chooses High (1024 px, sharp in large tiles) or Standard (512 px).
- Keeps the interface responsive: date lookups, thumbnails, and photo decoding all happen
  in the background, and scans read capture dates in parallel.
- Draws the gallery as a virtual grid: only tiles on screen are drawn and load previews,
  so a day with thousands of items scrolls as smoothly as a day with ten.
- Opens straight to the saved index, and re-checks the library when you return to the app
  after 10 minutes.
- Browses the library while its drive is disconnected, using a preview of every item saved
  in the background.
- Includes a searchable, sortable library of every indexed video.
- Calculates folder-specific Library Insights from the existing SQLite index.
- Opens photos and videos in a full-window viewer with zoom, pan, and in-app video
  playback. Any item can still be opened in its default application.
- Supports system, light, and dark appearance modes.
- Shows times on a 12-hour or 24-hour clock, chosen in Settings.
- Moves an item to the operating system's Trash only after explicit confirmation.
- Preserves the existing app settings and media index.

## Screenshots

The screenshots below were captured from a disposable demo library containing
synthetic artwork, fictional filenames, and fictional dates. They contain no
personal media, real library paths, or embedded metadata. Regenerate them with
`python tools/make_screenshots.py`, which runs the app headless against a fresh demo library.

### Date-based gallery

The day's photos and videos, grouped by year, as a grid of square tiles. Zoom the
tiles larger or smaller, switch between photos and videos, and open any item full-window.

![On This Day gallery of square tiles, showing synthetic demo artwork grouped by year](assets/screenshots/gallery.png)

### Viewer

One item at a time, with zoom and pan, video playback, and an **Info** panel showing
where its date came from, its dimensions, type, size and path.

![The viewer showing a synthetic demo photo with the Info panel open](assets/screenshots/viewer.png)

### Library Insights

Review folder-specific totals, highlights, and the photo-and-video mix over time.

![Library Insights dashboard populated with fictional demo data](assets/screenshots/library-insights.png)

### Video Library

Search and sort indexed videos without leaving the desktop app.

![Video Library populated with fictional filenames and dates](assets/screenshots/video-library.png)

### Settings

The library settings come first: the Video Library, automatic library checks, how large
saved previews are and what they take on disk. Appearance and time format follow.

![The Settings dialog showing appearance, time format, library and preview options](assets/screenshots/settings.png)

## How it works

1. Choose the folder containing your photo and video library.
2. The app recursively scans supported media and stores file details and detected
   capture dates in a local SQLite index. A preview of each item is cached for sharp
   display, at the size chosen in **Settings > Preview quality**; the other size stands
   in while a preview is being made, and is removed by the next scan after that. Previews go by a file's name, size and modification
   time rather than its folder, so a copy of the library on another drive uses the ones
   already saved.
3. The gallery queries that index for media captured on the selected month and day,
   then groups the results from newest to oldest year.
4. Later scans reuse unchanged records, update changed files, and remove index
   entries (and cached thumbnails) for files that are no longer present. If the
   folder is unavailable, such as an unplugged drive, or contains no media at all,
   the scan leaves the existing index untouched. Files in a subfolder that can't be
   read at the moment are kept too. A damaged index file is set aside
   (`photo_index.damaged.sqlite3`) and built again from the library.
5. The library is checked again when you come back to the app after 10 minutes or more,
   or when you choose **Rescan** (the automatic check can be turned off in Settings). Opening
   the app shows the saved index without scanning. If the
   library's drive isn't connected, the gallery keeps the folder and shows the photos again
   as soon as the drive is back.
6. When the app opens and after each scan, a preview of every item is saved in the background, starting with the
   calendar days coming up soonest; the status bar shows the progress. With the previews
   saved, the gallery works while the library's drive is disconnected: it shows every
   indexed item with its saved preview, and the viewer shows the preview, enlarged to fit,
   in place of the original. Opening in another app, moving to the Trash, and playing
   videos wait until the drive is back. A High preview takes about 140 KB per item (roughly
   14 GB for 100,000 items) and a Standard one about 40 KB; turn them off under
   **Settings > Save a preview of every photo and video**, and only items you've scrolled past keep one. Turning them off offers to delete
   the ones already saved.

   **Settings** shows how much space the saved previews take on your disk and, from their
   average size so far, about how much they will take once every item has one:

   > Saved previews: 3.1 GB in 25,964 files
   > About 12.9 GB once all 109,074 items have one.

   **Delete All Previews…** frees that space, after asking first; your photos and videos aren't
   touched. If saving previews is still on, they're saved again in the background.

While a scan or saving previews runs, the status bar shows how far along it is and about
how long is left, and a thin bar under the toolbar fills up. When it finishes, the status bar
says how long it took. A job that took more than a minute also shows a notification
(Notification Center on macOS, a tray message on Windows), and bounces the Dock icon (flashes
the taskbar button on Windows) if you've switched to another app. On macOS the notification
comes from Script Editor, since the app runs as a Python script; allow its notifications in
System Settings > Notifications if they don't appear. A first scan can't know the
total yet, so it shows only a count.

The initial scan can take time for a large library. Subsequent scans are faster
because unchanged files do not need to be analyzed again.

## Requirements

- Python 3.10 or newer
- macOS 11 or later, or Windows 10 or 11 (Windows is supported but has had less testing)
- Read access to the selected media folder
- Permission to modify the selected folder only if using **Move to Trash**

Python dependencies are installed from `requirements.txt`:

- [PySide6](https://doc.qt.io/qtforpython-6/) for the desktop interface and charts
- [Pillow](https://pillow.readthedocs.io/) for image metadata and thumbnails
- [pillow-heif](https://github.com/bigcat88/pillow_heif) for HEIC and HEIF support
- [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) for video metadata
  and thumbnails
- [PyObjC](https://pyobjc.readthedocs.io/) (macOS only) for the **Share…** menu

The app still starts if HEIC/HEIF or FFmpeg support is unavailable, but the related
media formats or video features will be limited.

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/bardakanian/on-this-day-photo-viewer.git
cd on-this-day-photo-viewer
```

### 2. Create and activate a virtual environment

macOS:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Windows (PowerShell):

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
```

### 3. Install dependencies

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

### 4. Launch the app

```bash
python app.py
```

On first launch, choose a folder containing photos and videos. The selected folder,
appearance preference, SQLite index and preview cache are kept in the local app-data
directory described below. The application log (status lines and errors, kept under 5 MB)
is `~/Library/Logs/On This Day.log` on macOS and `on_this_day.log` in that directory on Windows.

### 5. Optional: put it on the Desktop (macOS) or in the Start menu (Windows)

```bash
python tools/make_launcher.py
```

- **macOS:** builds `On This Day.app` and puts it on the Desktop; double-click it there or
  drag it to the Dock. App output goes to `~/.on_this_day_photo_viewer/launcher.log`.
- **Windows:** adds an **On This Day** shortcut to the Start menu. Add `--desktop` for a
  Desktop shortcut too. The shortcut starts the app with `pythonw`, so no console
  window opens.

Either way, the launcher runs `app.py` with the project's `.venv`, so it always starts
your latest code. Re-run the script if you move the project folder.

### 6. Optional: build a standalone app

```bash
python -m pip install -r requirements-dev.txt
python tools/build_app.py
```

This bundles Python, Qt and FFmpeg with PyInstaller into an app that runs without this
project folder: `dist/standalone/On This Day.app` on macOS, or a `dist/standalone/On This Day/`
folder with `On This Day.exe` on Windows, plus a zip to share in `dist/`. On macOS,
`--install` copies it into `/Applications`. Unlike the launcher, it doesn't pick up code
changes until you build again.

Each push to GitHub also builds both apps; download them from the run's **Artifacts** on
the [Actions page](https://github.com/bardakanian/on-this-day-photo-viewer/actions/workflows/ci.yml).
The macOS app is signed ad hoc rather than with an Apple Developer ID, so on another Mac
open it the first time with right-click > **Open** (or System Settings > Privacy & Security >
**Open Anyway**). Windows may show a SmartScreen prompt for the same reason.

## Using the app

### Browse the daily gallery

- Use **Choose Folder** to select or change the active media library.
- The gear at the right end of the toolbar opens **Settings**.
- The library refreshes itself when you return to the app after 10 minutes; use **Rescan**
  to check right away after adding, moving, editing, or removing files. To stop these
  automatic checks, turn off **Settings > Check the library for changes when I return to
  the app**; then only **Rescan** scans the library.
- Use the arrow controls to browse adjacent dates or **Today** to return to the
  current date.
- Use the media filter to show all items, photos only, or videos only.
- Select a tile to open it in the viewer (see below). The picture fills the square tile,
  so a tall or wide photo is cropped here; the viewer shows it whole.
- **Tile size:** **⌘=** and **⌘−** zoom in and out, **⌘0** goes back to the default, and
  ⌘-scrolling or pinching on a trackpad works too. The size is remembered.
- Collapse or expand a year by selecting its heading. While you scroll through a year, its
  heading stays at the top of the gallery, so you can collapse it from there without scrolling back up.
- **Live Photos:** an iPhone Live Photo exported as two files, such as `IMG_4330.HEIC` and
  `IMG_4330.MOV`, shows once, as a photo with a Live Photo badge (a dotted ring) and the
  label **LIVE PHOTO**, rather than as a photo plus a separate 1–3 second video. The files
  are paired when they're in the same folder, share a name, and were taken within 5 seconds
  of each other. The clip isn't counted in the Video Library, the Videos filter or Library
  Insights. Moving a Live Photo to the Trash moves both files.
- Right-click a tile for **Open** and **Move to Trash**. Hovering one shows its filename,
  kind and capture time.

### Search the Video Library

Open **Settings > Video Library…** (or press **⌘⇧V**) to browse every indexed video in the
selected folder. The
table can be searched and sorted by its visible columns. Search matches the filename,
media type, capture timestamp, and containing folder shown in the table. Double-click
a row, or right-click it and choose **Open Video**, to play it in the viewer (or **Show in Finder** to open its folder).

### View photos and videos

Opening an item shows it full-window, with the main toolbar hidden. The top bar shows
the filename and capture date, your position in the list (for example **3 of 12**),
and buttons for **Info**, **⋯** (**Open in Default App** and **Show in Finder**), **Share…**
(macOS: AirDrop, Messages, Mail and more) and **Move to Trash**.

- **Moving between items:** use **←** and **→** (or the arrow buttons), and **Home**
  or **End** for the first or last item. From the gallery, this steps through every
  item for the selected day, across all years, including collapsed ones. From the Video Library, it follows the table's current sort order and
  search results.
- **Going back:** press **Esc** or select **‹ Back**. You return to the page you came
  from, at the same scroll position.

- **Live Photos:** select **◉ LIVE** or press **L** to play the motion; the still comes
  back when it ends. Press **L** or **Space** again to stop early.
- **Details:** select **Info** or press **I** to open a side panel with the capture date
  and where it came from (photo or video metadata, Spotlight, or the file's own dates),
  dimensions, type, file size and full path. Videos also show their duration, frame rate
  and codec. The panel stays open as you step through items; details are read only
  while it is open.

**Photos** open with their EXIF rotation applied, fitted to the window, and whole: the
square crop belongs to the gallery, not the viewer. The saved preview appears at once,
and a screen-sized version replaces it a moment later.

- **Zoom:** hold **⌘** and scroll, pinch on a trackpad, or press **⌘=** and **⌘−**.
  Zoom follows the pointer.
- **Fit or actual size:** double-click the photo, select **100%** / **Fit**, or press **⌘0**.
- **Pan:** drag the photo, or scroll while zoomed in.
- Zooming past screen resolution loads the full-resolution photo without moving the view.
- The previous and next photos are prepared in the background, so stepping through a
  day is quick.

**Videos** start playing when opened.

- **Play or pause:** select ▶ or press **Space**.
- **Seek:** drag the progress bar, click anywhere on it, or press **⇧←** / **⇧→** to
  move 5 seconds.
- **Sound:** use the volume slider, or press **M** to mute.
- If a video can't be played in the app, the viewer says so and offers **Open in
  Default App**.

### Explore Library Insights

Open **Library Insights** from the main toolbar or the **View** menu. The dashboard
uses the current folder's existing SQLite index, so it does not rescan the
filesystem. It includes:

- Total indexed photos, videos, and combined media
- The busiest calendar day across all capture years, including February 29
- The capture year containing the most indexed media
- The most active calendar month across all capture years
- A chronological stacked bar chart of photos and videos by capture year
- Exact photo, video, and total values in chart hover details

Records without the date components required by a statistic are omitted only from
that calculation and still count toward library totals. When counts tie, the
earliest calendar day, year, or month is selected consistently.

### Move media to Trash

Right-click a tile for **Move to Trash**; the viewer has a button and **⌘⌫**. The
app shows the exact filename and requires confirmation before asking the operating
system to move the original file to Trash. In the viewer, playback stops first so the
file can be moved, and the next item is shown afterwards. After a successful move, the matching SQLite record and cached
thumbnail (unless another copy of the file uses it) are removed and the gallery and Library Insights are refreshed.

On a read-only drive, Move to Trash is dimmed and explains why. macOS can read NTFS drives
but can't change them, so to delete files on one, install an NTFS driver, reformat the drive
as APFS or exFAT after copying everything off it, or delete them from Windows.

This action affects the original media file. Confirm that your system Trash and
backups meet your recovery needs before using it.

## Capture-date detection

Each file's capture date comes from the first of these that exists:

1. **Embedded metadata:** for images, the EXIF date taken (falling back to the digitized date, then the
   last-modified date that editors rewrite); for videos, the creation time inside the file (read with FFmpeg).
   Videos from iPhones and many cameras also record the local time where they were made; that
   time is used as is, so a video recorded while travelling stays on the day it was recorded
   there. Otherwise the file's UTC creation time is converted with this computer's time zone.
2. **A date macOS Spotlight found in the file's content** (macOS only). It's ignored when it equals the
   file's own creation time, because then it's just when the file was copied to this disk.
3. **The earlier of the file's creation and modification times.** Copying a file to a
   backup drive resets its creation time but keeps its modification time, so the earlier
   one is closer to when the photo or video was made.

"Zero" and unset-clock dates (January 1, 1970, which shows as December 31, 1969 in US
time zones; January 1, 1980; January 1, 1904; and dates in the future) are never treated
as capture dates; the next source is used instead. After an update to these rules, the
next scan re-reads every file once.

Photos and videos taken on February 29 also show on February 28 in years without a leap day.

Hidden and system files aren't indexed: names starting with `.` (such as macOS `._` files on
external drives, and `.Trashes`), Synology `@eaDir`, and Windows `$RECYCLE.BIN`.

Because metadata can be missing or incorrect, review detected dates before relying
on the index for organizational decisions.

## Supported media

| Category | Formats |
| --- | --- |
| Images | JPG, JPEG, PNG, TIFF, BMP, GIF, WebP, HEIC, HEIF |
| Videos | MOV, MP4, M4V, AVI, MKV, WMV, MPEG, MPG, 3GP |

Animated images use their first readable frame for the cached thumbnail. Video
thumbnail and embedded-date support depend on the bundled FFmpeg capability.
In-app video playback uses Qt Multimedia; a video it can't play can still be opened
in its default application from the viewer.

## Privacy and local data

On This Day performs media processing locally. The application contains no account
sign-in, advertising, telemetry, analytics reporting, cloud synchronization, or
media-upload feature.

Application data is stored under:

```text
~/.on_this_day_photo_viewer/
├── config.json
├── on_this_day.log        (Windows only; macOS: ~/Library/Logs/On This Day.log)
├── photo_index.sqlite3
└── thumbnails/
```

The `thumbnails/` folder holds the saved previews: small JPEG copies of your photos and
video frames. Treat it as private as the photos themselves.

The configuration and SQLite index can contain the absolute path of the selected
library and individual media files. The log can contain operational error details.
Do not publish or commit this app-data directory.

The app normally reads source media to identify dates, create thumbnails, and open
files on request. The only intentional source-file modification is the explicitly
confirmed **Move to Trash** action.

## Keyboard shortcuts

The shortcuts below are shown for macOS. On Windows, use `Ctrl` in place of `⌘`
(for example `Ctrl+O`), and `Shift` in place of `⇧`.

| Action | Shortcut |
| --- | --- |
| Choose media folder | `⌘O` |
| Rescan library | `⌘R` |
| Previous day | `⌘←` |
| Next day | `⌘→` |
| Go to today | `⌘T` |
| Larger / smaller tiles | `⌘=` / `⌘−` |
| Default tile size | `⌘0` |
| Open Video Library | `⌘⇧V` |
| Open Library Insights | `⌘⇧I` |
| Search videos | `⌘F` |
| Open settings | `⌘,` (or the gear at the right of the toolbar) |
| Close window | `⌘W` |

In the viewer:

| Action | Shortcut |
| --- | --- |
| Previous / next item | `←` / `→` |
| First / last item | `Home` / `End` |
| Back to the gallery or Video Library | `Esc` |
| Play or pause a video (closes a photo) | `Space` |
| Skip back / forward 5 seconds | `⇧←` / `⇧→` |
| Mute | `M` |
| Show or hide Info | `I` |
| Play a Live Photo | `L` |
| Zoom in / out | `⌘=` / `⌘−` |
| Fit or actual size | `⌘0` |
| Show in Finder (the file's folder) | `⌘⇧R` |
| Move to Trash | `⌘⌫` |

## Project structure

```text
app.py                    Application entry point
CHANGELOG.md              Version history (the version itself is VERSION in core/constants.py)
onthisday/
├── core/
│   ├── activity_log.py   Application log: status lines and errors, off the UI thread
│   ├── constants.py      App name, VERSION, paths, and file types
│   ├── database.py       SQLite repository and Library Insights queries
│   ├── gallery_layout.py Where the gallery's year headings and square tiles go
│   ├── indexer.py        Recursive, incremental, parallel media indexing
│   ├── live_photos.py    Pairs a Live Photo's still with its motion clip
│   ├── media.py          Metadata detection, previews, and viewer image decoding
│   ├── metadata.py       Details for the viewer's Info panel (dimensions, video codec, …)
│   ├── models.py         Shared immutable data models
│   ├── preview_cache.py  Size of the saved previews, and deleting them
│   ├── progress.py       Time-left estimates for scans and saving previews
│   ├── settings.py       Local configuration persistence
│   ├── thumbnail_warmer.py Saves a preview of every item in the background
│   ├── timeformat.py     12-hour and 24-hour capture times
│   ├── workqueue.py      Background job queues for previews and the viewer
│   └── zoom.py           Zoom and pan arithmetic for the photo viewer
└── ui/
    ├── pages/            Gallery, Video Library, Library Insights, and the viewer
    ├── theme/            Color palettes, typography, metrics, and stylesheets
    ├── notifications.py  "Scan finished" notifications for long background jobs
    ├── share.py          The macOS share menu (AirDrop, Messages, Mail…)
    ├── viewer_images.py  Background photo decoding with neighbour prefetch
    ├── viewer_metadata.py Background reading of Info panel details
    └── widgets/          Gallery grid, photo canvas, video player, Info panel, and shared controls
tools/make_launcher.py    macOS app / Windows Start-menu shortcut that runs this project
tools/make_screenshots.py Regenerates the README screenshots from a synthetic demo library
tools/build_app.py        Standalone macOS app / Windows .exe built with PyInstaller
tests/                    Storage, indexing, date, gallery, viewer, build, and Windows tests
.github/workflows/ci.yml  Tests on macOS and Windows, and standalone builds
requirements-dev.txt      requirements.txt plus PyInstaller
assets/screenshots/       Sanitized documentation screenshots
```

## Development

Run the automated tests from the project root:

```bash
python -m unittest discover -s tests -v
```

The same tests run on macOS and Windows in GitHub Actions for every push and pull request.

Check that the application modules compile:

```bash
python -m compileall -q onthisday app.py
```

For this checkout, the project virtual environment can be used directly:

```bash
.venv/bin/python -m unittest tests.test_core -v
```

## Troubleshooting

- **HEIC or HEIF files are missing:** confirm that `pillow-heif` installed in the
  same environment used to launch the app.
- **Video dates or thumbnails are unavailable:** confirm that `imageio-ffmpeg` is
  installed, then rescan the library.
- **Recently changed media is not visible:** the library refreshes when you return to
  the app after 10 minutes (unless that's turned off in Settings); use **Rescan** to
  refresh it now.
- **"Library drive not connected":** connect the drive or network share that holds the
  library. Meanwhile the gallery shows saved previews; the originals come back when you
  return to the app. **"Library folder unavailable"** means nothing from that day has been
  indexed yet.
- **A detected date looks wrong:** inspect the file's EXIF, embedded video metadata,
  Spotlight metadata, and filesystem timestamps.
- **The app cannot move a file to Trash:** confirm that the file still exists and
  the current user has permission to modify its containing folder. On Windows, files go
  to the Recycle Bin, and a file can't be moved while another program has it open.

## Project status

The app is under active development. Use a backed-up media library, review detected
capture dates, and keep the local app-data directory out of source control.

## Development approach

Developed with AI-assisted tools under human direction, review, testing, and refinement.

## License

This project is available under the [MIT License](https://github.com/bardakanian/on-this-day-photo-viewer?tab=MIT-1-ov-file).
