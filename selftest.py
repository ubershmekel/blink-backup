#!/usr/bin/env python3
"""
Offline self-test for blink_backup.py.

Runs the real backup / verify-delete / prune code paths against a fake Blink
API, so the logic can be checked without touching a real account or card.
This proves the control flow and the state bookkeeping. It CANNOT tell you
whether card-side deletion works on real hardware - only `verify-delete`
against the actual sync module can do that.

Run:  python selftest.py
"""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import json
import shutil
import sys
import tempfile
from pathlib import Path

from blinkpy import api

import blink_backup as bb

FAILURES: list[str] = []
_command_ids = itertools.count(9000)
_manifest_ids = itertools.count(500)


def check(label: str, condition: bool, extra: str = "") -> None:
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f"  ({extra})" if extra else ""))
    if not condition:
        FAILURES.append(label)


class FakeUrls:
    base_url = "https://fake.immedia-semi.com"


class FakeSync:
    def __init__(self):
        self.network_id = 111
        self.sync_id = 222
        self.serial = "FAKE123"
        self.status = "online"
        self._version = "1.0.0"
        self.cameras = {"Front": object()}
        self.local_storage = True
        self._local_storage = {
            "compatible": True,
            "enabled": True,
            "status": True,
        }


class FakeBlink:
    def __init__(self, card: "FakeCard"):
        self.card = card
        self.urls = FakeUrls()
        self.account_id = 777
        self.sync = {"Home": FakeSync()}
        self.homescreen = {
            "sync_modules": [
                {
                    "id": 222,
                    "local_storage_enabled": True,
                    "local_storage_compatible": True,
                    "local_storage_status": "active",
                    "total_storage_size": 32000000000,
                    "free_storage_size": 12000000000,
                }
            ]
        }

        class _Auth:
            region_id = "u123"
            login_attributes = {"token": "t", "hardware_id": "h", "password": "SECRET"}

        self.auth = _Auth()


class FakeResponse:
    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    async def read(self):
        return self._body


class FakeCard:
    """A fake microSD card full of clips."""

    def __init__(self, delete_mode="works"):
        # delete_mode: "works" | "noop" (accepts the POST, changes nothing)
        self.delete_mode = delete_mode
        self.clips: list[dict] = []
        self.manifest_id = None
        self.delete_calls: list[int] = []

    def add(self, clip_id, camera, created_at, size=1000):
        self.clips.append(
            {
                "id": clip_id,
                "camera_name": camera,
                "created_at": created_at,
                "size": size,
            }
        )

    # --- patched blinkpy.api surface -------------------------------------
    async def request_local_storage_manifest(self, blink, network, sync_id):
        return {"id": next(_command_ids), "network_id": network}

    async def get_local_storage_manifest(self, blink, network, sync_id, request_id):
        self.manifest_id = next(_manifest_ids)
        return {
            "version": "1.0",
            "manifest_id": self.manifest_id,
            "sync_module_id": sync_id,
            "clips": [dict(c) for c in self.clips],
        }

    async def http_post(self, blink, url, **kwargs):
        if "/clip/delete/" in url:
            clip_id = int(url.rsplit("/", 1)[-1])
            self.delete_calls.append(clip_id)
            if self.delete_mode == "works":
                self.clips = [c for c in self.clips if int(c["id"]) != clip_id]
            # "noop" mode: the API answers 200 with a command id and does nothing,
            # which is exactly what blinkpy issue #970 describes.
            return {"id": next(_command_ids), "network_id": 111}
        if "/clip/request/" in url:
            return {"id": next(_command_ids), "network_id": 111}
        return {"id": next(_command_ids), "network_id": 111}

    async def http_get(self, blink, url, **kwargs):
        clip_id = int(url.rsplit("/", 1)[-1])
        for clip in self.clips:
            if int(clip["id"]) == clip_id:
                return FakeResponse(200, b"MP4DATA" * 10)
        return FakeResponse(404)

    async def wait_for_command(self, blink, json_data):
        return True

    async def request_command_status(self, blink, network, command_id):
        return {"complete": True, "status_code": 908, "commands": []}


def install(card: FakeCard, blink: FakeBlink, monkey: list):
    """Patch blinkpy.api and blink_backup.connect; record originals."""
    for name in (
        "request_local_storage_manifest",
        "get_local_storage_manifest",
        "http_post",
        "http_get",
        "wait_for_command",
        "request_command_status",
    ):
        monkey.append((api, name, getattr(api, name)))
        setattr(api, name, getattr(card, name))

    async def fake_connect(session, creds_path):
        return blink

    monkey.append((bb, "connect", bb.connect))
    bb.connect = fake_connect


def restore(monkey: list):
    for obj, name, original in monkey:
        setattr(obj, name, original)


def run(argv, workdir: Path, extra=()):
    args = bb.build_parser().parse_args(
        [
            "--creds",
            str(workdir / "creds.json"),
            "--state",
            str(workdir / "state.json"),
            "--archive",
            str(workdir / "archive"),
            "--log-level",
            "ERROR",
            *argv,
            *extra,
        ]
    )
    return asyncio.run(bb.HANDLERS[args.command](args))


def iso(minutes_ago: int) -> str:
    return (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)
    ).isoformat()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="blinkbackup-selftest-"))
    bb.VERDICT_FILE = workdir / "delete_verdict.json"
    bb.DIAG_DIR = workdir / "diag"
    state_path = workdir / "state.json"
    archive = workdir / "archive"

    card = FakeCard()
    blink = FakeBlink(card)
    monkey: list = []
    install(card, blink, monkey)

    try:
        print("1. helpers")
        creds = workdir / "creds.json"
        bb.write_creds(blink, creds)
        saved = json.loads(creds.read_text())
        check("write_creds strips the password", "password" not in saved, str(saved))
        check("write_creds keeps the token", saved.get("token") == "t")

        print("\n2. first backup downloads everything on the card")
        card.add(101, "Front", iso(600))
        card.add(102, "Front", iso(300))
        card.add(103, "Back", iso(60))
        rc = run(["backup"], workdir)
        files = sorted(p.name for p in archive.rglob("*.mp4"))
        check("exit code 0", rc == 0, f"rc={rc}")
        check("3 files downloaded", len(files) == 3, str(files))
        check(
            "archive is year/month nested",
            all(len(p.relative_to(archive).parts) == 3 for p in archive.rglob("*.mp4")),
        )
        state = json.loads(state_path.read_text())
        check("3 clips recorded in state", len(state["clips"]) == 3)

        print("\n3. second backup is a no-op (no re-downloads)")
        before = {p: p.stat().st_mtime_ns for p in archive.rglob("*.mp4")}
        rc = run(["backup"], workdir)
        after = {p: p.stat().st_mtime_ns for p in archive.rglob("*.mp4")}
        check("exit code 0", rc == 0)
        check("no files rewritten", before == after)
        check("still 3 files", len(after) == 3)

        print("\n4. REGRESSION for blinkpy #1314: a clip that appears late")
        # Clip 104 was recorded BEFORE clip 103 but was still being written when
        # the earlier manifests were built, so it only shows up now. blinkpy's
        # high-water-timestamp logic would skip this forever.
        card.add(104, "Front", iso(120))
        rc = run(["backup"], workdir)
        files = sorted(p.name for p in archive.rglob("*.mp4"))
        check("late-appearing older clip was picked up", len(files) == 4, str(files))
        check("it is clip 104", any("_104.mp4" in f for f in files), str(files))

        print("\n5. a missing local file is re-downloaded")
        victim = next(p for p in archive.rglob("*_101.mp4"))
        victim.unlink()
        rc = run(["backup"], workdir)
        check("file restored", victim.exists())
        check("still 4 files", len(list(archive.rglob("*.mp4"))) == 4)

        print("\n6. status runs and surfaces storage fields")
        rc = run(["status"], workdir)
        check("exit code 0", rc == 0, f"rc={rc}")

        print("\n7. verify-delete when deletion really works")
        card.delete_mode = "works"
        rc = run(["verify-delete", "--settle", "0"], workdir)
        verdict = json.loads(bb.VERDICT_FILE.read_text())
        check("exit code 0", rc == 0, f"rc={rc}")
        check("verdict says deletion works", verdict["card_delete_works"] is True)
        check("a delete was actually issued", len(card.delete_calls) == 1)
        check(
            "the oldest downloaded clip was targeted",
            verdict["target"]["clip_id"] == 101,
            str(verdict["target"]["clip_id"]),
        )
        check(
            "the PC archive was NOT pruned",
            len(list(archive.rglob("*.mp4"))) == 4,
            "archive must keep everything",
        )
        check("clip is gone from the card", len(card.clips) == 3)

        print("\n8. verify-delete when the API lies (issue #970 behaviour)")
        card.delete_mode = "noop"
        card.delete_calls.clear()
        rc = run(["verify-delete", "--settle", "0"], workdir)
        verdict = json.loads(bb.VERDICT_FILE.read_text())
        check("non-zero exit code", rc == 3, f"rc={rc}")
        check("verdict says deletion does NOT work", verdict["card_delete_works"] is False)
        check("delete was attempted", len(card.delete_calls) == 1)
        check("clip count unchanged on card", len(card.clips) == 3)
        check("PC archive untouched", len(list(archive.rglob("*.mp4"))) == 4)

        print("\n9. prune refuses to run on a negative verdict")
        try:
            rc = run(["prune", "--confirm", "--older-than-days", "0"], workdir)
            check("prune refused", False, f"it returned rc={rc}")
        except SystemExit as err:
            check("prune refused with an explanation", "does not work" in str(err))

        print("\n10. prune dry run then real prune on a positive verdict")
        card.delete_mode = "works"
        card.delete_calls.clear()
        bb.VERDICT_FILE.write_text(json.dumps({"card_delete_works": True}))
        clips_before = len(card.clips)
        rc = run(["prune", "--older-than-days", "0"], workdir)
        check("dry run exits 0", rc == 0, f"rc={rc}")
        check("dry run deleted nothing", not card.delete_calls)
        check("card unchanged", len(card.clips) == clips_before)

        rc = run(
            ["prune", "--confirm", "--older-than-days", "0", "--delay", "0", "--settle", "0"],
            workdir,
        )
        check("real prune exits 0", rc == 0, f"rc={rc}")
        check("all remaining clips pruned", len(card.clips) == 0, str(card.clips))
        check(
            "PC archive STILL has every clip",
            len(list(archive.rglob("*.mp4"))) == 4,
            "the archive must never be pruned",
        )
        state = json.loads(state_path.read_text())
        marked = sum(1 for c in state["clips"].values() if c.get("deleted_from_card"))
        check("state records card-side deletions", marked == 4, f"marked={marked}")

        print("\n11. prune never deletes a clip we have no local copy of")
        card.clips.clear()
        card.add(999, "Front", iso(5000))  # on the card, never downloaded
        card.delete_calls.clear()
        rc = run(
            ["prune", "--confirm", "--older-than-days", "0", "--delay", "0", "--settle", "0"],
            workdir,
        )
        check("nothing eligible", not card.delete_calls, str(card.delete_calls))
        check("undownloaded clip survives", len(card.clips) == 1)

        print("\n12. a clip re-listed under a new id and drifted KB size is not re-downloaded")
        when = iso(700)
        card.clips.clear()
        card.add(501, "Front", when, size=885)
        run(["backup"], workdir)
        card.clips.clear()
        card.add(502, "Front", when, size=886)
        run(["backup"], workdir)
        files = sorted(p.name for p in archive.rglob("*_50?.mp4"))
        check("only the first copy exists", files == [f for f in files if "_501" in f] and len(files) == 1, str(files))

        print("\n13. byte-identical re-listing beyond the KB tolerance is caught after download")
        card.clips.clear()
        card.add(503, "Front", when, size=890)
        run(["backup"], workdir)
        files = sorted(p.name for p in archive.rglob("*_50?.mp4"))
        check("new copy removed", len(files) == 1, str(files))
        state = json.loads(state_path.read_text())
        dup = [c for c in state["clips"].values() if c["clip_id"] == 503]
        check("recorded as duplicate", bool(dup) and dup[0].get("duplicate_of"), str(dup))

        print("\n14. different clips with the same KB size are both kept")
        card.clips.clear()
        card.add(601, "Front", iso(800), size=885)
        card.add(602, "Front", iso(900), size=885)
        run(["backup"], workdir)
        files = sorted(p.name for p in archive.rglob("*_60?.mp4"))
        check("both downloaded", len(files) == 2, str(files))

    finally:
        restore(monkey)
        shutil.rmtree(workdir, ignore_errors=True)

    print("\n" + "=" * 60)
    if FAILURES:
        print(f"{len(FAILURES)} CHECK(S) FAILED:")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
