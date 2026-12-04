"""The LoRA guard requires a post-submit 'got prompt' or 'Prompt executed' line as proof the log slice belongs to this render. Line formats are taken from real ComfyUI 0.43.1 err logs. No GPU."""
import time

import pytest

import tools.image_pipeline_v2_execution as ex

# Exact lines from C:\Users\David\ComfyUI-Launch\logs\comfyui-20261203-201755.err.log (ComfyUI 0.43.1).
# After ANSI strip: "[INFO] got prompt" and "[INFO] Prompt executed in 26.06 seconds". No prompt id.
REAL_GOT_PROMPT = "\x1b[32m[INFO]\x1b[0m got prompt"
REAL_PROMPT_EXECUTED = "\x1b[32m[INFO]\x1b[0m \x1b[32mPrompt executed in 26.06 seconds\x1b[0m"
REAL_LORA_WARNING = (
    "\x1b[1m\x1b[33m[WARNING]\x1b[0m lora key not loaded: "
    "unet.up_blocks.1.attentions.2.transformer_blocks.1.attn2.to_v.lora.down.weight"
)
THIS_PID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER_PID = "ffffffff-0000-1111-2222-333333333333"


def test_real_got_prompt_line_is_proof_without_a_prompt_id():
    proofs = ex.find_render_log_proof("P1", REAL_GOT_PROMPT + "\n")
    assert proofs == ["[INFO] got prompt"]


def test_real_prompt_executed_line_is_proof_without_a_prompt_id():
    proofs = ex.find_render_log_proof("P1", REAL_PROMPT_EXECUTED + "\n")
    assert proofs == ["[INFO] Prompt executed in 26.06 seconds"]


def test_either_real_proof_line_satisfies_assert():
    ex.assert_lora_keys_loaded("P1", REAL_GOT_PROMPT + "\n")
    ex.assert_lora_keys_loaded("P1", REAL_PROMPT_EXECUTED + "\n")
    proofs = ex.find_render_log_proof("P1", REAL_GOT_PROMPT + "\n" + REAL_PROMPT_EXECUTED + "\n")
    assert proofs == ["[INFO] got prompt", "[INFO] Prompt executed in 26.06 seconds"]


def test_empty_slice_fails_closed():
    with pytest.raises(ex.V2ComfyUILogUnproven, match="got prompt"):
        ex.assert_lora_keys_loaded("P1", "")
    with pytest.raises(ex.V2ComfyUILogUnproven, match="fail closed"):
        ex.assert_lora_keys_loaded("P1", "loaded completely; 11892.87 MB usable\nUsing RAM pressure cache.\n")


def test_proof_line_with_this_prompt_id_counts_and_a_different_id_does_not():
    mine = f"[INFO] got prompt {THIS_PID}"
    other = f"[INFO] got prompt {OTHER_PID}"
    executed_mine = f"[INFO] Prompt executed in 12.00 seconds {THIS_PID}"
    assert ex.find_render_log_proof(THIS_PID, mine + "\n") == [mine]
    assert ex.find_render_log_proof(THIS_PID, executed_mine + "\n") == [executed_mine]
    assert ex.find_render_log_proof(THIS_PID, other + "\n") == []
    with pytest.raises(ex.V2ComfyUILogUnproven):
        ex.assert_lora_keys_loaded(THIS_PID, other + "\n")
    ex.assert_lora_keys_loaded(THIS_PID, mine + "\n")


def test_lora_warning_still_fails_first_even_with_proof():
    log = REAL_GOT_PROMPT + "\n" + REAL_LORA_WARNING + "\n" + REAL_PROMPT_EXECUTED + "\n"
    with pytest.raises(ex.V2LoraKeyNotLoaded, match="lora key not loaded"):
        ex.assert_lora_keys_loaded("P1", log)


def test_flush_wait_zero_is_allowed_and_invalid_falls_back(monkeypatch):
    monkeypatch.delenv(ex.V2_LOG_FLUSH_WAIT_SECONDS_ENV, raising=False)
    assert ex.resolve_v2_log_flush_wait_seconds() == 3.0
    assert ex.resolve_v2_log_flush_wait_seconds(0) == 0.0
    monkeypatch.setenv(ex.V2_LOG_FLUSH_WAIT_SECONDS_ENV, "1.5")
    assert ex.resolve_v2_log_flush_wait_seconds() == 1.5
    monkeypatch.setenv(ex.V2_LOG_FLUSH_WAIT_SECONDS_ENV, "nope")
    assert ex.resolve_v2_log_flush_wait_seconds() == 3.0
    assert ex.resolve_v2_log_flush_wait_seconds(-1) == 3.0


def _client(tmp_path, monkeypatch, write_before=""):
    log = tmp_path / "comfyui-test.err.log"
    log.write_text(write_before, encoding="utf-8")
    client = ex.HttpComfyUIExecutionClient(log_path=log)
    monkeypatch.setattr(client, "_post", lambda path, payload, **kw: ({"prompt_id": "P1"}, 200))
    entry = {"status": {"status_str": "success"}, "outputs": {"9": {"images": [{"filename": "a.png"}]}}}
    monkeypatch.setattr(client, "_get", lambda path: {"P1": entry})
    return client, log


def test_client_fails_closed_when_the_log_stops_growing_after_submit(tmp_path, monkeypatch):
    """Stale pointer target: the old log still exists but nothing is written after submit."""
    monkeypatch.setenv(ex.V2_LOG_FLUSH_WAIT_SECONDS_ENV, "0.15")
    client, log = _client(tmp_path, monkeypatch, write_before="old leftover\n")
    assert client.submit_workflow({"1": {}}) == "P1"
    start = time.monotonic()
    with pytest.raises(ex.V2ComfyUILogUnproven, match="fail closed"):
        client.wait_for_completion("P1", poll_interval=0.05, max_seconds=2)
    assert time.monotonic() - start < 2.0
    # the pre-submit leftover must not be treated as proof
    assert "got prompt" not in log.read_text(encoding="utf-8")


def test_client_retries_until_prompt_executed_flushes(tmp_path, monkeypatch):
    monkeypatch.setenv(ex.V2_LOG_FLUSH_WAIT_SECONDS_ENV, "1.5")
    client, log = _client(tmp_path, monkeypatch)
    client.submit_workflow({"1": {}})
    state = {"n": 0}
    real = client._log_text_since

    def delayed(prompt_id):
        state["n"] += 1
        if state["n"] == 3:
            with log.open("a", encoding="utf-8") as handle:
                handle.write(REAL_GOT_PROMPT + "\n" + REAL_PROMPT_EXECUTED + "\n")
        return real(prompt_id)

    monkeypatch.setattr(client, "_log_text_since", delayed)
    client.wait_for_completion("P1", poll_interval=0.05, max_seconds=2)
    assert state["n"] >= 3


def test_flush_wait_is_capped_at_30_seconds(monkeypatch):
    monkeypatch.delenv(ex.V2_LOG_FLUSH_WAIT_SECONDS_ENV, raising=False)
    assert ex.V2_LOG_FLUSH_WAIT_SECONDS_MAX == 30.0
    assert ex.resolve_v2_log_flush_wait_seconds(999) == 30.0
    monkeypatch.setenv(ex.V2_LOG_FLUSH_WAIT_SECONDS_ENV, '120')
    assert ex.resolve_v2_log_flush_wait_seconds() == 30.0
    assert ex.resolve_v2_log_flush_wait_seconds(1.5) == 1.5


def test_flush_wait_is_bounded_by_remaining_max_seconds(monkeypatch):
    monkeypatch.setenv(ex.V2_LOG_FLUSH_WAIT_SECONDS_ENV, '30')
    deadline = time.time() + 0.2
    flush_at = ex.v2_log_flush_deadline(deadline)
    assert flush_at <= deadline + 0.05
    assert flush_at >= time.time()
    # already expired overall deadline: no extra flush wait
    past = time.time() - 5
    assert ex.v2_log_flush_deadline(past) <= time.time() + 0.05

