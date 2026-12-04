"""Main Posts LoRA pins match the Realistic kohya pins; its V2 execution path uses the fail-closed 'lora key not loaded' guard. No GPU."""
import hashlib
from pathlib import Path

import pytest

import tools.image_pipeline_v2_execution as ex
import tools.main_posts_pipeline_v2 as mp
import tools.realistic_pipeline_v2 as rp
from tools.v2_promo_materializer import materialize_v2_promo

MAIN_SHA = "D5D22D74E4D1669198C148BA36AA69D98BD231E36D6414578DF9310969FE85FF"
REAL_SHA = "9EE8DE743D68375F2DC4B27DD3ECCDB29CB1D5EAE178D5DC11F68E71B362B388"


def _asset(mod, asset_id):
    return next(a for a in mod._APPROVED_REGISTRY if a.asset_id == asset_id)


def test_main_posts_lora_is_the_kohya_file_with_pinned_sha():
    a = _asset(mp, "lora_main_posts")
    assert a.comfyui_reference == "main-posts/main-posts.kohya.safetensors"
    assert a.sha256 == MAIN_SHA
    assert Path(a.canonical_path).name == "main-posts.kohya.safetensors"
    assert a.provisioned and "main_posts" in a.pipeline_role


def test_main_posts_registry_realistic_lora_uses_the_same_kohya_pin():
    a = _asset(mp, "lora_realistic_posts")
    assert a.comfyui_reference == "realistic_posts/realistic_posts.kohya.safetensors"
    assert a.sha256 == REAL_SHA


def test_main_posts_and_realistic_registries_agree_on_both_lora_pins():
    for asset_id in ("lora_main_posts", "lora_realistic_posts"):
        a, b = _asset(mp, asset_id), _asset(rp, asset_id)
        assert a.comfyui_reference == b.comfyui_reference
        assert a.sha256 == b.sha256
        assert Path(a.canonical_path).name == Path(b.canonical_path).name


def test_no_diffusers_format_lora_reference_is_left_in_the_main_posts_registry():
    for a in mp._APPROVED_REGISTRY:
        assert "pytorch_lora_weights" not in a.comfyui_reference
        assert "pytorch_lora_weights" not in a.canonical_path


def test_resolve_asset_checks_the_new_main_posts_pin_against_injected_bytes():
    with pytest.raises(mp.AssetResolutionError, match="SHA mismatch"):
        mp.resolve_asset("lora_main_posts", read_bytes=lambda p: b"not-the-kohya-file")


@pytest.mark.parametrize("asset_id,expected", [("lora_main_posts", MAIN_SHA), ("lora_realistic_posts", REAL_SHA)])
def test_real_main_posts_files_on_disk_match_the_pins_when_present(asset_id, expected):
    path = Path(_asset(mp, asset_id).canonical_path)
    if not path.exists():
        pytest.skip("ComfyUI-Shared LoRA not on this machine")
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    assert h.hexdigest().upper() == expected


def test_main_posts_workflow_binds_the_kohya_lora_name(monkeypatch):
    # Do not read the multi-GB checkpoint or LoRA; inject bytes whose hash we temporarily accept.
    blob = b"injected-for-pin-test"
    sha = hashlib.sha256(blob).hexdigest().upper()
    monkeypatch.setattr(mp, "resolve_asset", lambda asset_id, read_bytes=None: next(
        a for a in mp._APPROVED_REGISTRY if a.asset_id == asset_id
    ))
    spec = mp.build_main_posts_generation_spec(read_bytes=lambda p: blob)
    result = mp.run_main_posts_resolution(spec, read_bytes=lambda p: blob)
    lora_name = result.workflow["11"]["inputs"]["lora_name"]
    expected = mp.normalize_comfyui_reference("main-posts/main-posts.kohya.safetensors")
    assert lora_name == expected
    assert "pytorch_lora_weights" not in lora_name

def test_main_posts_materializer_uses_the_guarded_http_client(tmp_path, monkeypatch):
    """app.generate_promo_image_v2 -> materialize_v2_promo -> execute_v2 -> HttpComfyUIExecutionClient.

    Exercises the real call path with a fake HTTP client (no GPU). A history entry that contains
    'lora key not loaded' must fail the render.
    """
    log = tmp_path / "comfyui-test.err.log"
    log.write_text("got prompt\n", encoding="utf-8")
    client = ex.HttpComfyUIExecutionClient(log_path=log)
    monkeypatch.setattr(client, "_post", lambda path, payload, **kw: ({"prompt_id": "P-main"}, 200))
    warning = "[WARNING] lora key not loaded: unet.example.weight"
    history = {
        "P-main": {
            "outputs": {"9": {"images": [{"filename": "a.png"}]}},
            "status": {"messages": [["note", {"text": warning}]]},
        }
    }
    monkeypatch.setattr(client, "_get", lambda path: history)

    class _Res:
        workflow = {"1": {}}
        provenance = {"pipeline": "main_posts"}

    monkeypatch.setattr(ex, "_DEFAULT_REGISTRY", ex.V2ExecutionRegistry())
    result = materialize_v2_promo("main_posts", _Res(), tmp_path / "out.png", client=client)
    assert result.status == "failed"
    assert result.error_type == "V2LoraKeyNotLoaded"
    assert "lora key not loaded" in (result.primary_error or "")
