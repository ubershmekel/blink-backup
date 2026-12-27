#!/usr/bin/env python3
"""
blink_backup.py - back up motion clips from a Blink Sync Module XR's microSD
card to this PC over the network, and (optionally) prune them from the card.

Commands
--------
  auth            One-time interactive login (email + password + 2FA code).
                  Saves tokens to blink_creds.json. The password is NEVER saved.
  status          Show sync modules, local-storage state, clip counts/sizes and
                  any storage/free-space fields the API happens to expose.
  backup          Download every clip on the card that we don't already have.
  verify-delete   EXPERIMENT: delete one already-downloaded clip from the card,
                  re-read a fresh manifest, and report whether it really went.
  prune           Opt-in: delete already-downloaded clips from the card.
                  Requires --confirm. Never touches the PC-side archive.
  compact         Opt-in: shrink months older than 60 days of the PC-side
                  archive to timelapses + highlight clips (see compact.py).
                  Dry run unless --confirm.

Design notes (why this doesn't use blinkpy's own clip-tracking)
---------------------------------------------------------------
blinkpy's BlinkSyncModule.check_new_videos() tracks local-storage clips with a
single "last_manifest_read" high-water timestamp that it advances to
"now - 10s" after each batch. A clip that was still being written when the
manifest was built shows up only in a *later* manifest, by which time its
created_at is already older than the high-water mark -- so it is skipped
forever (blinkpy issue #1314, fixed by PR #1315, which is NOT in any released
version as of blinkpy 0.25.9).

This script never uses that code path. It requests the manifest itself, and
diffs the *full* clip list against a local state file keyed on
(camera, created_at, size). A clip that appears late is still new to us, so it
gets picked up on the next run. There is no timestamp high-water mark to get
ahead of the data. --since-days exists only to bound work on huge cards; using
it re-introduces a (much larger) window, so it is off by default.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import re
import string
import sys
import time
from getpass import getpass
from pathlib import Path

from aiohttp import ClientSession

from blinkpy import api
from blinkpy.auth import Auth, BlinkTwoFARequiredError
from blinkpy.blinkpy import Blink
from blinkpy.sync_module import LocalStorageMediaItem

HERE = Path(__file__).resolve().parent
DEFAULT_CREDS = HERE / "blink_creds.json"
DEFAULT_STATE = HERE / "state.json"
def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines). Real environment variables win."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_dotenv(HERE / ".env")
DEFAULT_ARCHIVE = Path(os.environ.get("BLINK_ARCHIVE") or HERE / "archive")
DIAG_DIR = HERE / "diag"
VERDICT_FILE = HERE / "delete_verdict.json"

LOG = logging.getLogger("blink_backup")

STORAGE_KEY_RE = re.compile(
    r"storage|space|free|capacity|used|total|size|card|disk|sd_|_sd|clip", re.I
)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def as_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[^\w\-. ]+", "_", str(name)).strip(" .")
    return cleaned or "unknown"


def human_bytes(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0:
            return f"{num:,.1f} {unit}"
        num /= 1024.0
    return f"{num:,.1f} PB"


def item_size(item: LocalStorageMediaItem) -> int:
    try:
        return int(item.size or 0)
    except (TypeError, ValueError):
        return 0


def clip_key(item: LocalStorageMediaItem) -> str:
    """State-file key for a clip as seen in one manifest.

    Not a stable identity on its own: ids are per-manifest and the KB size can
    drift by one between manifests. Use find_record() to look a clip up.
    """
    return f"{safe_name(item.name)}|{as_utc(item.created_at).isoformat()}|{item.size}"


# The manifest's size is in KB and Blink rounds it differently from one manifest
# to the next (floor vs ceil), so the same clip can show up as 885 and then 886.
SIZE_TOLERANCE_KB = 1


def clip_identity(camera: str, created_at) -> tuple:
    if isinstance(created_at, dt.datetime):
        created_at = as_utc(created_at).isoformat()
    return (safe_name(camera), created_at)


def build_index(clips: dict) -> dict:
    """(camera, created_at) -> [state keys], for matching across manifests."""
    index: dict[tuple, list] = {}
    for key, record in clips.items():
        index.setdefault(clip_identity(record["camera"], record["created_at"]), []).append(key)
    return index


def find_record(clips: dict, index: dict, item: LocalStorageMediaItem):
    """Return (key, record) for the clip already in state, or (None, None).

    Matches on camera + exact created_at, with the KB size allowed to drift by
    SIZE_TOLERANCE_KB. Prefers a record that has a downloaded file.
    """
    key = clip_key(item)
    if key in clips and clips[key].get("file"):
        return key, clips[key]
    candidates = []
    for other in index.get(clip_identity(item.name, item.created_at), []):
        record = clips[other]
        try:
            drift = abs(int(record.get("reported_size") or 0) - item_size(item))
        except (TypeError, ValueError):
            continue
        if drift <= SIZE_TOLERANCE_KB:
            candidates.append((not record.get("file"), drift, other))
    if candidates:
        other = min(candidates)[2]
        return other, clips[other]
    if key in clips:
        return key, clips[key]
    return None, None


def find_identical_download(clips, index, archive_root, item, size, rel):
    """State key of an existing file for this camera+time with exactly `size` bytes."""
    for other in index.get(clip_identity(item.name, item.created_at), []):
        record = clips[other]
        if not record.get("file") or record["file"] == rel:
            continue
        existing = archive_root / record["file"]
        if existing.exists() and existing.stat().st_size == size:
            return other
    return None


def load_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as err:
        raise SystemExit(f"{path} is not valid JSON: {err}")


def save_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def dump_diag(name: str, payload) -> Path:
    DIAG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = DIAG_DIR / f"{name}-{stamp}.json"
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True, default=str)
    return path


def find_storage_fields(blob, prefix="") -> dict:
    """Pull out anything that smells like storage/capacity info."""
    found = {}
    if isinstance(blob, dict):
        for key, value in blob.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, (dict, list)):
                found.update(find_storage_fields(value, path))
            elif STORAGE_KEY_RE.search(str(key)):
                found[path] = value
    elif isinstance(blob, list):
        for index, value in enumerate(blob[:50]):
            found.update(find_storage_fields(value, f"{prefix}[{index}]"))
    return found


# --------------------------------------------------------------------------
# credentials / connection
# --------------------------------------------------------------------------
def write_creds(blink: Blink, path: Path) -> None:
    """Persist tokens. Strips the password so it is never stored in plaintext."""
    data = dict(blink.auth.login_attributes)
    data.pop("password", None)
    save_json_atomic(path, data)
    try:  # best-effort tighten (no-op on most Windows setups)
        os.chmod(path, 0o600)
    except OSError:
        pass


async def connect(session: ClientSession, creds_path: Path) -> Blink:
    data = load_json(creds_path, None)
    if data is None:
        raise SystemExit(
            f"No credential file at {creds_path}.\n"
            f"Run:  python blink_backup.py auth"
        )
    blink = Blink(session=session)
    blink.auth = Auth(data, no_prompt=True, session=session)
    try:
        ok = await blink.start()
    except BlinkTwoFARequiredError:
        raise SystemExit(
            "Blink wants a 2FA code again (the saved refresh token is no longer "
            "usable). Re-run:  python blink_backup.py auth"
        )
    if not ok:
        raise SystemExit(
            "Could not connect to Blink with the saved tokens. "
            "Re-run:  python blink_backup.py auth"
        )
    write_creds(blink, creds_path)  # tokens rotate on refresh
    return blink


def pick_sync(blink: Blink, wanted: str | None):
    names = list(blink.sync.keys())
    if not names:
        raise SystemExit("No sync modules found on this Blink account.")
    if wanted:
        for name in names:
            if name.lower() == wanted.lower():
                return name, blink.sync[name]
        raise SystemExit(f"No sync module named {wanted!r}. Found: {', '.join(names)}")
    if len(names) == 1:
        return names[0], blink.sync[names[0]]
    raise SystemExit(
        f"Multiple sync modules found ({', '.join(names)}). Pass --sync NAME."
    )


# --------------------------------------------------------------------------
# manifest
# --------------------------------------------------------------------------
async def fetch_manifest(blink: Blink, sync, retries: int = 6):
    """Request and read a FRESH local-storage manifest.

    Returns (manifest_id, [LocalStorageMediaItem], raw_response_dict).
    The sync module is single-threaded-ish: it will refuse while it is busy
    writing a clip, hence the backoff.
    """
    request_id = None
    raw_request = None
    for attempt in range(retries):
        raw_request = await api.request_local_storage_manifest(
            blink, sync.network_id, sync.sync_id
        )
        if isinstance(raw_request, dict) and "id" in raw_request:
            request_id = raw_request["id"]
            break
        delay = min(3 * 2**attempt, 30)
        LOG.warning(
            "Manifest request not accepted (attempt %d/%d), retrying in %ds: %s",
            attempt + 1,
            retries,
            delay,
            raw_request,
        )
        await asyncio.sleep(delay)
    if request_id is None:
        raise SystemExit(f"Sync module never accepted a manifest request: {raw_request}")

    manifest = None
    for attempt in range(retries):
        manifest = await api.get_local_storage_manifest(
            blink, sync.network_id, sync.sync_id, request_id
        )
        if isinstance(manifest, dict) and "clips" in manifest:
            break
        delay = min(3 * 2**attempt, 30)
        LOG.warning(
            "Manifest not ready (attempt %d/%d), retrying in %ds: %s",
            attempt + 1,
            retries,
            delay,
            manifest,
        )
        await asyncio.sleep(delay)
    if not isinstance(manifest, dict) or "clips" not in manifest:
        raise SystemExit(f"Could not read manifest: {manifest}")

    manifest_id = manifest.get("manifest_id")
    if manifest_id is None:
        raise SystemExit(f"Manifest response has no manifest_id: {manifest}")

    template = string.Template(api.local_storage_clip_url_template()).substitute(
        account_id=blink.account_id,
        network_id=sync.network_id,
        sync_id=sync.sync_id,
        manifest_id="$manifest_id",
        clip_id="$clip_id",
    )

    items = []
    for clip in manifest["clips"]:
        try:
            items.append(
                LocalStorageMediaItem(
                    clip["id"],
                    clip.get("camera_name") or "unknown",
                    clip["created_at"],
                    clip.get("size"),
                    manifest_id,
                    template,
                )
            )
        except (KeyError, TypeError, ValueError) as err:
            LOG.error("Skipping unparseable manifest entry %s: %s", clip, err)
    items.sort(key=lambda i: as_utc(i.created_at), reverse=True)
    LOG.info("Manifest %s lists %d clip(s)", manifest_id, len(items))
    return manifest_id, items, manifest


# --------------------------------------------------------------------------
# clip transfer
# --------------------------------------------------------------------------
async def prepare_clip(blink: Blink, item: LocalStorageMediaItem) -> bool:
    """Ask the sync module to upload the clip to Blink's cloud so we can GET it."""
    url = blink.urls.base_url + item.url()
    response = await api.http_post(blink, url)
    confirmed = False
    if isinstance(response, dict):
        confirmed = bool(await api.wait_for_command(blink, response))
    LOG.debug("prepare %s -> %s (command confirmed=%s)", item.id, response, confirmed)
    return confirmed


async def download_clip(
    blink: Blink, item: LocalStorageMediaItem, dest: Path, retries: int = 5
) -> int:
    """Download a prepared clip to dest. Returns bytes written. 0 == failed."""
    url = blink.urls.base_url + item.url()
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(retries):
        response = await api.http_get(blink, url, json=False)
        status = getattr(response, "status", None)
        if status == 200:
            try:
                body = await response.read()
            except (asyncio.TimeoutError, Exception) as exc:
                LOG.debug("Clip %s read error: %s", item.id, exc)
                body = None
            if body:
                with open(partial, "wb") as handle:
                    handle.write(body)
                os.replace(partial, dest)
                return len(body)
            LOG.warning("Clip %s returned 200 but an empty body or timeout", item.id)
        else:
            LOG.debug("GET clip %s -> HTTP %s", item.id, status)
        delay = min(3 * 2**attempt, 30)
        if attempt + 1 < retries:
            LOG.info(
                "Clip %s not ready yet (HTTP %s); retrying in %ds", item.id, status, delay
            )
            await asyncio.sleep(delay)
    partial.unlink(missing_ok=True)
    return 0


def archive_path(archive_root: Path, item: LocalStorageMediaItem) -> Path:
    local = as_utc(item.created_at).astimezone()
    return (
        archive_root
        / f"{local:%y-%m}"
        / f"{local:%y-%m-%d}"
        / f"{local:%H-%M-%S}_{safe_name(item.name)}_{item.id}.mp4"
    )


# --------------------------------------------------------------------------
# card-side delete
# --------------------------------------------------------------------------
async def delete_from_card(blink: Blink, item: LocalStorageMediaItem) -> dict:
    """Issue the card-side delete the way the API actually works.

    blinkpy's LocalStorageMediaItem.delete_video() POSTs the delete URL with
    json=False, looks only at the raw HTTP status, and returns True on 200. But
    this endpoint is an *asynchronous sync-module command*: it answers 200 with
    a command id immediately, before the sync module has done (or refused) the
    work. So a 200 proves nothing. Here we parse the command id and poll the
    command to completion, and report both.
    """
    request_url = blink.urls.base_url + item.url()
    delete_url = request_url.replace("/clip/request/", "/clip/delete/")
    if delete_url == request_url:  # fall back to blinkpy's blunter substitution
        delete_url = request_url.replace("request", "delete")

    response = await api.http_post(blink, delete_url)
    result = {
        "clip_id": item.id,
        "camera": item.name,
        "created_at": as_utc(item.created_at).isoformat(),
        "delete_url": delete_url,
        "post_response": response if isinstance(response, dict) else str(response),
        "command_id": None,
        "command_confirmed": None,
        "command_status": None,
    }
    if isinstance(response, dict):
        result["command_id"] = response.get("id")
        result["command_confirmed"] = bool(await api.wait_for_command(blink, response))
        network_id = response.get("network_id")
        command_id = response.get("id")
        if network_id and command_id:
            result["command_status"] = await api.request_command_status(
                blink, network_id, command_id
            )
    LOG.info(
        "delete clip %s -> command %s confirmed=%s",
        item.id,
        result["command_id"],
        result["command_confirmed"],
    )
    return result


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
async def cmd_auth(args) -> int:
    creds_path = Path(args.creds)
    print("Blink login (one time). The password is used once and never saved.")
    email = input("Blink email: ").strip()
    password = getpass("Blink password: ")
    if not email or not password:
        print("Email and password are both required.", file=sys.stderr)
        return 2

    existing = load_json(creds_path, {}) or {}
    login_data = {"username": email, "password": password}
    # Reuse the device identity if we have one, so Blink is less likely to
    # demand a fresh 2FA code.
    if existing.get("hardware_id"):
        login_data["hardware_id"] = existing["hardware_id"]

    async with ClientSession() as session:
        blink = Blink(session=session)
        blink.auth = Auth(login_data, no_prompt=True, session=session)
        try:
            ok = await blink.start()
        except BlinkTwoFARequiredError:
            print(
                "\nBlink sent a 2FA code (check your email / SMS / the Blink app)."
            )
            code = input("2FA code: ").strip()
            ok = await blink.send_2fa_code(code)
            if not ok:
                print("2FA verification failed.", file=sys.stderr)
                return 1
        if not ok:
            print("Login failed.", file=sys.stderr)
            return 1

        write_creds(blink, creds_path)
        print(f"\nLogged in. Tokens saved to {creds_path} (no password in it).")
        for name, sync in blink.sync.items():
            print(
                f"  sync module {name!r}: serial={sync.serial} "
                f"status={sync.status} local_storage={sync.local_storage}"
            )
        print("\nNext:  python blink_backup.py status")
    return 0


async def cmd_status(args) -> int:
    async with ClientSession() as session:
        blink = await connect(session, Path(args.creds))
        print(f"blinkpy {getattr(blink, 'version', '?')}")
        print(f"account_id={blink.account_id}  tier={blink.auth.region_id}")
        print()

        for name, sync in blink.sync.items():
            ls = sync._local_storage  # noqa: SLF001 - no public accessor exists
            print(f"Sync module {name!r}")
            print(f"  id={sync.sync_id} serial={sync.serial} fw={sync._version}")
            print(f"  status={sync.status}")
            print(
                f"  local storage: compatible={ls['compatible']} "
                f"enabled={ls['enabled']} active={ls['status']}"
            )
            print(f"  cameras: {', '.join(sync.cameras.keys()) or '(none)'}")
            print()

        name, sync = pick_sync(blink, args.sync)
        if not sync.local_storage:
            print(
                f"Sync module {name!r} does not report active local storage. "
                "Check that the microSD card is inserted and local storage is "
                "enabled in the Blink app."
            )
            return 1

        manifest_id, items, raw = await fetch_manifest(blink, sync)
        total = sum(item_size(i) for i in items)
        print(f"Local storage manifest {manifest_id}: {len(items)} clip(s)")
        print(f"  total size reported: {human_bytes(total)} ({total:,} bytes)")
        if items:
            oldest = as_utc(items[0].created_at).astimezone()
            newest = as_utc(items[-1].created_at).astimezone()
            print(f"  oldest clip: {oldest:%Y-%m-%d %H:%M:%S %Z}")
            print(f"  newest clip: {newest:%Y-%m-%d %H:%M:%S %Z}")
            span = newest - oldest
            print(f"  span: {span.days} day(s), {span.seconds // 3600} hour(s)")
            per_camera: dict[str, list] = {}
            for item in items:
                per_camera.setdefault(item.name, []).append(item)
            print("  per camera:")
            for cam, group in sorted(per_camera.items()):
                print(
                    f"    {cam}: {len(group)} clip(s), "
                    f"{human_bytes(sum(item_size(g) for g in group))}"
                )

        # Free space / capacity: report only what the API actually returns.
        home_entry = {}
        for mod in (blink.homescreen or {}).get("sync_modules", []) or []:
            if mod.get("id") == sync.sync_id:
                home_entry = mod
        candidates = {}
        candidates.update(
            {f"homescreen.{k}": v for k, v in find_storage_fields(home_entry).items()}
        )
        candidates.update(
            {
                f"manifest.{k}": v
                for k, v in find_storage_fields(
                    {k: v for k, v in raw.items() if k != "clips"}
                ).items()
            }
        )
        print()
        print("Storage/capacity fields exposed by the API:")
        if candidates:
            for key, value in sorted(candidates.items()):
                print(f"  {key} = {value}")
        else:
            print("  (none - the API returned no capacity or free-space field)")

        paths = [
            dump_diag("homescreen-syncmodule", home_entry),
            dump_diag("manifest-head", {k: v for k, v in raw.items() if k != "clips"}),
        ]
        print()
        print("Raw responses written for inspection:")
        for path in paths:
            print(f"  {path}")

        state = load_json(Path(args.state), {}) or {}
        clips = state.get("clips", {})
        index = build_index(clips)
        have = {clip_identity(c["camera"], c["created_at"]) for c in clips.values() if c.get("file")}
        print()
        print(f"Local archive state: {len(have)} clip(s) recorded in {args.state}")
        on_card = {clip_identity(i.name, i.created_at) for i in items}
        new = [i for i in items if not (find_record(clips, index, i)[1] or {}).get("file")]
        print(f"On card but not yet downloaded: {len(new)}")
        print(f"Downloaded and no longer on the card: {len(have - on_card)}")
    return 0


async def cmd_backup(args) -> int:
    archive_root = Path(args.archive)
    state_path = Path(args.state)
    state = load_json(state_path, {}) or {}
    state.setdefault("version", 1)
    clips = state.setdefault("clips", {})

    async with ClientSession() as session:
        blink = await connect(session, Path(args.creds))
        name, sync = pick_sync(blink, args.sync)
        if not sync.local_storage:
            raise SystemExit(
                f"Sync module {name!r} reports local storage inactive - nothing to back up."
            )
        manifest_id, items, _raw = await fetch_manifest(blink, sync)

        cutoff = None
        if args.since_days:
            cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.since_days)

        index = build_index(clips)
        todo = []
        for item in items:
            if cutoff and as_utc(item.created_at) < cutoff:
                continue
            key, record = find_record(clips, index, item)
            if record and record.get("compacted"):
                continue  # deliberately thinned out by `compact`; don't fetch it again
            if record and record.get("file"):
                existing = archive_root / record["file"]
                if existing.exists() and existing.stat().st_size > 0:
                    continue
                LOG.warning(
                    "State says %s was downloaded to %s but the file is missing - "
                    "re-downloading",
                    key,
                    record["file"],
                )
            todo.append(item)

        if args.limit:
            todo = todo[: args.limit]

        print(f"Sync module {name!r}: {len(items)} clip(s) on card, {len(todo)} to fetch")
        downloaded = 0
        failed = 0
        total_bytes = 0
        for position, item in enumerate(todo, start=1):
            dest = archive_path(archive_root, item)
            rel = dest.relative_to(archive_root).as_posix()
            print(f"[{position}/{len(todo)}] {rel} ... ", end="", flush=True)
            await prepare_clip(blink, item)
            size = await download_clip(blink, item, dest)
            if size:
                record = {
                    "clip_id": item.id,
                    "camera": item.name,
                    "created_at": as_utc(item.created_at).isoformat(),
                    "reported_size": item.size,
                    "bytes": size,
                    "file": rel,
                    "downloaded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "manifest_id": manifest_id,
                    "deleted_from_card": False,
                }
                twin = find_identical_download(clips, index, archive_root, item, size, rel)
                if twin:
                    # Same camera, same timestamp, same byte count: a duplicate the
                    # KB tolerance missed. Keep the first copy and point at it.
                    dest.unlink()
                    record["file"] = clips[twin]["file"]
                    record["duplicate_of"] = twin
                    LOG.warning(
                        "Clip id=%s is byte-identical in size to %s; removed the new copy",
                        item.id,
                        clips[twin]["file"],
                    )
                else:
                    downloaded += 1
                    total_bytes += size
                new_key = clip_key(item)
                clips[new_key] = record
                index.setdefault(clip_identity(item.name, item.created_at), []).append(new_key)
                # Save after every clip: an interrupted run never re-downloads.
                state["last_run"] = dt.datetime.now(dt.timezone.utc).isoformat()
                save_json_atomic(state_path, state)
                print(f"duplicate of {clips[twin]['file']}" if twin else f"ok ({human_bytes(size)})")
            else:
                failed += 1
                print("FAILED")

        state["last_run"] = dt.datetime.now(dt.timezone.utc).isoformat()
        save_json_atomic(state_path, state)
        print()
        print(
            f"Downloaded {downloaded} clip(s), {human_bytes(total_bytes)}; "
            f"{failed} failure(s). Archive: {archive_root}"
        )
        if failed:
            print(
                "Failed clips are NOT recorded as done and will be retried next run."
            )
    return 1 if failed else 0


async def cmd_verify_delete(args) -> int:
    """The experiment: does a card-side delete actually stick?"""
    state_path = Path(args.state)
    archive_root = Path(args.archive)
    state = load_json(state_path, {}) or {}
    clips = state.get("clips", {})

    async with ClientSession() as session:
        blink = await connect(session, Path(args.creds))
        name, sync = pick_sync(blink, args.sync)
        manifest_before_id, before, raw_before = await fetch_manifest(blink, sync)

        index = build_index(clips)
        target = None
        if args.clip_id is not None:
            for item in before:
                if int(item.id) == int(args.clip_id):
                    target = item
            if target is None:
                raise SystemExit(f"Clip id {args.clip_id} is not in the current manifest.")
        else:
            # Oldest clip we have already safely downloaded to this PC.
            for item in reversed(before):
                _key, record = find_record(clips, index, item)
                if not record or not record.get("file"):
                    continue
                if (archive_root / record["file"]).exists():
                    target = item
                    break
            if target is None:
                raise SystemExit(
                    "No clip on the card has a verified local copy yet. Run "
                    "`backup` first, or pass --clip-id to pick one explicitly "
                    "(that clip would then be deleted without a local copy)."
                )

        key, _record = find_record(clips, index, target)
        local_copy = (_record or {}).get("file")
        identity = clip_identity(target.name, target.created_at)
        print(f"Sync module: {name!r}")
        print(f"Manifest before: {manifest_before_id} ({len(before)} clips)")
        print(
            f"Target clip: id={target.id} camera={target.name!r} "
            f"created={as_utc(target.created_at).astimezone():%Y-%m-%d %H:%M:%S %Z} "
            f"size={target.size}"
        )
        print(f"Local copy on PC: {local_copy or '(none)'}")
        print()

        print("Issuing card-side delete ...")
        delete_result = await delete_from_card(blink, target)
        print(f"  POST response : {delete_result['post_response']}")
        print(f"  command id    : {delete_result['command_id']}")
        print(f"  command done  : {delete_result['command_confirmed']}")
        print(f"  command status: {delete_result['command_status']}")
        print()

        print(f"Waiting {args.settle}s, then requesting a brand-new manifest ...")
        await asyncio.sleep(args.settle)
        manifest_after_id, after, raw_after = await fetch_manifest(blink, sync)

        before_keys = {clip_identity(i.name, i.created_at) for i in before}
        after_keys = {clip_identity(i.name, i.created_at) for i in after}
        still_by_key = identity in after_keys
        still_by_id = any(int(i.id) == int(target.id) for i in after)
        bytes_before = sum(item_size(i) for i in before)
        bytes_after = sum(item_size(i) for i in after)

        print()
        print(f"Manifest after : {manifest_after_id} ({len(after)} clips)")
        print(f"Clip count     : {len(before)} -> {len(after)}")
        print(
            f"Reported bytes : {human_bytes(bytes_before)} -> {human_bytes(bytes_after)}"
        )
        print(f"Target still present (by camera+time)     : {still_by_key}")
        print(f"Target still present (by clip id)         : {still_by_id}")
        other_gone = sorted("|".join(k) for k in before_keys - after_keys - {identity})
        if other_gone:
            print(
                f"NOTE: {len(other_gone)} other clip(s) also disappeared between the "
                "two manifests (the module may have self-pruned, or they rolled off)."
            )

        works = not still_by_key
        print()
        print("=" * 68)
        if works:
            print("VERDICT: card-side deletion WORKS.")
            print("The targeted clip is absent from a freshly requested manifest.")
        else:
            print("VERDICT: card-side deletion DOES NOT WORK.")
            print(
                "The delete endpoint accepted the request but the clip is still "
                "listed in a freshly requested manifest."
            )
        print("=" * 68)

        verdict = {
            "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "sync_module": name,
            "card_delete_works": works,
            "target": {
                "clip_id": target.id,
                "camera": target.name,
                "created_at": as_utc(target.created_at).isoformat(),
                "size": target.size,
                "local_copy": local_copy,
            },
            "delete_result": delete_result,
            "manifest_before": {
                "id": manifest_before_id,
                "clips": len(before),
                "bytes": bytes_before,
            },
            "manifest_after": {
                "id": manifest_after_id,
                "clips": len(after),
                "bytes": bytes_after,
            },
            "still_present_by_key": still_by_key,
            "still_present_by_id": still_by_id,
            "other_clips_disappeared": other_gone,
            "settle_seconds": args.settle,
        }
        save_json_atomic(VERDICT_FILE, verdict)
        diag = dump_diag(
            "verify-delete",
            {
                "verdict": verdict,
                "manifest_before_head": {
                    k: v for k, v in raw_before.items() if k != "clips"
                },
                "manifest_after_head": {
                    k: v for k, v in raw_after.items() if k != "clips"
                },
            },
        )
        print()
        print(f"Verdict written to {VERDICT_FILE}")
        print(f"Full detail written to {diag}")

        if works and index.get(identity):
            for other in index[identity]:
                clips[other]["deleted_from_card"] = True
            save_json_atomic(state_path, state)
    return 0 if works else 3


async def cmd_notify(args) -> int:
    """Fire a Windows toast notification. Used by run-backup.ps1 on failure."""
    from winotify import Notification, audio

    toast = Notification(
        app_id="Blink Backup",
        title=args.title,
        msg=args.body,
        duration="long",
    )
    toast.set_audio(audio.Default, loop=False)
    if args.log:
        toast.add_actions(label="Open log", launch=f"file:///{args.log.replace(chr(92), '/')}")
    toast.show()
    return 0


async def cmd_prune(args) -> int:
    """Delete already-downloaded clips from the CARD only. Never the archive."""
    if not args.confirm:
        print(
            "prune deletes clips from the SD card. Re-run with --confirm once you "
            "are happy with what it reports.\n"
        )
    verdict = load_json(VERDICT_FILE, None)
    if not args.force:
        if verdict is None:
            raise SystemExit(
                "No delete verdict on file. Run `verify-delete` first, or pass "
                "--force to prune anyway."
            )
        if not verdict.get("card_delete_works"):
            raise SystemExit(
                "verify-delete concluded that card-side deletion does not work on "
                "this module, so prune would be a no-op that falsely marks clips "
                "as deleted. Pass --force to override."
            )

    state_path = Path(args.state)
    archive_root = Path(args.archive)
    state = load_json(state_path, {}) or {}
    clips = state.get("clips", {})
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.older_than_days)

    async with ClientSession() as session:
        blink = await connect(session, Path(args.creds))
        name, sync = pick_sync(blink, args.sync)
        _mid, items, _raw = await fetch_manifest(blink, sync)

        index = build_index(clips)
        eligible = []
        for item in items:
            if as_utc(item.created_at) > cutoff:
                continue
            _key, record = find_record(clips, index, item)
            if not record or not record.get("file"):
                continue  # never delete something we have no record of downloading
            if record.get("compacted"):
                eligible.append(item)  # we had it, and `compact` chose not to keep it
                continue
            local = archive_root / record["file"]
            if not local.exists() or local.stat().st_size <= 0:
                LOG.warning("Skipping %s: local copy missing at %s", item.id, local)
                continue
            eligible.append(item)

        if args.max:
            eligible = eligible[: args.max]

        print(f"Sync module {name!r}: {len(items)} clip(s) on card")
        print(
            f"Eligible to prune (older than {args.older_than_days}d AND verified "
            f"present on this PC): {len(eligible)}"
        )
        if not eligible:
            return 0
        if not args.confirm:
            for item in eligible[:20]:
                print(
                    f"  would delete id={item.id} {item.name} "
                    f"{as_utc(item.created_at).astimezone():%Y-%m-%d %H:%M:%S}"
                )
            if len(eligible) > 20:
                print(f"  ... and {len(eligible) - 20} more")
            print("\nDry run only. Nothing was deleted.")
            return 0

        results = []
        for position, item in enumerate(eligible, start=1):
            print(f"[{position}/{len(eligible)}] deleting id={item.id} ... ", end="", flush=True)
            result = await delete_from_card(blink, item)
            results.append((clip_identity(item.name, item.created_at), item, result))
            print(f"command={result['command_id']} done={result['command_confirmed']}")
            await asyncio.sleep(args.delay)

        print(f"\nWaiting {args.settle}s, then re-reading the manifest to confirm ...")
        await asyncio.sleep(args.settle)
        _mid2, after, _raw2 = await fetch_manifest(blink, sync)
        after_keys = {clip_identity(i.name, i.created_at) for i in after}

        confirmed = 0
        for identity, item, _result in results:
            gone = identity not in after_keys
            if gone:
                confirmed += 1
            for other in index.get(identity, []):
                clips[other]["deleted_from_card"] = gone
        save_json_atomic(state_path, state)

        print()
        print(
            f"{confirmed}/{len(results)} clip(s) confirmed gone from the card "
            f"({len(after)} clip(s) now listed)."
        )
        if confirmed != len(results):
            print(
                "Some deletes did not take effect. Nothing was removed from the PC "
                "archive - your clips are safe."
            )
        return 0 if confirmed == len(results) else 3


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Back up Blink Sync Module XR local-storage clips to this PC.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--creds", default=str(DEFAULT_CREDS), help="token json file")
    parser.add_argument("--state", default=str(DEFAULT_STATE), help="download state file")
    parser.add_argument("--archive", default=str(DEFAULT_ARCHIVE), help="archive root")
    parser.add_argument("--sync", default=None, help="sync module name (if more than one)")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("auth", help="interactive one-time login (email, password, 2FA)")
    sub.add_parser("status", help="show sync module, manifest and storage info")

    backup = sub.add_parser("backup", help="download new clips from the card")
    backup.add_argument(
        "--since-days",
        type=int,
        default=0,
        help="only consider clips newer than N days (0 = everything on the card)",
    )
    backup.add_argument("--limit", type=int, default=0, help="stop after N clips")

    notify = sub.add_parser("notify", help="send a Windows toast notification (used by run-backup.ps1)")
    notify.add_argument("--title", default="Blink Backup", help="notification title")
    notify.add_argument("--body", required=True, help="notification body text")
    notify.add_argument("--log", default="", help="path to log file (shown as 'Open log' button)")

    verify = sub.add_parser(
        "verify-delete", help="test whether deleting a clip from the card really works"
    )
    verify.add_argument(
        "--clip-id",
        type=int,
        default=None,
        help="specific clip id to delete (default: oldest clip already on this PC)",
    )
    verify.add_argument(
        "--settle", type=int, default=25, help="seconds to wait before re-reading manifest"
    )

    prune = sub.add_parser("prune", help="delete downloaded clips from the CARD only")
    prune.add_argument("--confirm", action="store_true", help="actually delete")
    prune.add_argument(
        "--older-than-days", type=int, default=7, help="only prune clips older than this"
    )
    prune.add_argument("--max", type=int, default=0, help="prune at most N clips per run")
    prune.add_argument("--delay", type=float, default=2.0, help="seconds between deletes")
    prune.add_argument(
        "--settle", type=int, default=25, help="seconds before the confirmation manifest"
    )
    prune.add_argument(
        "--force",
        action="store_true",
        help="prune even without a positive verify-delete verdict",
    )
    import compact

    compact.add_parser(sub)
    return parser


async def cmd_compact(args) -> int:
    import compact

    return compact.run(args, load_json, save_json_atomic)


HANDLERS = {
    "auth": cmd_auth,
    "status": cmd_status,
    "backup": cmd_backup,
    "notify": cmd_notify,
    "verify-delete": cmd_verify_delete,
    "prune": cmd_prune,
    "compact": cmd_compact,
}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("blinkpy").setLevel(
        logging.DEBUG if args.log_level == "DEBUG" else logging.WARNING
    )
    try:
        return asyncio.run(HANDLERS[args.command](args))
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
