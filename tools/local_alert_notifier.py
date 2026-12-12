"""Local notifier for grok-jobs/watchdog/ALERT.txt (zero Grok Bot usage).

Shows a Windows toast (PowerShell WinRT, no extra modules) when ALERT.txt has new content.
Deduplicated by a hash of the alert lines (the "checked" timestamp line is ignored): the same
alert repeats at most every --repeat-hours (default 12). A cleared alert resets the state.
No email/webhook channel is configured in the Automation Tool, so toast is the only channel.
Never reads secrets. --dry-run prints what it would show.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
WATCH = Path("grok-jobs") / "watchdog"
APP_ID = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"


def alert_body(text: str) -> str:
    keep = [ln.rstrip() for ln in text.splitlines()
            if ln.strip() and not ln.startswith("#") and not ln.startswith("Automation Tool alert, checked")]
    return "\n".join(keep).strip()


def _xml(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "''"))


def toast(title: str, body: str) -> None:
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null;"
        "$x = New-Object Windows.Data.Xml.Dom.XmlDocument;"
        "$x.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text>" + _xml(title) + "</text><text>"
        + _xml(body[:600]) + "</text></binding></visual></toast>');"
        "$t = [Windows.UI.Notifications.ToastNotification]::new($x);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('" + APP_ID + "').Show($t)"
    )
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                   capture_output=True, timeout=30, check=False,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def check(root: Path, *, repeat_hours: float = 12.0, now: float | None = None,
          send: Callable[[str, str], None] = toast, dry_run: bool = False) -> dict:
    now = time.time() if now is None else now
    alert = root / WATCH / "ALERT.txt"
    state_path = root / WATCH / "notifier_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    body = alert_body(alert.read_text(encoding="utf-8", errors="replace")) if alert.exists() else ""
    if not body:
        if state and not dry_run:
            state_path.write_text(json.dumps({}), encoding="utf-8")
        return {"sent": False, "reason": "NO_ALERT"}
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if state.get("hash") == digest and now - float(state.get("sent_at", 0)) < repeat_hours * 3600:
        return {"sent": False, "reason": "DUPLICATE", "hash": digest}
    if dry_run:
        return {"sent": False, "reason": "DRY_RUN", "would_show": body, "hash": digest}
    send("Automation Tool alert", body)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"hash": digest, "sent_at": now}), encoding="utf-8")
    return {"sent": True, "hash": digest}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Toast ALERT.txt changes (deduplicated).")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--repeat-hours", type=float, default=12.0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    print(json.dumps(check(Path(a.root), repeat_hours=a.repeat_hours, dry_run=a.dry_run)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
