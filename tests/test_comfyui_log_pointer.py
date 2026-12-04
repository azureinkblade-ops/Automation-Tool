"""The ComfyUI log resolver prefers the current-log pointer and fails closed if its target is missing. No GPU."""
from pathlib import Path

import pytest

import tools.image_pipeline_v2_execution as ex


def _dir(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.delenv(ex.COMFYUI_LOG_PATH_ENV, raising=False)
    monkeypatch.setattr(ex, "COMFYUI_LOG_DIR_DEFAULT", log_dir)
    return log_dir


def _pointer(log_dir, target: Path):
    (log_dir / ex.COMFYUI_CURRENT_LOG_POINTER_NAME).write_text(str(target), encoding="utf-8")


def test_pointer_is_preferred_over_a_newer_err_log(tmp_path, monkeypatch):
    log_dir = _dir(tmp_path, monkeypatch)
    current = log_dir / "comfyui-20200101-000000.err.log"
    current.write_text("current\n", encoding="utf-8")
    newer = log_dir / "comfyui-20991231-235959.err.log"
    newer.write_text("newer leftover\n", encoding="utf-8")
    newer.touch()
    _pointer(log_dir, current)
    assert ex.resolve_comfyui_log_path() == current


def test_missing_pointer_target_fails_closed_and_does_not_use_newest_fallback(tmp_path, monkeypatch):
    log_dir = _dir(tmp_path, monkeypatch)
    leftover = log_dir / "comfyui-20200101-000000.err.log"
    leftover.write_text("stale leftover\n", encoding="utf-8")
    missing = log_dir / "comfyui-gone.err.log"
    _pointer(log_dir, missing)
    with pytest.raises(ex.V2ComfyUILogMissing, match="points at missing"):
        ex.resolve_comfyui_log_path()
    client = ex.HttpComfyUIExecutionClient()
    monkeypatch.setattr(client, "_post", lambda path, payload, **kw: ({"prompt_id": "P1"}, 200))
    with pytest.raises(ex.V2ComfyUILogMissing, match="fail closed"):
        client.submit_workflow({"1": {}})


def test_empty_pointer_fails_closed(tmp_path, monkeypatch):
    log_dir = _dir(tmp_path, monkeypatch)
    (log_dir / "comfyui-20200101-000000.err.log").write_text("leftover\n", encoding="utf-8")
    (log_dir / ex.COMFYUI_CURRENT_LOG_POINTER_NAME).write_text("  \n", encoding="utf-8")
    with pytest.raises(ex.V2ComfyUILogMissing, match="empty"):
        ex.resolve_comfyui_log_path()


def test_newest_err_log_is_used_when_there_is_no_pointer(tmp_path, monkeypatch):
    log_dir = _dir(tmp_path, monkeypatch)
    older = log_dir / "comfyui-20200101-000000.err.log"
    older.write_text("old\n", encoding="utf-8")
    newer = log_dir / "comfyui-20200102-000000.err.log"
    newer.write_text("new\n", encoding="utf-8")
    assert ex.resolve_comfyui_log_path() == newer


def test_manual_env_override_outranks_the_pointer(tmp_path, monkeypatch):
    log_dir = _dir(tmp_path, monkeypatch)
    pointed = log_dir / "comfyui-pointed.err.log"
    pointed.write_text("pointer\n", encoding="utf-8")
    _pointer(log_dir, pointed)
    manual = tmp_path / "manual.err.log"
    manual.write_text("manual\n", encoding="utf-8")
    monkeypatch.setenv(ex.COMFYUI_LOG_PATH_ENV, str(manual))
    assert ex.resolve_comfyui_log_path() == manual


def test_explicit_path_outranks_env_and_pointer(tmp_path, monkeypatch):
    log_dir = _dir(tmp_path, monkeypatch)
    pointed = log_dir / "comfyui-pointed.err.log"
    pointed.write_text("pointer\n", encoding="utf-8")
    _pointer(log_dir, pointed)
    monkeypatch.setenv(ex.COMFYUI_LOG_PATH_ENV, str(pointed))
    explicit = tmp_path / "explicit.err.log"
    assert ex.resolve_comfyui_log_path(explicit) == explicit


def test_launcher_does_not_freeze_comfyui_log_path_to_a_specific_file():
    text = Path("scripts/launch_automation_tool.ps1").read_text(encoding="utf-8")
    assert "$env:COMFYUI_LOG_PATH =" not in text
    assert "latestErr" not in text
    assert "comfyui.current.err.log.path" in text


def test_invalid_utf8_pointer_fails_closed(tmp_path, monkeypatch):
    log_dir = _dir(tmp_path, monkeypatch)
    (log_dir / 'comfyui-20200101-000000.err.log').write_text('leftover\n', encoding='utf-8')
    (log_dir / ex.COMFYUI_CURRENT_LOG_POINTER_NAME).write_bytes(b'\xff\xfe\x00not-utf8')
    with pytest.raises(ex.V2ComfyUILogMissing, match='valid UTF-8'):
        ex.resolve_comfyui_log_path()


def test_pointer_targeting_a_directory_fails_closed_and_does_not_fall_back(tmp_path, monkeypatch):
    log_dir = _dir(tmp_path, monkeypatch)
    leftover = log_dir / 'comfyui-20200101-000000.err.log'
    leftover.write_text('leftover\n', encoding='utf-8')
    target_dir = log_dir / 'not-a-log'
    target_dir.mkdir()
    _pointer(log_dir, target_dir)
    with pytest.raises(ex.V2ComfyUILogMissing, match='directory'):
        ex.resolve_comfyui_log_path()

