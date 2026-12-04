import inspect

import app


def test_dry_run_is_always_allowed(monkeypatch):
    monkeypatch.delenv(app.DAILY_CHAPTER_GENERATION_SWITCH, raising=False)
    assert app.daily_chapter_generation_refusal(True) is None


def test_generation_refused_by_default_with_clear_message(monkeypatch):
    monkeypatch.delenv(app.DAILY_CHAPTER_GENERATION_SWITCH, raising=False)
    body = app.daily_chapter_generation_refusal(False)
    assert body["ok"] is False and body["workflowStatus"] == "GENERATION_DISABLED"
    assert "ALLOW_DAILY_CHAPTER_GENERATION=1" in body["error"] and "dryRun:false" in body["error"]


def test_switch_values(monkeypatch):
    for value in ("1", "true", "YES"):
        monkeypatch.setenv(app.DAILY_CHAPTER_GENERATION_SWITCH, value)
        assert app.daily_chapter_generation_refusal(False) is None
    for value in ("", "0", "no", "false"):
        monkeypatch.setenv(app.DAILY_CHAPTER_GENERATION_SWITCH, value)
        assert app.daily_chapter_generation_refusal(False) is not None


def test_both_http_entry_points_use_the_guard_and_answer_409():
    source = inspect.getsource(app.Handler)
    assert source.count("daily_chapter_generation_refusal(") == 2
    assert source.count("self.send_json(_refusal, 409)") == 2
