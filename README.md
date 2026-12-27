# blink-backup

Pull motion clips off a **Blink Sync Module XR**'s microSD card onto this PC over
the network — no removing the card — and optionally delete them from the card
afterwards.

Built on [blinkpy](https://github.com/fronzbot/blinkpy). Everything on the PC
side is additive: `backup` never deletes anything from the archive, and `prune`
only touches the SD card. The one exception is the opt-in
[`compact`](#compacting-old-months) command, which is a dry run unless you pass
`--confirm`.

---

## Setup (once)

```powershell
cd path\to\blink-backup
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

That creates `.venv\` and installs blinkpy.

## Configuration

Settings come from environment variables, or from a `.env` file next to
`blink_backup.py` (copy `.env.example`; `.env` is gitignored). Real environment
variables win over `.env`.

| Variable | Meaning | Default |
|---|---|---|
| `BLINK_ARCHIVE` | folder the clips are downloaded into | `archive\` next to the script |
| `BLINK_DOOR_CAMERAS` | comma-separated camera names `compact` treats as door cameras | none |

The scheduled task and the tray app both go through `blink_backup.py`, so a `.env`
file is the easiest way to configure them.

## Log in (once) — this is the 2FA step

```powershell
.\.venv\Scripts\python.exe blink_backup.py auth
```

What happens:

1. It asks for your Blink **email**, then your **password** (hidden, via
   `getpass`).
2. Blink responds `412 / 2FA required` and sends you a code (email, SMS, or the
   Blink app, depending on your account settings).
3. It prompts `2FA code:` — type it in.
4. On success it writes `blink_creds.json`.

**The password is never written to disk.** `auth` holds it in memory for the one
login call and then discards it; `write_creds()` explicitly strips the
`password` key out of blinkpy's `login_attributes` before saving. The file
contains only the OAuth access token, refresh token, `hardware_id`, account/tier
IDs, and your email as the username.

`blink_creds.json` is a bearer credential for your Blink account — treat it like
a password file. It's in `.gitignore`. Every later run refreshes the access
token with the saved refresh token and rewrites the file, so you should not need
to enter a 2FA code again unless Blink invalidates the refresh token (you'll get
a clear "re-run auth" message if that happens).

## Check what's there

```powershell
.\.venv\Scripts\python.exe blink_backup.py status
```

Prints the sync module(s), whether local storage is active, the clip count and
total reported size on the card, oldest/newest clip, a per-camera breakdown, and
**whatever storage/capacity fields the API actually returns** (see
[Free space](#free-space-and-self-pruning) below). Raw API responses are dumped
to `diag\` so you can look yourself rather than trust my summary.

## Back up

```powershell
.\.venv\Scripts\python.exe blink_backup.py backup
```

- Downloads every clip on the card that isn't already in the archive.
- Archive layout: `archive\YYYY\MM\YYYY-MM-DD_HHMMSS_Camera_<clipid>.mp4`
  (local time).
- State lives in `state.json`, written after *every* clip, so an interrupted run
  never re-downloads what it already got.
- Failed clips are not marked done and are retried next run. Exit code is
  non-zero if anything failed.
- Useful flags: `--limit N` (stop after N clips, good for a first smoke test),
  `--since-days N` (ignore clips older than N days — see the caveat below),
  `--sync NAME` if you have more than one sync module.

### Scheduling

`run-backup.ps1` is a Task Scheduler-friendly wrapper that logs to
`logs\backup-YYYY-MM-DD.log` and propagates the exit code. The header comment in
that file has the `Register-ScheduledTask` incantation. Card-side pruning is
commented out there on purpose.

---

## About blinkpy bug #1314 (clips silently skipped)

[blinkpy #1314](https://github.com/fronzbot/blinkpy/issues/1314): blinkpy's
`BlinkSyncModule.check_new_videos()` tracks local-storage clips with a single
`last_manifest_read` high-water timestamp and advances it to `now - 10s` after
each batch. A clip's `created_at` is the *start* of the recording, and a clip
only enters the manifest once it has finished being written. So a recording
still in progress when the manifest was built shows up only in a *later*
manifest — by which time its `created_at` is already behind the high-water mark.
It fails `check_new_video_time()` and is **skipped permanently**.

The fix is PR
[#1315](https://github.com/fronzbot/blinkpy/pull/1315) (issue closed 2026-10-10),
but it is **not in any released version** — latest on PyPI is 0.25.9, which still
has the buggy line.

**How this script avoids it:** it doesn't use that code path at all. It requests
the manifest itself (`api.request_local_storage_manifest` →
`api.get_local_storage_manifest`), builds `LocalStorageMediaItem`s directly, and
diffs the **entire** current clip list against `state.json`, keyed on
`camera | created_at | size`. There is no timestamp watermark to get ahead of the
data — a late-appearing clip is simply still unknown to us, so the next run
fetches it. `selftest.py` has an explicit regression check for this (step 4:
a clip that is *older* than clips already downloaded, appearing in a later
manifest, must still get picked up).

Corollary: `--since-days` is **off by default**, because setting it does
reintroduce a cutoff window. If you use it on a busy card, keep it generous.

Side benefit: building the items directly also avoids blinkpy's
`_names_table` filter, which silently drops manifest clips whose camera name
doesn't match a currently-known camera.

---

## Card-side deletion

```powershell
.\.venv\Scripts\python.exe blink_backup.py verify-delete
```

This is a real experiment, not a dry run. It:

1. Requests a fresh manifest and records it.
2. Picks the **oldest clip that already has a verified local copy on this PC**
   (or `--clip-id N` to choose). It will refuse to run if nothing has been
   downloaded yet.
3. POSTs the delete, captures the command id, polls the command to completion,
   and prints the raw command status.
4. Waits `--settle` seconds (default 25) and requests a **brand-new** manifest
   (new `manifest_id`, not a cached one).
5. Reports whether the clip is gone — checked both by `camera|time|size` and by
   clip id — plus the before/after clip count and total bytes.
6. Writes a verdict to `delete_verdict.json` and full detail to `diag\`.

Exit code 0 means deletion works; 3 means it doesn't.

### What's known about this, and what isn't

[blinkpy #970](https://github.com/fronzbot/blinkpy/issues/970) ("Videos do not
delete from sync module local storage") is **open since July 2024**. Reading the
code and the issue thread:

- blinkpy's `LocalStorageMediaItem.delete_video()` POSTs
  `.../local_storage/manifest/<mid>/clip/delete/<clipid>` with `json=False`,
  looks only at the raw HTTP status, and returns `True` on 200.
- The maintainer (`fronzbot`) says he has no local storage hardware and can't
  test it, and flagged two separate problems: possibly the wrong endpoint, and a
  success log message that never checks anything.
- A reporter (`mmraz3`) found the endpoint returns **200 with a fresh `id` every
  time, for any clip id, including random made-up ones**, and the clip stays
  visible in the Blink app.

That last detail is the tell: every other sync-module endpoint in this family is
an **asynchronous command** — POST returns `{"id": ..., "network_id": ...}`
immediately and you then poll `/network/<nid>/command/<id>` for
`complete: true`. `api.request_local_storage_manifest` and
`api.request_local_storage_clip` both do exactly that via
`api.wait_for_command()`. `delete_video()` is the one that **doesn't** — so its
200 means "command queued", not "clip deleted", and it would return `True` even
if the sync module then rejected the work.

So this script's `delete_from_card()` does it properly: parses the command id,
runs `wait_for_command()`, and fetches the final command status. That may be
enough to make deletes stick, or it may just reveal the command failing. **I
could not determine which**, for the reason in the next section.

### Verdict: not yet determined — you need to run it

I did not test this against hardware and I'm not going to guess. Two hard
blockers:

1. It needs your Blink credentials and a live 2FA code, which only you can
   supply.
2. The sandbox I can execute code in has no network route to Blink's API
   (`api.oauth.blink.com` and `rest*.immedia-semi.com` are both blocked at the
   proxy), so even with credentials I couldn't reach the module.

What I *did* verify is the logic, offline, against a fake Blink API:

```powershell
.\.venv\Scripts\python.exe selftest.py
```

All checks pass. Among them: `verify-delete` correctly reports
**DOES NOT WORK** when the fake API mimics issue #970 (accepts the POST with a
200 + command id and changes nothing), and correctly reports **WORKS** when the
clip really disappears. So the test will give you a true answer either way; it
cannot be fooled by a 200.

**Run `verify-delete` and read the verdict.** It deletes one clip you already
have a local copy of, so the worst case is losing one card-side copy of a clip
that is safely on your PC.

- **If it says WORKS** → `prune` is unlocked, see below.
- **If it says DOES NOT WORK** → then, plainly: the download half of this works
  and the card-side delete half does not, and there is no known working
  card-delete API. `prune` will refuse to run, because a prune that silently
  no-ops while marking clips "deleted" is worse than no prune. And since the XR
  does **not** self-prune local storage (see below), your options are then all
  manual: delete clips in the Blink app, reformat the card from the app's Local
  Storage screen (after a `backup` run, since that erases everything), or pull
  the card. Keep `backup` scheduled either way so the PC copy is always ahead of
  whatever you erase.

### Pruning the card (opt-in, gated on the verdict)

```powershell
# dry run — lists what it would delete, deletes nothing
.\.venv\Scripts\python.exe blink_backup.py prune --older-than-days 14

# for real
.\.venv\Scripts\python.exe blink_backup.py prune --confirm --older-than-days 14
```

Safety rules, all enforced in code:

- Refuses to run unless `delete_verdict.json` says deletion works
  (`--force` overrides, with a warning).
- A clip is eligible **only** if it's in `state.json` with a recorded file
  **and** that file still exists on disk with non-zero size. No local copy, no
  delete.
- Default `--older-than-days 7`; `--max N` caps deletes per run.
- After the batch it re-reads the manifest and reports how many actually
  disappeared, rather than trusting the 200s.
- **`prune` never touches the PC archive.** Only the separate, opt-in `compact`
  command thins the archive.

---

## Compacting old months

```powershell
# dry run: shows per-month sizes before/after, changes nothing
.\.venv\Scripts\python.exe blink_backup.py compact

# for real
.\.venv\Scripts\python.exe blink_backup.py compact --confirm
```

**This permanently deletes clips from your PC archive.** It is the only command
that does. It is a dry run unless `--confirm` is given, and it needs `ffmpeg` and
`ffprobe` on your PATH (it uses NVENC if available, otherwise libx265).

For each month that ended more than `--keep-days` (default 60) ago it:

1. builds one silent 720p timelapse per camera (`timelapse_<Camera>.mp4`);
2. keeps, re-encoded to silent 720p HEVC, the first clip of each "event" (no clip
   from that camera in the previous `--event-gap` seconds) and any clip within
   `--door-window` seconds of a door-camera clip (see `BLINK_DOOR_CAMERAS`);
3. deletes every other clip, capping the month at `--month-cap-mb`;
4. writes `compact_manifest.json` in the month folder listing every original clip.

Nothing is deleted until the replacements are encoded and verified with
`ffprobe`; an interrupted run is finished from its manifest on the next run.
Compacted clips are recorded in `state.json` so `backup` does not download them
again. Anything under `archive\keep\` and the newest `--keep-days` are never
touched. Try it on one month first with `--month 26-03`.

---

## Free space and self-pruning

**Self-pruning: no — and this is the opposite of what the premise for this
project assumed, so it matters.**

I checked Blink's own docs. The "when the storage limit is reached, the oldest
clips are deleted to make room for new clips" sentence in the
[Sync Module XR FAQ](https://support.blinkforhome.com/sync-module-xr-faq) is
**about the 7,200-second cloud allowance for legacy cameras** (XT, XT2, Indoor
1st Gen) — it sits inside the paragraph saying those cameras don't support Local
Storage at all. It is not a statement about the microSD card.

What Blink actually documents for local storage
([Troubleshooting a USB drive or MicroSD card](https://support.blinkforhome.com/933140)):

- When the card fills, the Sync Module status goes to **"Local storage full"**
  and the app shows **"MicroSD Card Full"**.
- The remedies listed are all manual: delete unnecessary clips, reformat the
  card (erases everything), transfer files off, or swap cards. No mention of
  automatic overwriting.
- **If free space drops below 375 MB, it stops saving Local Storage clips and
  Clip Backups.** It doesn't make room — it stops recording to the card.

So a full card is a real failure mode, not a rolling buffer. If `verify-delete`
says card deletion doesn't work, you do need a manual step (app-side delete or
reformat) on some schedule; `backup` alone will not keep the card from filling.

**Free space / clip count via the API:** the clip count and the sum of the
per-clip `size` fields in the manifest are reliable, and `status` prints both.
A genuine free-space or total-capacity number is a different matter — blinkpy
exposes only `local_storage_enabled`, `local_storage_compatible` and
`local_storage_status` from the homescreen payload, and nothing about capacity.
Rather than assert what Blink returns, `status` scans the raw homescreen
sync-module entry and the manifest response for any field matching
`storage|space|free|capacity|used|total|size|card|disk|clip`, prints what it
finds, and dumps both raw responses to `diag\`. Run it and you'll see exactly
what your account/firmware exposes — if there's a capacity field there, it will
show up in that list.

---

## Files

| File | Purpose |
|---|---|
| `blink_backup.py` | the tool: `auth`, `status`, `backup`, `verify-delete`, `prune` |
| `selftest.py` | offline logic tests against a fake Blink API |
| `setup.ps1` | create `.venv`, install blinkpy |
| `run-backup.ps1` | Task Scheduler wrapper with logging |
| `blink_creds.json` | tokens (no password). **Secret.** gitignored |
| `state.json` | which clips have been downloaded |
| `delete_verdict.json` | result of `verify-delete`; gates `prune` |
| `compact.py` | the `compact` command (opt-in; needs `ffmpeg` and `ffprobe` on PATH) |
| `archive\` | your clips. Only `compact --confirm` ever deletes from it |
| `diag\` | raw API responses, for inspection |
| `logs\` | scheduled-run logs |

## Troubleshooting

- **"Sync module never accepted a manifest request"** — the module is busy
  (usually writing a clip) or offline. The script already backs off and retries
  6 times; just run it again.
- **Clips download as 0 bytes / HTTP 404 on GET** — the clip upload from module
  to cloud hadn't finished. The download retries with backoff; failures aren't
  recorded as done, so the next run picks them up.
- **Asked for a 2FA code again** — the refresh token expired or was revoked. Run
  `auth` again. It reuses the saved `hardware_id`, which makes Blink less likely
  to treat the PC as a new device.
- **Multiple sync modules** — pass `--sync "Name"`. `status` lists the names.
- **More detail** — add `--log-level DEBUG` before the subcommand, e.g.
  `python blink_backup.py --log-level DEBUG backup`.
