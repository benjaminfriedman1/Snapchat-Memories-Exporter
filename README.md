# Restore Snapchat Memories for Google Photos

This script takes a Snapchat **My Data** export and writes two folders you can import into Google Photos:

- **`output/without_overlays`** — every photo and video, with dates and locations restored, **no** captions or stickers
- **`output/with_overlays`** — the **same** photos and videos; captions and stickers are burned in when Snapchat provided an overlay file

Both folders contain every memory. Google Photos will use the embedded date and GPS, so items should land on the original day on the timeline and on the map — not the day you uploaded them.

You do **not** need to understand the script. Follow the steps below.

---

## 1. Request your Snapchat data

1. On your phone, open **Snapchat**.
2. Tap your profile, then the gear **Settings**.
3. Scroll to **My Data** (sometimes under **Account actions**).
4. Or on a computer, go to [accounts.snapchat.com](https://accounts.snapchat.com) → **My Data**.
5. Under data to include, turn on at least:
   - **Memories**
   - **JSON files**
6. Submit the request.

Snapchat emails you when the export is ready. That can take **hours or a couple of days**. Check spam.

The email will have download links. There is often **more than one zip**:

- one `mydata~...` zip with HTML/JSON
- one or more **Memories** zips with the actual photos and videos

Download **every** zip they send.

---

## 2. Unzip everything into one folder

Create a folder, for example `snapchat-export`, and unzip **all** of the zips into it. Subfolders are fine. Typical pieces:

- `mydata~.../json/memories_history.json` (or similar)
- one or more `memories` folders full of `YYYY-MM-DD_....-main.jpg` / `.mp4` files

Copy these three files into that same folder:

- `restore_snapchat_memories.py`
- `requirements.txt`
- this `README.md`

---

## 3. Install Python

You need **Python 3.10 or newer**.

### Mac

1. Install from [python.org/downloads](https://www.python.org/downloads/) (or `brew install python` if you use Homebrew).
2. Open **Terminal**.
3. Check:

```bash
python3 --version
```

### Windows

1. Install from [python.org/downloads](https://www.python.org/downloads/).
2. On the installer, check **Add python.exe to PATH**.
3. Open **Command Prompt** or **PowerShell**.
4. Check:

```bat
python --version
```

---

## 4. Install ExifTool and FFmpeg

The script uses these to write dates/GPS and to burn overlays onto videos.

### Mac (Homebrew)

If you do not have Homebrew, install it from [brew.sh](https://brew.sh), then:

```bash
brew install exiftool ffmpeg
```

### Windows

- **ExifTool:** download the Windows package from [exiftool.org](https://exiftool.org), unzip it, and rename `exiftool(-k).exe` to `exiftool.exe`. Put that folder on your PATH, or copy `exiftool.exe` into the export folder.
- **FFmpeg:** download a Windows build from [ffmpeg.org](https://ffmpeg.org/download.html) (or [gyan.dev](https://www.gyan.dev/ffmpeg/builds/)), unzip it, and add the `bin` folder to PATH.

Confirm:

```bash
exiftool -ver
ffmpeg -version
```

---

## 5. Install Python packages

In Terminal / Command Prompt, `cd` into the folder that contains the unzipped export **and** `restore_snapchat_memories.py`.

Mac:

```bash
cd /path/to/snapchat-export
python3 -m pip install -r requirements.txt
```

Windows:

```bat
cd C:\path\to\snapchat-export
python -m pip install -r requirements.txt
```

---

## 6. Run the script

Mac:

```bash
python3 restore_snapchat_memories.py
```

Windows:

```bat
python restore_snapchat_memories.py
```

It recursively searches the current folder (and all subfolders) for Snapchat JSON metadata and `*-main.jpg` / `*-main.mp4` files. A previous `output` folder is ignored so it will not re-import its own results.

Optional:

```bash
python3 restore_snapchat_memories.py --dry-run
python3 restore_snapchat_memories.py --input "/path/to/export" --output "/path/to/output"
```

Large libraries (especially videos with overlays) can take a while.

When it finishes you will have:

```
output/without_overlays/
output/with_overlays/
output/match_report.json
```

`match_report.json` lists how many files matched and any leftovers (for example Memories listed in JSON whose video file was never in the zip).

---

## 7. Import into Google Photos

1. Pick **one** folder to upload:
   - captions/stickers: `output/with_overlays`
   - clean snaps: `output/without_overlays`
2. Do **not** upload both into the same Google Photos library or you will get duplicates.
3. Use the **Google Photos website** or the **desktop uploader**. Avoid phone “Backup & sync” if you can — it sometimes re-encodes videos and drops GPS.
4. After upload, check a few items: the date should be the original Snapchat day, and locations should show on the map.

---

## Troubleshooting

**`No Snapchat Memories JSON found`**  
You probably did not select **JSON files** when requesting My Data, or you did not unzip the `mydata` zip. Request the export again with JSON enabled.

**`No Memories media files found`**  
Unzip every Memories zip from the email. Files are named like `2019-07-04_....-main.jpg`.

**`exiftool` / `ffmpeg` not found**  
Install them (step 4) and open a **new** terminal window so PATH updates.

**`Missing Python packages`**  
Run `python3 -m pip install -r requirements.txt` again (use `python` on Windows).

**Some videos are missing**  
Snapchat sometimes lists a Memory in JSON but does not include the `.mp4`. Those are skipped and recorded in `match_report.json`.

**Times look a few hours off**  
Dates are converted from UTC to the timezone of the GPS point. If Snapchat stored `0,0` for location, the script falls back to your computer’s timezone.
