"""
compact.py - shrink old months of the PC-side archive to a fixed monthly budget.

Called as `blink_backup.py compact`. Dry run unless --confirm.

For every month whose last day is older than --keep-days (default 60):

  1. One silent timelapse per camera: one frame from every clip, 720p HEVC.
     -> <month>/timelapse_<Camera>.mp4
  2. Keep, re-encoded to silent 720p HEVC in place (same file name):
       a. the first clip of each "event" (no clip from that camera in the
          previous --event-gap seconds), for every camera;
       b. any clip within --door-window seconds of a door-camera clip.
  3. Delete every other clip.
  4. Write <month>/compact_manifest.json listing every original clip (time,
     camera, bytes, action) so heatmaps and history still have the full record.

A month is capped at --month-cap-mb. If the timelapses plus kept clips would go
over, the door-window-only clips are dropped first, then the event starts are
thinned evenly.

Never touched: the newest --keep-days, archive\\keep\\ (anything you put there),
and any file that isn't a clip named HH-MM-SS_Camera_id.mp4 inside a day folder.

Crash safety: everything is encoded into <month>/_compact_tmp/ and verified with
ffprobe first. Then the manifest is written with status "applying", state.json
is updated, and only then are originals replaced/deleted. A re-run finishes an
interrupted "applying" month from its manifest.
"""

from __future__ import annotations

import bisect
import concurrent.futures as cf
import datetime as dt
import json
import os
import random
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

CLIP_RE = re.compile(r"^(\d{2})-(\d{2})-(\d{2})_(.+)_(\d+)\.mp4$", re.IGNORECASE)
MONTH_RE = re.compile(r"^\d{2}-\d{2}$")
DAY_RE = re.compile(r"^\d{2}-\d{2}-\d{2}$")
MANIFEST = "compact_manifest.json"
TMP = "_compact_tmp"

# Cameras whose motion means "someone at the door", comma-separated names as they
# appear in clip file names. Empty means no door logic (only event starts are kept).
DEFAULT_DOOR_CAMERAS = [
    c.strip() for c in os.environ.get("BLINK_DOOR_CAMERAS", "").split(",") if c.strip()
]

# Estimates used by the dry run until it has sampled real encodes.
TIMELAPSE_BYTES_PER_FRAME = 8_000
MIN_CLIPS_FOR_TIMELAPSE = 20

# GPU (NVENC) is ~5x faster than libx265 at about the same size on these clips
# (measured: 18% vs 15-16% of the original). libx265 is the fallback.
NVENC_ARGS = [
    "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
    "-i", "{src}",
    "-an",
    "-vf", "scale_cuda=w=-2:h='min(720,ih)'",
    "-c:v", "hevc_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "37", "-b:v", "0",
    "-spatial-aq", "1", "-temporal-aq", "1",
    "-tag:v", "hvc1",
]
X265_ARGS = [
    "-i", "{src}",
    "-an",
    "-vf", "scale=-2:'min(720,ih)'",
    "-c:v", "libx265", "-crf", "30", "-preset", "faster",
    "-tag:v", "hvc1",
    "-x265-params", "log-level=error",
]
USE_NVENC: bool | None = None  # decided on first encode


@dataclass
class Clip:
    path: Path
    rel: str          # relative to archive root, posix
    camera: str
    when: dt.datetime  # local, naive
    size: int
    event_start: bool = False
    near_door: bool = False
    keep: bool = False
    est: float = 0.0   # estimated or real size after re-encode

    @property
    def priority(self) -> int:
        # lower = more important
        return 0 if self.event_start else 1


@dataclass
class Month:
    name: str
    path: Path
    clips: list[Clip] = field(default_factory=list)


def ffprobe_duration(path: Path) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        return float(out)
    except (ValueError, subprocess.SubprocessError, OSError):
        return 0.0


def encode_clip(src: Path, dst: Path) -> int:
    """Re-encode one clip; returns output bytes, or 0 on failure."""
    global USE_NVENC
    dst.parent.mkdir(parents=True, exist_ok=True)
    attempts = [NVENC_ARGS, X265_ARGS] if USE_NVENC is not False else [X265_ARGS]
    for template in attempts:
        cmd = ["ffmpeg", "-v", "error", "-y"]
        cmd += [str(src) if a == "{src}" else a for a in template]
        subprocess.run(cmd + [str(dst)], capture_output=True, text=True)
        # Blink clips often have a corrupt tail; ffmpeg logs decode errors but the
        # output is fine. Judge by the result, not the return code.
        if dst.exists() and dst.stat().st_size > 0 and ffprobe_duration(dst) > 0:
            if USE_NVENC is None:
                USE_NVENC = template is NVENC_ARGS
            return dst.stat().st_size
        dst.unlink(missing_ok=True)
        if template is NVENC_ARGS and USE_NVENC is None:
            USE_NVENC = False  # no usable GPU encoder; stop trying it
    return 0


def build_timelapse(clips: list[Clip], dst: Path, fps: int = 24) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    listing = dst.with_suffix(".txt")
    with listing.open("w", encoding="utf-8") as f:
        for c in clips:
            p = c.path.resolve().as_posix().replace("'", "'\\''")
            f.write(f"file '{p}'\noutpoint 0.04\n")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
         "-an", "-vf", f"scale=-2:'min(720,ih)',fps={fps}",
         "-c:v", "libx265", "-crf", "30", "-preset", "medium", "-tag:v", "hvc1",
         "-x265-params", "log-level=error", str(dst)],
        capture_output=True, text=True,
    )
    listing.unlink(missing_ok=True)
    if dst.exists() and dst.stat().st_size > 0 and ffprobe_duration(dst) > 0:
        return dst.stat().st_size
    dst.unlink(missing_ok=True)
    return 0


# --------------------------------------------------------------------------
# scanning and selection
# --------------------------------------------------------------------------
def month_end(name: str) -> dt.date:
    y, m = 2000 + int(name[:2]), int(name[3:5])
    nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
    return nxt - dt.timedelta(days=1)


def scan_month(root: Path, name: str) -> Month:
    month = Month(name, root / name)
    for day in sorted(month.path.iterdir()):
        if not day.is_dir() or not DAY_RE.match(day.name):
            continue
        yy, mm, dd = (int(x) for x in day.name.split("-"))
        for f in day.iterdir():
            m = CLIP_RE.match(f.name)
            if not m or not f.is_file():
                continue
            when = dt.datetime(2000 + yy, mm, dd, int(m[1]), int(m[2]), int(m[3]))
            month.clips.append(Clip(
                path=f, rel=f.relative_to(root).as_posix(), camera=m[4],
                when=when, size=f.stat().st_size,
            ))
    month.clips.sort(key=lambda c: (c.when, c.camera))
    return month


def select(month: Month, door_cameras: set[str], event_gap: int, door_window: int) -> None:
    by_cam: dict[str, list[Clip]] = {}
    for c in month.clips:
        by_cam.setdefault(c.camera, []).append(c)
    for clips in by_cam.values():
        last = None
        for c in clips:
            c.event_start = last is None or (c.when - last).total_seconds() > event_gap
            last = c.when
        if len(clips) < MIN_CLIPS_FOR_TIMELAPSE:
            for c in clips:  # too few for a timelapse; they're tiny, keep them
                c.event_start = True
    door_times = sorted(c.when.timestamp() for c in month.clips if c.camera in door_cameras)
    for c in month.clips:
        if c.camera in door_cameras:
            continue
        t = c.when.timestamp()
        i = bisect.bisect_left(door_times, t)
        c.near_door = (
            (i < len(door_times) and door_times[i] - t <= door_window)
            or (i > 0 and t - door_times[i - 1] <= door_window)
        )
    for c in month.clips:
        c.keep = c.event_start or c.near_door


def apply_cap(month: Month, timelapse_bytes: int, cap: int) -> int:
    """Drop kept clips (lowest priority first, evenly thinned) until under cap.
    Returns how many were dropped."""
    kept = [c for c in month.clips if c.keep]
    total = timelapse_bytes + sum(c.est for c in kept)
    if total <= cap:
        return 0
    dropped = 0
    for prio in (1, 0):
        group = [c for c in kept if c.priority == prio and c.keep]
        # Thin evenly in time: repeatedly drop every other clip of the group.
        while group and total > cap:
            victims = group[1::2] if len(group) > 1 else group
            for c in victims:
                if total <= cap:
                    break
                c.keep = False
                total -= c.est
                dropped += 1
            group = [c for c in group if c.keep]
    return dropped


def timelapse_groups(month: Month) -> dict[str, list[Clip]]:
    groups: dict[str, list[Clip]] = {}
    for c in month.clips:
        groups.setdefault(c.camera, []).append(c)
    return {cam: cs for cam, cs in groups.items() if len(cs) >= MIN_CLIPS_FOR_TIMELAPSE}


def calibrate(months: list[Month], per_camera: int = 6) -> dict[str, float]:
    """Encode a few real clips per camera to estimate the size ratio."""
    pool: dict[str, list[Clip]] = {}
    for m in months:
        for c in m.clips:
            pool.setdefault(c.camera, []).append(c)
    ratios = {}
    tmp = Path(os.environ.get("TEMP", ".")) / "blink_compact_calibrate"
    tmp.mkdir(exist_ok=True)
    rng = random.Random(1)
    for cam, clips in pool.items():
        sample = rng.sample(clips, min(per_camera, len(clips)))
        src = sum(c.size for c in sample)
        out = sum(encode_clip(c.path, tmp / f"{cam}_{i}.mp4") for i, c in enumerate(sample))
        ratios[cam] = out / src if src and out else 0.25
    shutil.rmtree(tmp, ignore_errors=True)
    return ratios


# --------------------------------------------------------------------------
# state.json bookkeeping (so `backup` never re-downloads a compacted clip)
# --------------------------------------------------------------------------
def mark_state(state_path: Path, actions: dict[str, str], load_json, save_json_atomic) -> int:
    state = load_json(state_path, {}) or {}
    clips = state.get("clips", {})
    marked = 0
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    for record in clips.values():
        action = actions.get(record.get("file") or "")
        if action and record.get("compacted") != action:
            record["compacted"] = action
            record["compacted_at"] = now
            marked += 1
    if marked:
        save_json_atomic(state_path, state)
    return marked


# --------------------------------------------------------------------------
# apply
# --------------------------------------------------------------------------
def apply_from_manifest(month_path: Path) -> tuple[int, int]:
    """Idempotent: replace kept originals with their re-encodes, delete the rest."""
    manifest = json.loads((month_path / MANIFEST).read_text(encoding="utf-8"))
    root = month_path.parent
    tmp = month_path / TMP
    freed = 0
    deleted = 0
    for entry in manifest["clips"]:
        orig = root / entry["file"]
        if entry["action"] == "reencoded":
            new = tmp / entry["file"]
            if new.exists():
                before = orig.stat().st_size if orig.exists() else 0
                os.replace(new, orig)
                freed += before - orig.stat().st_size
        elif entry["action"] == "deleted":
            if orig.exists():
                freed += orig.stat().st_size
                orig.unlink()
                deleted += 1
    for t in manifest.get("timelapses", []):
        new = tmp / t
        if new.exists():
            os.replace(new, month_path / t)
    shutil.rmtree(tmp, ignore_errors=True)
    manifest["status"] = "done"
    manifest["finished_at"] = dt.datetime.now().isoformat(timespec="seconds")
    write_manifest(month_path, manifest)
    return deleted, freed


def write_manifest(month_path: Path, manifest: dict) -> None:
    target = month_path / MANIFEST
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    os.replace(tmp, target)


def compact_month(month: Month, args, state_path: Path, load_json, save_json_atomic) -> tuple[int, int]:
    tmp = month.path / TMP
    tmp.mkdir(exist_ok=True)
    groups = timelapse_groups(month)

    print(f"  timelapses ({len(groups)} camera(s)) ...", flush=True)
    timelapses = []
    tl_bytes = 0
    for cam, clips in groups.items():
        name = f"timelapse_{cam}.mp4"
        size = build_timelapse(clips, tmp / name)
        if not size:
            raise RuntimeError(f"timelapse for {cam} failed; leaving {month.name} untouched")
        timelapses.append(name)
        tl_bytes += size

    kept = [c for c in month.clips if c.keep]
    print(f"  re-encoding {len(kept)} kept clip(s) with {args.workers} worker(s) ...", flush=True)
    done = 0
    with cf.ThreadPoolExecutor(args.workers) as pool:
        futures = {pool.submit(encode_clip, c.path, tmp / c.rel): c for c in kept}
        for fut in cf.as_completed(futures):
            c = futures[fut]
            size = fut.result()
            if size and size < c.size:
                c.est = size
            else:
                # Encode failed or didn't help: keep the original as-is.
                (tmp / c.rel).unlink(missing_ok=True)
                c.est = c.size
            done += 1
            if done % 200 == 0:
                print(f"    {done}/{len(kept)}", flush=True)

    dropped = apply_cap(month, tl_bytes, args.month_cap_mb * 1_000_000)
    if dropped:
        print(f"  over the {args.month_cap_mb} MB cap: dropped {dropped} lower-priority clip(s)")

    entries = []
    actions = {}
    for c in month.clips:
        if c.keep:
            action = "reencoded" if (tmp / c.rel).exists() else "kept_original"
        else:
            action = "deleted"
            (tmp / c.rel).unlink(missing_ok=True)
        actions[c.rel] = action
        entries.append({
            "file": c.rel, "camera": c.camera, "time": c.when.isoformat(),
            "bytes": c.size, "action": action,
            "reason": "event_start" if c.event_start else ("near_door" if c.near_door else ""),
        })
    manifest = {
        "month": month.name,
        "status": "applying",
        "started_at": dt.datetime.now().isoformat(timespec="seconds"),
        "settings": {
            "event_gap_s": args.event_gap, "door_window_s": args.door_window,
            "door_cameras": args.door_camera, "month_cap_mb": args.month_cap_mb,
        },
        "timelapses": timelapses,
        "clips": entries,
    }
    write_manifest(month.path, manifest)
    marked = mark_state(state_path, actions, load_json, save_json_atomic)
    deleted, freed = apply_from_manifest(month.path)
    print(f"  done: deleted {deleted}, freed {freed / 1e9:.2f} GB, marked {marked} state record(s)")
    return deleted, freed


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------
def run(args, load_json, save_json_atomic) -> int:
    root = Path(args.archive)
    state_path = Path(args.state)
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise SystemExit(f"{tool} not found on PATH")

    cutoff = dt.date.today() - dt.timedelta(days=args.keep_days)
    args.door_camera = args.door_camera or list(DEFAULT_DOOR_CAMERAS)
    months = sorted(p.name for p in root.iterdir() if p.is_dir() and MONTH_RE.match(p.name))
    door = set(args.door_camera)

    todo: list[Month] = []
    print(f"Archive: {root}")
    print(f"Keeping everything newer than {cutoff} (--keep-days {args.keep_days}); "
          f"cap {args.month_cap_mb} MB per compacted month.\n")
    for name in months:
        mpath = root / name
        manifest_path = mpath / MANIFEST
        if manifest_path.exists():
            status = json.loads(manifest_path.read_text(encoding="utf-8")).get("status")
            if status == "done":
                print(f"{name}: already compacted")
                continue
            if status == "applying" and args.confirm:
                print(f"{name}: finishing an interrupted compaction ...")
                apply_from_manifest(mpath)
                continue
        if month_end(name) >= cutoff:
            print(f"{name}: within the last {args.keep_days} days, left alone")
            continue
        if args.month and name not in args.month:
            continue
        todo.append(scan_month(root, name))

    if not todo:
        print("\nNothing to compact.")
        return 0

    for m in todo:
        select(m, door, args.event_gap, args.door_window)

    print("\nSampling real encodes to estimate sizes ...", flush=True)
    ratios = calibrate(todo)
    for cam, r in sorted(ratios.items()):
        print(f"  {cam:24s} re-encoded size = {r:.0%} of original")
    print()

    header = f"{'month':6} {'clips':>7} {'now GB':>7} {'keep':>6} {'after GB':>9} {'freed GB':>9} {'capped':>7}"
    print(header)
    print("-" * len(header))
    total_now = total_after = 0
    for m in todo:
        for c in m.clips:
            c.est = c.size * ratios.get(c.camera, 0.25)
        tl = sum(len(cs) for cs in timelapse_groups(m).values()) * TIMELAPSE_BYTES_PER_FRAME
        dropped = apply_cap(m, tl, args.month_cap_mb * 1_000_000)
        now = sum(c.size for c in m.clips)
        after = tl + sum(c.est for c in m.clips if c.keep)
        total_now += now
        total_after += after
        print(f"{m.name:6} {len(m.clips):7d} {now / 1e9:7.1f} {sum(c.keep for c in m.clips):6d} "
              f"{after / 1e9:9.2f} {(now - after) / 1e9:9.1f} {dropped:7d}")
    print("-" * len(header))
    print(f"{'total':6} {sum(len(m.clips) for m in todo):7d} {total_now / 1e9:7.1f} "
          f"{sum(c.keep for m in todo for c in m.clips):6d} {total_after / 1e9:9.2f} "
          f"{(total_now - total_after) / 1e9:9.1f}")

    if not args.confirm:
        print("\nDry run only. Nothing was changed. Re-run with --confirm to compact.")
        return 0

    # Biggest months first, so the most space comes back soonest.
    todo.sort(key=lambda m: -sum(c.size for c in m.clips))
    for m in todo:
        # Re-select: the dry-run estimate pass may have flipped keep flags.
        select(m, door, args.event_gap, args.door_window)
        print(f"\n{m.name}: compacting {len(m.clips)} clip(s) ...", flush=True)
        try:
            compact_month(m, args, state_path, load_json, save_json_atomic)
        except RuntimeError as exc:
            print(f"  FAILED: {exc}")
            return 1
    return 0


def add_parser(sub) -> None:
    p = sub.add_parser(
        "compact",
        help="shrink old months of the PC archive to timelapses + highlight clips",
    )
    p.add_argument("--confirm", action="store_true", help="actually compact (default: dry run)")
    p.add_argument("--keep-days", type=int, default=60,
                   help="never touch months that end within this many days")
    p.add_argument("--month", action="append", default=[],
                   help="only this month, e.g. 26-03 (repeatable)")
    p.add_argument("--event-gap", type=int, default=600,
                   help="seconds of quiet before a clip counts as a new event")
    p.add_argument("--door-window", type=int, default=60,
                   help="keep other cameras' clips within this many seconds of door motion")
    p.add_argument("--door-camera", action="append", default=None,
                   help=f"door camera name (repeatable; default {DEFAULT_DOOR_CAMERAS})")
    p.add_argument("--month-cap-mb", type=int, default=1000, help="max MB kept per month")
    p.add_argument("--workers", type=int, default=4, help="parallel ffmpeg encodes")
