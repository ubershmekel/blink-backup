#!/usr/bin/env python3
"""
blink_tray.py - system tray icon showing last backup status.

Green  = last run succeeded (or never run yet).
Red    = last run failed.
Yellow = status.json is stale (no run in >25 hours).

Left-click  → open the log file in the default viewer.
Right-click → menu with last-run summary + Quit.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from PIL import Image, ImageDraw
import pystray

HERE = Path(__file__).resolve().parent
STATUS_FILE = HERE / "status.json"
POLL_INTERVAL = 60  # seconds between status.json checks


def _make_icon(color: str) -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, size - 4, size - 4], fill=color, outline="white", width=3)
    return img


ICON_GREEN  = _make_icon("#22c55e")
ICON_RED    = _make_icon("#ef4444")
ICON_YELLOW = _make_icon("#eab308")
ICON_GREY   = _make_icon("#6b7280")


def read_status() -> dict:
    try:
        with open(STATUS_FILE, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def choose_icon(status: dict) -> Image.Image:
    if not status:
        return ICON_GREY
    ran_at = status.get("ran_at")
    if ran_at:
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(ran_at)
            if age > timedelta(hours=25):
                return ICON_YELLOW
        except ValueError:
            pass
    return ICON_GREEN if status.get("ok") else ICON_RED


def build_tooltip(status: dict) -> str:
    if not status:
        return "Blink Backup — never run"
    ran_at = status.get("ran_at", "?")
    try:
        ran_at = datetime.fromisoformat(ran_at).astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        pass
    state = "OK" if status.get("ok") else "FAILED"
    summary = status.get("summary", "")
    # pystray tooltip max ~63 chars on Windows
    line = f"Blink Backup {state} — {ran_at}"
    return line[:63]


def open_log(status: dict) -> None:
    log = status.get("log") or str(HERE / "logs")
    try:
        os.startfile(log)
    except Exception:
        subprocess.Popen(["explorer", str(HERE / "logs")])


def make_menu(status: dict, icon_ref: list) -> pystray.Menu:
    ran_at = status.get("ran_at", "never")
    try:
        ran_at = datetime.fromisoformat(ran_at).astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        pass

    state = "✅ OK" if status.get("ok") else ("⚠️ FAILED" if status else "⬜ Never run")
    summary = status.get("summary", "")

    def on_open_log(icon, item):
        open_log(status)

    def on_open_logs_folder(icon, item):
        os.startfile(str(HERE / "logs"))

    def on_open_backup(icon, item):
        from blink_backup import DEFAULT_ARCHIVE
        os.startfile(str(DEFAULT_ARCHIVE))

    def on_quit(icon, item):
        icon.stop()

    items = [
        pystray.MenuItem(f"{state}  —  {ran_at}", None, enabled=False),
    ]
    if summary:
        if status.get("ok"):
            lines = [s.split(" Archive:")[0] for s in summary.split(" | ")[-1:]]
        else:
            lines = [summary[i:i+60] for i in range(0, min(len(summary), 180), 60)]
        for line in lines:
            items.append(pystray.MenuItem(line, None, enabled=False))
    items += [
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open backup folder", on_open_backup),
        pystray.MenuItem("Open latest log", on_open_log),
        pystray.MenuItem("Open logs folder", on_open_logs_folder),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    ]
    return pystray.Menu(*items)


def main() -> None:
    status = read_status()
    icon_ref: list = []

    icon = pystray.Icon(
        name="blink_backup",
        icon=choose_icon(status),
        title=build_tooltip(status),
        menu=make_menu(status, icon_ref),
    )
    icon_ref.append(icon)

    def poll():
        while True:
            time.sleep(POLL_INTERVAL)
            new_status = read_status()
            icon.icon = choose_icon(new_status)
            icon.title = build_tooltip(new_status)
            icon.menu = make_menu(new_status, icon_ref)

    t = threading.Thread(target=poll, daemon=True)
    t.start()

    icon.run()


if __name__ == "__main__":
    main()
