"""V2 SDXL wait_for_completion defaults to 180s (fail-closed). No GPU."""
import time

import pytest

import tools.image_pipeline_v2_execution as ex


def test_default_wait_budget_is_180_seconds(monkeypatch):
    monkeypatch.delenv(ex.V2_WAIT_MAX_SECONDS_ENV, raising=False)
    assert ex.V2_WAIT_MAX_SECONDS_DEFAULT == 180.0
    assert ex.resolve_v2_wait_max_seconds() == 180.0
    assert ex.V2ExecutionContext().max_poll_seconds == 180.0


def test_env_override_is_honored(monkeypatch):
    monkeypatch.setenv(ex.V2_WAIT_MAX_SECONDS_ENV, "240")
    assert ex.resolve_v2_wait_max_seconds() == 240.0
    monkeypatch.setenv(ex.V2_WAIT_MAX_SECONDS_ENV, "90.5")
    assert ex.resolve_v2_wait_max_seconds() == 90.5


def test_explicit_argument_wins_over_env(monkeypatch):
    monkeypatch.setenv(ex.V2_WAIT_MAX_SECONDS_ENV, "240")
    assert ex.resolve_v2_wait_max_seconds(12) == 12.0


@pytest.mark.parametrize("bad", ["", "abc", "0", "-1", "nan", "inf", "-inf", "NaN"])
def test_invalid_or_non_positive_env_falls_back_to_180(monkeypatch, bad):
    monkeypatch.setenv(ex.V2_WAIT_MAX_SECONDS_ENV, bad)
    assert ex.resolve_v2_wait_max_seconds() == 180.0


@pytest.mark.parametrize("bad", [0, -5, float("nan"), float("inf"), float("-inf"), "nope"])
def test_invalid_explicit_value_falls_back_to_180(bad):
    assert ex.resolve_v2_wait_max_seconds(bad) == 180.0


def _client_with_log(tmp_path, monkeypatch, history=None):
    log = tmp_path / "comfyui-test.err.log"
    log.write_text("got prompt\n", encoding="utf-8")
    client = ex.HttpComfyUIExecutionClient(log_path=log)
    monkeypatch.setattr(client, "_post", lambda path, payload, **kw: ({"prompt_id": "P1"}, 200))
    entry = history if history is not None else {}
    monkeypatch.setattr(client, "_get", lambda path: {"P1": entry} if entry else {})
    return client, log


def test_wait_still_fails_closed_with_a_short_explicit_timeout(tmp_path, monkeypatch):
    client, _ = _client_with_log(tmp_path, monkeypatch)
    start = time.monotonic()
    with pytest.raises(ex.V2ExecutionTimeout, match="timed out"):
        client.wait_for_completion("P-timeout", poll_interval=0.05, max_seconds=0.2)
    assert time.monotonic() - start < 2.0


def test_wait_without_max_seconds_uses_the_resolved_180s_default(tmp_path, monkeypatch):
    """execute_v2 / materialize_v2_promo call wait_for_completion(prompt_id) with no max_seconds."""
    monkeypatch.delenv(ex.V2_WAIT_MAX_SECONDS_ENV, raising=False)
    client, log = _client_with_log(tmp_path, monkeypatch)
    seen = []
    real = ex.resolve_v2_wait_max_seconds

    def wrapped(explicit=None):
        value = real(explicit)
        seen.append((explicit, value))
        return 0.05

    monkeypatch.setattr(ex, "resolve_v2_wait_max_seconds", wrapped)
    client.submit_workflow({"1": {}})
    with pytest.raises(ex.V2ExecutionTimeout):
        client.wait_for_completion("P1", poll_interval=0.01)
    assert seen and seen[0] == (None, 180.0)


def test_execute_v2_passes_context_max_poll_seconds_to_the_client(tmp_path):
    class _Res:
        workflow = {"1": {}}
        provenance = {"pipeline": "main_posts"}

    class _Client:
        def __init__(self):
            self.seen = None
        def health_check(self):
            return True
        def submit_workflow(self, workflow):
            return "P1"
        def wait_for_completion(self, prompt_id, *, max_seconds=None):
            self.seen = (prompt_id, max_seconds)
        def retrieve_output(self, prompt_id):
            return b"\x89PNG\r\n\x1a\n" + b"x" * 16
        def free_models(self):
            return {"status_code": 200, "body": {}}

    client = _Client()
    ctx = ex.V2ExecutionContext(required_vram_bytes=1, max_poll_seconds=180.0)
    target = tmp_path / "out.png"
    ex.execute_v2("main_posts", _Res(), target, client=client, ctx=ctx, gpu_metrics=None)
    assert client.seen == ("P1", 180.0)


def test_wait_fails_closed_when_no_comfyui_log_is_found(tmp_path, monkeypatch):
    monkeypatch.delenv(ex.COMFYUI_LOG_PATH_ENV, raising=False)
    monkeypatch.setattr(ex, "COMFYUI_LOG_DIR_DEFAULT", tmp_path / "no-such-logs")
    client = ex.HttpComfyUIExecutionClient()
    monkeypatch.setattr(client, "_post", lambda path, payload, **kw: ({"prompt_id": "P1"}, 200))
    with pytest.raises(ex.V2ComfyUILogMissing, match="fail closed"):
        client.submit_workflow({"1": {}})
