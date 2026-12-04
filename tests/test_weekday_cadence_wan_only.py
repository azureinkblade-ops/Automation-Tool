"""Cadence clips are Wan only (no SVD fallback), wait for ComfyUI /system_stats, retry Wan once when comfy was unreachable,
and a failed clip leaves the TikTok item held with its native 720x1280 still attached."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from tools.weekday_cadence_media import COMFY_STATS_WAIT_S, prepare_media, wait_for_comfy_stats
from tools.weekday_cadence_posts import ClipResult


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_wait_for_comfy_stats_polls_until_it_answers_and_gives_up_after_the_limit():
    clock = Clock(); answers = iter([False, False, False, True])
    assert wait_for_comfy_stats(health=lambda: next(answers), sleep=clock.sleep, clock=clock.now, interval=2.0) is True
    assert clock.t == 6.0
    clock2 = Clock()
    assert wait_for_comfy_stats(health=lambda: False, sleep=clock2.sleep, clock=clock2.now, interval=2.0, timeout=120.0) is False
    assert 120.0 <= clock2.t <= 122.0 and COMFY_STATS_WAIT_S == 120.0


def test_config_svd_fallback_switch():
    from tools.chapter_video_wiring import ChapterVideoConfig
    from tools import i2v_backend_registry as reg

    default = ChapterVideoConfig.from_env({})
    assert default.backend_order == [reg.BACKEND_ID_WAN_22, reg.BACKEND_ID_SVD_XT_1_1]   # chapter path unchanged
    from dataclasses import replace
    assert replace(default, svd_fallback=False).backend_order == [reg.BACKEND_ID_WAN_22]
    svd = ChapterVideoConfig.from_env({"CHAPTER_VIDEO_BACKEND": "svd_xt_1_1"})
    assert replace(svd, svd_fallback=False).backend_order == [reg.BACKEND_ID_SVD_XT_1_1]  # explicit opt-in still works


def _adapter(tmp_path, results, waits):
    from tools.weekday_cadence_stills import CadenceClipAdapter
    from tools.chapter_video_wiring import ChapterVideoConfig

    calls = []
    queue = list(results)

    def produce(still, **kw):
        calls.append(kw)
        return queue.pop(0)

    adapter = CadenceClipAdapter(store_root=tmp_path, produce=produce, wait_ready=lambda: waits.append(1) or True,
                                 cfg=ChapterVideoConfig.from_env({}))
    return adapter, calls


def _res(outcome, reason=None, path=None, backend="wan_22"):
    return SimpleNamespace(outcome=outcome, hold_reason=reason, asset_path=path, backend_used=backend, social_hold=False,
                           frame_count=0, duration_seconds=0, width=0, height=0, fallback_used=False)


def test_adapter_is_wan_only_and_retries_once_after_comfy_unreachable(tmp_path):
    still = tmp_path / "s.png"; still.write_bytes(b"x"); clip = tmp_path / "c.mp4"; clip.write_bytes(b"v")
    waits = []
    adapter, calls = _adapter(tmp_path, [_res("MEDIA_HOLD", "wan_22:ComfyTransportUnavailable: comfy unreachable at http://127.0.0.1:8188"),
                                         _res("SOCIAL_READY", None, clip)], waits)
    out = adapter(still, novel="EN", chapter=140)
    assert out.outcome == "SOCIAL_READY" and out.path == clip
    assert len(calls) == 2 and len(waits) == 1                      # waited for /system_stats, retried Wan once
    assert all(c["cfg"].svd_fallback is False for c in calls)       # no SVD fallback in the cadence path
    assert calls[0]["workflow_id"] != calls[1]["workflow_id"]


def test_adapter_failed_wan_has_no_clip_and_a_clear_hold(tmp_path):
    still = tmp_path / "s.png"; still.write_bytes(b"x")
    waits = []
    adapter, calls = _adapter(tmp_path, [_res("MEDIA_HOLD", "wan_22:OOM")], waits)       # not a comfy-unreachable failure: no retry
    out = adapter(still, novel="EN", chapter=140)
    assert len(calls) == 1 and waits == []
    assert out.path is None and out.outcome == "MEDIA_HOLD"
    assert out.hold_reason.startswith("CLIP_MISSING:WAN_FAILED:") and "OOM" in out.hold_reason


def test_adapter_explicit_svd_opt_in_is_untouched(tmp_path, monkeypatch):
    from tools.weekday_cadence_stills import CadenceClipAdapter
    from tools.chapter_video_wiring import ChapterVideoConfig

    seen = []
    adapter = CadenceClipAdapter(store_root=tmp_path, produce=lambda still, **kw: seen.append(kw["cfg"]) or _res("MEDIA_HOLD", "x"),
                                 wait_ready=lambda: True, cfg=ChapterVideoConfig.from_env({"CHAPTER_VIDEO_BACKEND": "svd_xt_1_1"}))
    still = tmp_path / "s.png"; still.write_bytes(b"x")
    adapter(still, novel="EN", chapter=1)
    assert seen[0].backend == "svd_xt_1_1" and seen[0].svd_fallback is True                      # not rewritten


def test_prepare_media_holds_clips_when_comfy_never_answers_and_keeps_the_still(tmp_path):
    from PIL import Image
    from tools.weekday_cadence_stills import STILL_SIZE_FB_IG, STILL_SIZE_TIKTOK

    sq = tmp_path / "en.png"; Image.new("RGB", STILL_SIZE_FB_IG, (8, 8, 8)).save(sq)
    vertical = tmp_path / "en-t.png"; Image.new("RGB", STILL_SIZE_TIKTOK, (16, 16, 16)).save(vertical)
    produced = []
    result = prepare_media(
        novels=["EN"], chapters={"EN": 140}, with_media=True, dry_run=False, existing_stills={"EN": sq},
        generate_still=lambda novel, chapter, size=STILL_SIZE_FB_IG: vertical,
        produce_clip=lambda p, **kw: produced.append(p), port_free=lambda _p: True, processes=[],
        wait_comfy=lambda: False,
    )
    assert produced == []                                                    # no render attempted
    assert result.clips == {} and result.tiktok_stills[("EN", 140)] == vertical   # the native still is kept
    assert result.clip_holds[("EN", 140)].startswith("CLIP_MISSING:COMFY_UNREACHABLE:")


def test_attach_media_keeps_the_tiktok_still_for_a_missing_clip(tmp_path):
    from PIL import Image
    from tools.weekday_cadence_manifest import CadenceItem
    from tools.weekday_cadence_runner import attach_media
    from tools.weekday_cadence_stills import STILL_SIZE_TIKTOK

    vertical = tmp_path / "en-t.png"; Image.new("RGB", STILL_SIZE_TIKTOK, (16, 16, 16)).save(vertical)
    item = CadenceItem(id="EN-tiktok", platform="tiktok", novel="EN", source_chapter=140, source_platform="patreon",
                       status="held", hold_reason="CLIP_MISSING:WAN_FAILED:OOM")
    day = tmp_path / "day"; day.mkdir()
    attach_media([item], day_path=day, stills={}, clips={}, share_still=False,
                 tiktok_stills_by_chapter={("EN", 140): vertical})
    assert len(item.media) == 1 and "tiktok-still" in item.media[0]
    assert (day / item.media[0]).is_file()
    assert item.status == "held" and item.hold_reason.startswith("CLIP_MISSING")
