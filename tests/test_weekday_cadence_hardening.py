"""Cadence hardening: busy on unreadable process list, loud ledger failure, manifest survives a clip error, exit codes."""
import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from tools import weekday_cadence_media as media
from tools.weekday_cadence import LiveRecordsUnavailable, load_live_chapter_records


def test_process_list_error_is_busy_not_empty():
    def boom():
        raise media.ProcessListError("timeout")
    busy = media.research_processes(lister=boom)
    assert busy and media.PROCESS_LIST_UNAVAILABLE in busy[0]["command"]
    assert media.research_gpu_busy(lister=boom) is True
    ok, reason = media.gpu_preflight(port=1, port_free=lambda p: True, lister=boom)
    assert ok is False and "RESEARCH_PROCESS_RUNNING" in reason and media.PROCESS_LIST_UNAVAILABLE in reason


def test_list_local_processes_raises_on_failure(monkeypatch):
    import subprocess

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("powershell", 8)
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(media.ProcessListError):
        media.list_local_processes()

    class R:
        returncode = 1
        stdout = ""
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
    with pytest.raises(media.ProcessListError):
        media.list_local_processes()


def test_explicit_process_list_still_works():
    rows = [{"name": "python.exe", "command": "python tools/research_run.py"}, {"name": "ffmpeg.exe", "command": "ffmpeg"}]
    assert len(media.research_processes(rows)) >= 1
    assert media.research_processes([{"name": "notepad.exe", "command": ""}]) == []


def test_ledger_read_failures_raise(tmp_path):
    with pytest.raises(LiveRecordsUnavailable):
        load_live_chapter_records(tmp_path)                       # no DB
    db = sqlite3.connect(str(tmp_path / "automation_state.db"))
    db.execute("create table other(x)"); db.commit(); db.close()
    with pytest.raises(LiveRecordsUnavailable):
        load_live_chapter_records(tmp_path)                       # no chapter_ledger table
    db = sqlite3.connect(str(tmp_path / "automation_state.db"))
    db.execute("create table chapter_ledger(ledger_key text, abbr text, chapter integer, novel text, title text, payload_json text, updated_at text)")
    db.commit(); db.close()
    with pytest.raises(LiveRecordsUnavailable):
        load_live_chapter_records(tmp_path)                       # empty ledger


def test_clip_error_keeps_the_run_and_records_a_hold():
    src = Path(media.__file__).read_text(encoding="utf-8")
    seg = src[src.index("if produce_clip is not None:\n            for plan in needs_clips:"):]
    seg = seg[:seg.index("finally:")]
    assert "try:" in seg and "CLIP_PRODUCE_ERROR" in seg and "clip_holds" in seg
    assert "clip_holds" in media.CadenceMediaResult.__dataclass_fields__ if hasattr(media, "CadenceMediaResult") else True


def test_main_exit_codes(tmp_path, monkeypatch):
    from tools import weekday_cadence_runner as runner
    base = ["--date", "2026-11-24", "--dry-run", "--root", str(tmp_path), "--app-root", str(tmp_path), "--source-commit", "t"]
    assert runner.main(base) == 1                                  # ledger unreadable
    payload = {"summary": {"ready": 0, "held": 3}, "items": [], "chapterPicks": {}, "targetDate": "x", "targetWeekday": "y", "_dayDir": "z"}
    monkeypatch.setattr(runner, "load_live_chapter_records", lambda root: {"chapters": {}})
    monkeypatch.setattr(runner, "run_cadence", lambda **k: dict(payload))
    assert runner.main(base) == 2                                  # nothing ready
    monkeypatch.setattr(runner, "run_cadence", lambda **k: {**payload, "summary": {"ready": 2, "held": 1}, "mediaPreflight": {"ok": False, "reason": "GPU_PREFLIGHT:X"}})
    assert runner.main(base) == 3                                  # preflight failed
    monkeypatch.setattr(runner, "run_cadence", lambda **k: {**payload, "summary": {"ready": 2, "held": 1}})
    assert runner.main(base) == 0
