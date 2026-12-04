"""Kohya LoRA pins for the Realistic / Main Posts registry and the fail-closed 'lora key not loaded' guard. No GPU."""
import hashlib
import json
from pathlib import Path

import pytest

import tools.image_pipeline_v2_execution as ex
import tools.realistic_pipeline_v2 as rp

MAIN_SHA = "D5D22D74E4D1669198C148BA36AA69D98BD231E36D6414578DF9310969FE85FF"
REAL_SHA = "9EE8DE743D68375F2DC4B27DD3ECCDB29CB1D5EAE178D5DC11F68E71B362B388"
LOG_LINE = "\x1b[1m\x1b[33m[WARNING]\x1b[0m lora key not loaded: unet.down_blocks.1.attentions.0.transformer_blocks.0.attn1.to_k.lora.down.weight"
GOOD_LOG = "got prompt\nloaded completely\nPrompt executed in 12.3 seconds\n"


def _asset(asset_id):
    return next(a for a in rp._APPROVED_REGISTRY if a.asset_id == asset_id)


# ----------------------------------------------------------------------------- pins
def test_realistic_posts_lora_is_the_kohya_file_with_pinned_sha():
    a = _asset("lora_realistic_posts")
    assert a.comfyui_reference == "realistic_posts/realistic_posts.kohya.safetensors"
    assert a.sha256 == REAL_SHA
    assert Path(a.canonical_path).name == "realistic_posts.kohya.safetensors"
    assert Path(a.canonical_path).parent.name == "realistic_posts"
    assert a.provisioned and a.pipeline_role == ("realistic",)


def test_main_posts_lora_is_the_kohya_file_with_pinned_sha():
    a = _asset("lora_main_posts")
    assert a.comfyui_reference == "main-posts/main-posts.kohya.safetensors"
    assert a.sha256 == MAIN_SHA
    assert Path(a.canonical_path).name == "main-posts.kohya.safetensors"
    assert a.provisioned and a.pipeline_role == ("main_posts",)


def test_no_diffusers_format_lora_reference_is_left_in_the_realistic_registry():
    for a in rp._APPROVED_REGISTRY:
        assert "pytorch_lora_weights" not in a.comfyui_reference
        assert "pytorch_lora_weights" not in a.canonical_path


def test_resolve_asset_checks_the_new_pins_against_injected_bytes():
    blob = b"kohya-bytes"
    sha = hashlib.sha256(blob).hexdigest().upper()
    with pytest.raises(rp.AssetResolutionError, match="SHA mismatch"):
        rp.resolve_asset("lora_realistic_posts", read_bytes=lambda p: blob)
    assert sha != REAL_SHA


@pytest.mark.parametrize("asset_id,expected", [("lora_realistic_posts", REAL_SHA), ("lora_main_posts", MAIN_SHA)])
def test_real_files_on_disk_match_the_pins_when_present(asset_id, expected):
    path = Path(_asset(asset_id).canonical_path)
    if not path.exists():
        pytest.skip("ComfyUI-Shared LoRA not on this machine")
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    assert h.hexdigest().upper() == expected


# ----------------------------------------------------------------------------- guard: pure functions
def test_find_lora_key_not_loaded_strips_ansi_and_is_case_insensitive():
    hits = ex.find_lora_key_not_loaded(GOOD_LOG, "x\n" + LOG_LINE + "\nLORA KEY NOT LOADED: other.key\n")
    assert len(hits) == 2 and hits[0].startswith("[WARNING] lora key not loaded: unet.down_blocks")
    assert ex.find_lora_key_not_loaded(GOOD_LOG, None, {"status": "success"}) == []


def test_find_in_a_json_response_with_escaped_newlines():
    entry = {"status": {"messages": [["execution_error", {"exception_message": "boom\nlora key not loaded: k"}]]}}
    assert ex.find_lora_key_not_loaded(entry)


def test_assert_raises_a_workflow_failure():
    with pytest.raises(ex.V2LoraKeyNotLoaded) as info:
        ex.assert_lora_keys_loaded("pid-1", GOOD_LOG, LOG_LINE)
    assert isinstance(info.value, ex.V2WorkflowFailure) and isinstance(info.value, ex.V2ExecutionError)
    assert "pid-1" in str(info.value)
    ex.assert_lora_keys_loaded("pid-2", GOOD_LOG)  # clean log passes


# ----------------------------------------------------------------------------- guard: client wiring on a sample log
def _client(tmp_path, monkeypatch, log_text, history_entry=None, write_before=""):
    log = tmp_path / "comfyui-test.err.log"
    log.write_text(write_before, encoding="utf-8")
    client = ex.HttpComfyUIExecutionClient(log_path=log)
    monkeypatch.setattr(client, "_post", lambda path, payload, **kw: ({"prompt_id": "P1"}, 200))
    entry = history_entry if history_entry is not None else {"status": {"status_str": "success"}, "outputs": {"9": {"images": [{"filename": "a.png"}]}}}
    monkeypatch.setattr(client, "_get", lambda path: {"P1": entry})
    return client, log


def test_client_fails_the_render_when_the_log_has_the_warning_after_submission(tmp_path, monkeypatch):
    client, log = _client(tmp_path, monkeypatch, "", write_before=LOG_LINE + "\n")   # an OLD warning before this prompt
    assert client.submit_workflow({"1": {}}) == "P1"
    with log.open("a", encoding="utf-8") as fh:
        fh.write("got prompt\n" + LOG_LINE + "\n")
    with pytest.raises(ex.V2LoraKeyNotLoaded):
        client.wait_for_completion("P1", poll_interval=0.01, max_seconds=2)


def test_client_ignores_warnings_logged_before_this_submission(tmp_path, monkeypatch):
    client, log = _client(tmp_path, monkeypatch, "", write_before=LOG_LINE + "\n")
    client.submit_workflow({"1": {}})
    with log.open("a", encoding="utf-8") as fh:
        fh.write(GOOD_LOG)
    client.wait_for_completion("P1", poll_interval=0.01, max_seconds=2)   # no exception


def test_client_fails_when_the_history_response_carries_the_warning(tmp_path, monkeypatch):
    entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}, "status": {"messages": [["note", {"text": LOG_LINE}]]}}
    client, _ = _client(tmp_path, monkeypatch, "", history_entry=entry)
    client.submit_workflow({"1": {}})
    with pytest.raises(ex.V2LoraKeyNotLoaded):
        client.wait_for_completion("P1", poll_interval=0.01, max_seconds=2)


def test_client_fails_closed_when_an_explicit_log_cannot_be_read(tmp_path, monkeypatch):
    client, log = _client(tmp_path, monkeypatch, "")
    client.submit_workflow({"1": {}})
    log.unlink()
    with pytest.raises(ex.V2LoraKeyNotLoaded, match="cannot read the ComfyUI log"):
        client.wait_for_completion("P1", poll_interval=0.01, max_seconds=2)


def test_log_path_resolution_prefers_explicit_then_env(tmp_path, monkeypatch):
    monkeypatch.setenv(ex.COMFYUI_LOG_PATH_ENV, str(tmp_path / "env.log"))
    assert ex.resolve_comfyui_log_path() == tmp_path / "env.log"
    assert ex.resolve_comfyui_log_path(tmp_path / "x.log") == tmp_path / "x.log"

def test_cinematic_promo_identity_uses_the_kohya_path_and_sha():
    import tools.image_pipeline_v2_profiles as profiles
    assert profiles.CINEMATIC_PROMO_LORA_RELATIVE.endswith("realistic_posts.kohya.safetensors")
    assert "pytorch_lora_weights" not in profiles.CINEMATIC_PROMO_LORA_RELATIVE
    assert profiles.CINEMATIC_PROMO_LORA_SHA256 == REAL_SHA
    ident = profiles.cinematic_promo_identity()
    assert ident["sha256"] == REAL_SHA
    assert ident["lora_relative"] == profiles.CINEMATIC_PROMO_LORA_RELATIVE
