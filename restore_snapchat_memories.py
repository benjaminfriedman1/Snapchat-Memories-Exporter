#!/usr/bin/env python3
"""Restore Snapchat Memories dates, GPS, and overlays for Google Photos.

Searches the current folder (and subfolders) for Snapchat export JSON and media.
Writes two folders:

  output/without_overlays  — every photo/video, no captions/stickers
  output/with_overlays     — every photo/video; captions/stickers burned in when
                             an overlay file exists, otherwise the same as without
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

SKIP_DIR_NAMES = {
    ".git",
    ".svn",
    ".hg",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".cursor",
    "node_modules",
    "output",
}

FILENAME_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})_(?P<uuid>[0-9a-fA-F-]{36})-(?P<role>main|overlay)\.(?P<ext>\w+)$"
)
UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
JSON_DATE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})(?:\s*UTC)?$"
)
LOC_RE = re.compile(r"(-?\d+\.?\d*)\s*,\s*(-?\d+\.?\d*)")

EXT_TO_TYPE = {
    "jpg": "Image",
    "jpeg": "Image",
    "png": "Image",
    "webp": "Image",
    "mp4": "Video",
    "mov": "Video",
}


def which_tool(*names: str) -> str:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for extra in (
        "/opt/homebrew/bin",
        "/usr/local/bin",
        r"C:\Program Files\exiftool",
        r"C:\ffmpeg\bin",
    ):
        for name in names:
            candidate = Path(extra) / name
            if candidate.exists():
                return str(candidate)
    return ""


EXIFTOOL = which_tool("exiftool", "exiftool.exe")
FFMPEG = which_tool("ffmpeg", "ffmpeg.exe")
FFPROBE = which_tool("ffprobe", "ffprobe.exe")


@dataclass
class MediaFile:
    path: Path
    date: str
    uuid: str
    ext: str
    media_type: str
    mtime: datetime
    overlay_path: Path | None = None


@dataclass
class JsonRecord:
    index: int
    date_utc: datetime
    date_str: str
    media_type: str
    lat: float | None
    lon: float | None
    raw_location: str
    uuid: str | None = None
    source_json: str = ""


@dataclass
class Match:
    record: JsonRecord | None
    media: MediaFile
    local_dt: datetime
    tz_name: str
    offset: str
    has_gps: bool


@dataclass
class Report:
    json_files: list[str] = field(default_factory=list)
    json_records: int = 0
    main_files: int = 0
    matched: int = 0
    unmatched_json: int = 0
    files_without_json: int = 0
    overlay_only: list[str] = field(default_factory=list)
    with_overlay_burned: int = 0
    written_without: int = 0
    written_with: int = 0
    errors: list = field(default_factory=list)


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def require_python_deps() -> None:
    missing = []
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        missing.append("pillow")
    try:
        from timezonefinder import TimezoneFinder  # noqa: F401
    except ImportError:
        missing.append("timezonefinder")
    try:
        import tzdata  # noqa: F401
    except ImportError:
        missing.append("tzdata")
    if missing:
        die(
            "Missing Python packages: "
            + ", ".join(missing)
            + "\nInstall with:  pip install -r requirements.txt"
        )


def require_tools() -> None:
    missing = []
    if not EXIFTOOL or not Path(EXIFTOOL).exists():
        missing.append("exiftool")
    if not FFMPEG or not Path(FFMPEG).exists():
        missing.append("ffmpeg")
    if missing:
        die(
            "Missing programs: "
            + ", ".join(missing)
            + "\nSee README.md for install steps (Homebrew on Mac, or download on Windows)."
        )


def system_tz_name() -> str:
    try:
        tz = datetime.now().astimezone().tzinfo
        key = getattr(tz, "key", None)
        if key:
            return key
    except Exception:
        pass
    return "UTC"


def parse_location(raw: str) -> tuple[float | None, float | None]:
    match = LOC_RE.search(raw or "")
    if not match:
        return None, None
    lat, lon = float(match.group(1)), float(match.group(2))
    if lat == 0.0 and lon == 0.0:
        return None, None
    return lat, lon


def extract_uuid(*texts: str) -> str | None:
    for text in texts:
        if not text:
            continue
        mid = re.search(r"[?&]mid=([^&]+)", text, re.I)
        if mid:
            value = mid.group(1)
            found = UUID_RE.search(value) or UUID_RE.search(text)
            if found:
                return found.group(0).lower()
        found = UUID_RE.search(text)
        if found:
            return found.group(0).lower()
    return None


def parse_json_date(raw: str) -> datetime | None:
    text = (raw or "").strip()
    parsed = JSON_DATE_RE.match(text)
    if not parsed:
        return None
    stamp = parsed.group(1).replace("T", " ")
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def looks_like_saved_media(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    return "Date" in item and "Media Type" in item


def records_from_json_data(data: object, source: Path) -> list[JsonRecord]:
    items: list[object] = []
    if isinstance(data, dict) and isinstance(data.get("Saved Media"), list):
        items = data["Saved Media"]
    elif isinstance(data, list) and data and looks_like_saved_media(data[0]):
        items = data
    records: list[JsonRecord] = []
    for i, item in enumerate(items):
        if not looks_like_saved_media(item):
            continue
        utc_dt = parse_json_date(str(item.get("Date") or ""))
        if utc_dt is None:
            continue
        lat, lon = parse_location(str(item.get("Location") or ""))
        uuid = extract_uuid(
            str(item.get("Download Link") or ""),
            str(item.get("Media Download Url") or ""),
        )
        records.append(
            JsonRecord(
                index=i,
                date_utc=utc_dt,
                date_str=str(item.get("Date") or ""),
                media_type=str(item.get("Media Type") or ""),
                lat=lat,
                lon=lon,
                raw_location=str(item.get("Location") or ""),
                uuid=uuid,
                source_json=str(source),
            )
        )
    return records


def should_skip_dir(path: Path, output_root: Path) -> bool:
    if path.name in SKIP_DIR_NAMES:
        return True
    try:
        path.resolve().relative_to(output_root.resolve())
        return True
    except ValueError:
        return False


def iter_files(root: Path, output_root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        dirnames[:] = [
            name
            for name in dirnames
            if not should_skip_dir(current / name, output_root)
        ]
        for name in filenames:
            yield current / name


def find_json_records(root: Path, output_root: Path) -> tuple[list[JsonRecord], list[str]]:
    records: list[JsonRecord] = []
    json_files: list[str] = []
    seen_files: set[tuple] = set()
    for path in iter_files(root, output_root):
        if path.suffix.lower() != ".json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        found = records_from_json_data(data, path)
        if not found:
            continue
        signature = tuple(
            (rec.date_str, rec.media_type, rec.raw_location, rec.uuid) for rec in found
        )
        if signature in seen_files:
            continue
        seen_files.add(signature)
        json_files.append(str(path))
        for rec in found:
            rec.index = len(records)
            records.append(rec)
    return records, json_files


def index_media(root: Path, output_root: Path) -> tuple[list[MediaFile], list[str]]:
    by_key: dict[tuple[str, str], dict[str, Path]] = defaultdict(dict)
    metas: dict[tuple[str, str], tuple[str, str]] = {}
    overlay_only: list[str] = []

    for path in iter_files(root, output_root):
        match = FILENAME_RE.match(path.name)
        if not match:
            continue
        uuid = match.group("uuid").lower()
        role = match.group("role")
        key = (str(path.parent.resolve()), uuid)
        by_key[key][role] = path
        if role == "main":
            metas[key] = (match.group("date"), match.group("ext").lower())

    files: list[MediaFile] = []
    for key, roles in by_key.items():
        main = roles.get("main")
        overlay = roles.get("overlay")
        if main is None:
            if overlay is not None:
                overlay_only.append(str(overlay))
            continue
        date, ext = metas[key]
        media_type = EXT_TO_TYPE.get(ext)
        if media_type is None:
            continue
        mtime = datetime.fromtimestamp(main.stat().st_mtime).replace(microsecond=0)
        files.append(
            MediaFile(
                path=main,
                date=date,
                uuid=key[1],
                ext=ext,
                media_type=media_type,
                mtime=mtime,
                overlay_path=overlay,
            )
        )
    return files, overlay_only


def build_match(rec: JsonRecord | None, media: MediaFile, tf, fallback_tz: str) -> Match:
    tz_name = fallback_tz
    has_gps = bool(rec and rec.lat is not None and rec.lon is not None)
    if has_gps and rec is not None:
        found = tf.timezone_at(lng=rec.lon, lat=rec.lat)
        if found:
            tz_name = found
    if rec is not None:
        local_dt = rec.date_utc.astimezone(ZoneInfo(tz_name))
    else:
        local_dt = media.mtime.replace(tzinfo=ZoneInfo(tz_name))
    offset_raw = local_dt.strftime("%z")
    offset = f"{offset_raw[:3]}:{offset_raw[3:]}" if offset_raw else "+00:00"
    return Match(
        record=rec,
        media=media,
        local_dt=local_dt,
        tz_name=tz_name,
        offset=offset,
        has_gps=has_gps,
    )


def match_records(
    records: list[JsonRecord], files: list[MediaFile], fallback_tz: str
) -> tuple[list[Match], list[JsonRecord], list[MediaFile]]:
    from timezonefinder import TimezoneFinder

    tf = TimezoneFinder()
    matches: list[Match] = []
    remaining_files = list(files)
    remaining_recs = list(records)

    files_by_uuid: dict[str, list[MediaFile]] = defaultdict(list)
    for media in remaining_files:
        files_by_uuid[media.uuid].append(media)

    still_recs: list[JsonRecord] = []
    used: set[int] = set()
    for rec in remaining_recs:
        if not rec.uuid:
            still_recs.append(rec)
            continue
        candidates = [
            m for m in files_by_uuid.get(rec.uuid, []) if id(m) not in used
        ]
        if not candidates:
            still_recs.append(rec)
            continue
        media = min(
            candidates,
            key=lambda m: abs(
                (m.mtime - rec.date_utc.replace(tzinfo=None)).total_seconds()
            ),
        )
        used.add(id(media))
        matches.append(build_match(rec, media, tf, fallback_tz))
    remaining_recs = still_recs
    remaining_files = [m for m in remaining_files if id(m) not in used]

    json_buckets: dict[tuple[str, str], list[JsonRecord]] = defaultdict(list)
    file_buckets: dict[tuple[str, str], list[MediaFile]] = defaultdict(list)
    for rec in remaining_recs:
        json_buckets[(rec.date_utc.strftime("%Y-%m-%d"), rec.media_type)].append(rec)
    for media in remaining_files:
        file_buckets[(media.date, media.media_type)].append(media)

    leftover_recs: list[JsonRecord] = []
    leftover_files: list[MediaFile] = []
    all_keys = set(json_buckets) | set(file_buckets)
    for key in sorted(all_keys):
        recs = sorted(json_buckets.get(key, []), key=lambda r: (r.date_utc, r.index))
        media_list = sorted(
            file_buckets.get(key, []), key=lambda m: (m.mtime, m.path.name)
        )
        if len(recs) == len(media_list) and recs:
            paired = list(zip(recs, media_list))
        elif recs and media_list:
            leftover: list[JsonRecord] = []
            rest = list(media_list)
            paired = []
            for rec in recs:
                if not rest:
                    leftover.append(rec)
                    continue
                naive_utc = rec.date_utc.replace(tzinfo=None)
                best_i = min(
                    range(len(rest)),
                    key=lambda i: abs((rest[i].mtime - naive_utc).total_seconds()),
                )
                paired.append((rec, rest.pop(best_i)))
            leftover_recs.extend(leftover)
            leftover_files.extend(rest)
            for rec, media in paired:
                matches.append(build_match(rec, media, tf, fallback_tz))
            continue
        else:
            leftover_recs.extend(recs)
            leftover_files.extend(media_list)
            continue
        for rec, media in paired:
            matches.append(build_match(rec, media, tf, fallback_tz))

    for media in leftover_files:
        matches.append(build_match(None, media, tf, fallback_tz))

    return matches, leftover_recs, leftover_files


def unique_name(stem: str, ext: str, used: set[str]) -> str:
    n = 0
    while True:
        extra = f"_{n}" if n else ""
        name = f"{stem}{extra}.{ext}"
        if name not in used:
            used.add(name)
            return name
        n += 1


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=False, capture_output=True, text=True)


def apply_overlay_image(base_path: Path, overlay_path: Path, output_path: Path) -> None:
    from PIL import Image

    with Image.open(base_path) as base_im, Image.open(overlay_path) as overlay_im:
        base = base_im.convert("RGBA")
        overlay = overlay_im.convert("RGBA")
        if overlay.size != base.size:
            overlay = overlay.resize(base.size, Image.Resampling.LANCZOS)
        composited = Image.alpha_composite(base, overlay)
        rgb = composited.convert("RGB")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        rgb.save(output_path, "JPEG", quality=95, optimize=True)


def apply_overlay_video(base_path: Path, overlay_path: Path, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    filter_complex = (
        "[1:v]format=rgba[ovr_in];"
        "[ovr_in][0:v]scale2ref=w=iw:h=ih[ovr][base];"
        "[base][ovr]overlay=0:0:format=auto,format=yuv420p[vout]"
    )
    cmd = [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(base_path),
        "-i",
        str(overlay_path),
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-crf",
        "18",
        "-preset",
        "fast",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    result = run(cmd)
    if result.returncode != 0 or not output_path.exists():
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "ffmpeg failed")


def write_metadata(path: Path, match: Match) -> None:
    local = match.local_dt.strftime("%Y:%m:%d %H:%M:%S")
    file_modify = f"{local}{match.offset}"
    is_video = match.media.media_type == "Video"
    cmd = [
        EXIFTOOL,
        "-overwrite_original",
        "-q",
        "-m",
        f"-DateTimeOriginal={local}",
        f"-CreateDate={local}",
        f"-ModifyDate={local}",
        f"-OffsetTimeOriginal={match.offset}",
        f"-OffsetTimeDigitized={match.offset}",
        f"-OffsetTime={match.offset}",
        f"-FileModifyDate={file_modify}",
    ]
    if is_video:
        cmd.extend(
            [
                f"-MediaCreateDate={local}",
                f"-MediaModifyDate={local}",
                f"-TrackCreateDate={local}",
                f"-TrackModifyDate={local}",
                f"-QuickTime:CreateDate={local}",
                f"-QuickTime:ModifyDate={local}",
                f"-Keys:CreationDate={local}{match.offset}",
            ]
        )
    if match.has_gps and match.record is not None:
        lat, lon = match.record.lat, match.record.lon
        assert lat is not None and lon is not None
        lat_ref = "N" if lat >= 0 else "S"
        lon_ref = "E" if lon >= 0 else "W"
        utc = match.record.date_utc
        cmd.extend(
            [
                f"-GPSLatitude={abs(lat)}",
                f"-GPSLatitudeRef={lat_ref}",
                f"-GPSLongitude={abs(lon)}",
                f"-GPSLongitudeRef={lon_ref}",
                f"-GPSDateStamp={utc.strftime('%Y:%m:%d')}",
                f"-GPSTimeStamp={utc.strftime('%H:%M:%S')}",
            ]
        )
        if is_video:
            coords = f"{lat}, {lon}"
            cmd.extend(
                [
                    f"-Keys:GPSCoordinates={coords}",
                    f"-UserData:GPSCoordinates={coords}",
                ]
            )
    cmd.append(str(path))
    result = run(cmd)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "exiftool failed")
    ts = match.local_dt.timestamp()
    os.utime(path, (ts, ts))


def process_match(
    match: Match,
    without_dir: Path,
    with_dir: Path,
    used_names: set[str],
    report: Report,
) -> tuple[Match, Path] | None:
    ext = "jpg" if match.media.media_type == "Image" else match.media.ext
    stem = match.local_dt.strftime("%Y-%m-%d_%H-%M-%S")
    name = unique_name(stem, ext, used_names)
    without_path = without_dir / name
    with_path = with_dir / name
    without_dir.mkdir(parents=True, exist_ok=True)
    with_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(match.media.path, without_path)
    write_metadata(without_path, match)
    report.written_without += 1

    if match.media.overlay_path is None:
        shutil.copy2(without_path, with_path)
        os.utime(with_path, (match.local_dt.timestamp(), match.local_dt.timestamp()))
        report.written_with += 1
        return None

    if match.media.media_type == "Video":
        return match, with_path

    try:
        apply_overlay_image(match.media.path, match.media.overlay_path, with_path)
        write_metadata(with_path, match)
        report.written_with += 1
        report.with_overlay_burned += 1
    except Exception as exc:
        shutil.copy2(without_path, with_path)
        os.utime(with_path, (match.local_dt.timestamp(), match.local_dt.timestamp()))
        report.written_with += 1
        report.errors.append(
            {
                "file": str(match.media.path),
                "overlay": str(match.media.overlay_path),
                "error": str(exc),
            }
        )
        print(f"  overlay failed, copied plain: {exc}")
    return None


def process_video_overlay(match: Match, with_path: Path) -> None:
    if match.media.overlay_path is None:
        raise RuntimeError("missing overlay path")
    apply_overlay_video(match.media.path, match.media.overlay_path, with_path)
    write_metadata(with_path, match)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Restore Snapchat Memories dates, GPS, and overlays."
    )
    parser.add_argument(
        "--input",
        default=".",
        help="Folder to search recursively (default: current directory)",
    )
    parser.add_argument(
        "--output",
        default="output",
        help="Where to write with_overlays and without_overlays (default: ./output)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Scan and match only")
    parser.add_argument("--limit", type=int, default=0, help="Process at most N files")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    require_python_deps()
    require_tools()

    root = Path(args.input).expanduser().resolve()
    output_root = Path(args.output).expanduser().resolve()
    without_dir = output_root / "without_overlays"
    with_dir = output_root / "with_overlays"
    report_path = output_root / "match_report.json"

    if not root.is_dir():
        die(f"input folder not found: {root}")

    print(f"Searching {root} ...")
    records, json_files = find_json_records(root, output_root)
    files, overlay_only = index_media(root, output_root)
    if not json_files:
        die(
            "No Snapchat Memories JSON found.\n"
            "Unzip your My Data export here, including the JSON files option."
        )
    if not files:
        die(
            "No Memories media files found (*-main.jpg / *-main.mp4).\n"
            "Unzip every Memories zip Snapchat emailed you into this folder."
        )

    fallback_tz = system_tz_name()
    matches, unmatched_json, files_without_json = match_records(
        records, files, fallback_tz
    )
    report = Report(
        json_files=json_files,
        json_records=len(records),
        main_files=len(files),
        matched=sum(1 for m in matches if m.record is not None),
        unmatched_json=len(unmatched_json),
        files_without_json=len(files_without_json),
        overlay_only=overlay_only,
    )
    print(f"JSON files: {len(json_files)}")
    for path in json_files:
        print(f"  {path}")
    print(
        f"records={len(records)} media={len(files)} matched={report.matched} "
        f"json_only={len(unmatched_json)} media_only={len(files_without_json)} "
        f"overlay_only={len(overlay_only)}"
    )

    if args.dry_run:
        output_root.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
        print(f"wrote {report_path}")
        return

    without_dir.mkdir(parents=True, exist_ok=True)
    with_dir.mkdir(parents=True, exist_ok=True)
    used_names: set[str] = set()
    to_process = matches[: args.limit] if args.limit else matches
    video_jobs: list[tuple[Match, Path]] = []
    total = len(to_process)

    for i, match in enumerate(to_process, start=1):
        kind = "overlay" if match.media.overlay_path else "plain"
        print(f"[{i}/{total}] {kind} {match.media.path.name}")
        try:
            job = process_match(match, without_dir, with_dir, used_names, report)
            if job:
                video_jobs.append(job)
        except Exception as exc:
            report.errors.append({"file": str(match.media.path), "error": str(exc)})
            print(f"  FAILED: {exc}")

    if video_jobs:
        workers = min(3, len(video_jobs))
        print(f"encoding {len(video_jobs)} overlay videos with {workers} workers")
        lock = Lock()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(process_video_overlay, match, path): (match, path)
                for match, path in video_jobs
            }
            done = 0
            for future in as_completed(futures):
                match, path = futures[future]
                done += 1
                try:
                    future.result()
                    with lock:
                        report.written_with += 1
                        report.with_overlay_burned += 1
                    print(f"  video [{done}/{len(video_jobs)}] {path.name}")
                except Exception as exc:
                    without_twin = without_dir / path.name
                    if without_twin.exists():
                        shutil.copy2(without_twin, path)
                    with lock:
                        report.written_with += 1
                        report.errors.append(
                            {
                                "file": str(match.media.path),
                                "overlay": str(match.media.overlay_path),
                                "error": str(exc),
                            }
                        )
                    print(f"  video overlay failed, copied plain: {match.media.path.name}")

    report_path.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    print(
        f"done without={report.written_without} with={report.written_with} "
        f"overlays_burned={report.with_overlay_burned} errors={len(report.errors)}"
    )
    print(f"  {without_dir}")
    print(f"  {with_dir}")


if __name__ == "__main__":
    main()
