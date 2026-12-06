"""A reused clip (cache hit, or an existing clip reused byte-for-byte) records reused_existing=true."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from tools.weekday_cadence_config import WeekdayCadenceConfig
from tools.weekday_cadence_manifest import CadenceItem
from tools.weekday_cadence_posts import ClipResult, build_tiktok_item


def _item(novel, platform, chapter, rule="bank_day", day=2):
    return CadenceItem(id=f"{novel}-{platform}", platform=platform, novel=novel, source_chapter=chapter, source_platform="patreon",
                       pick_rule=rule, bank_day=day, copy_source="copy_bank")


def _clip(path, reused=False):
    return ClipResult(outcome="SOCIAL_READY", backend="wan_22", path=path, reused_existing=reused)


def test_tiktok_item_records_clip_reuse(tmp_path: Path):
    still = tmp_path / "s.png"; still.write_bytes(b"x"); clip = tmp_path / "c.mp4"; clip.write_bytes(b"v")
    cfg = WeekdayCadenceConfig(novels=("EN",))
    for reused in (True, False):
        item = _item("EN", "tiktok", 130)
        item.status = "ready"; item.hold_reason = None
        out, result = build_tiktok_item(item, still=still, approved=True, config=cfg, produce_clip=lambda s, r=reused: _clip(clip, r),
                                        probe=lambda p: (True, None))
        assert result.reused_existing is reused
        assert out.to_dict()["clip_reused_existing"] is reused
        assert CadenceItem.from_dict(out.to_dict()).clip_reused_existing is reused
    assert "clip_reused_existing" not in _item("EN", "x", 130).to_dict()          # items without a clip carry no flag


def test_adapter_cache_hit_and_existing_clip_set_reused_existing(tmp_path: Path):
    from tools.chapter_video_wiring import ChapterVideoConfig
    from tools.weekday_cadence_stills import CadenceClipAdapter

    still = tmp_path / "a.png"; still.write_bytes(b"AAA"); clip = tmp_path / "c.mp4"; clip.write_bytes(b"v")
    still.with_name(still.name + ".v2provenance.json").write_text(
        '{"source_character_intent": "not_governed", "CHARACTER_ID": "n/a", "asset_role": "scenery"}',
        encoding="utf-8",
    )
    calls = []

    def produce(s, **kw):
        calls.append(kw)
        return SimpleNamespace(outcome="SOCIAL_READY", hold_reason=None, asset_path=clip, backend_used="wan_22", social_hold=False,
                               frame_count=0, duration_seconds=0, width=0, height=0, fallback_used=False, reused_existing=False)

    adapter = CadenceClipAdapter(store_root=tmp_path, produce=produce, wait_ready=lambda: True, cfg=ChapterVideoConfig.from_env({}))
    first = adapter(still, novel="EN", chapter=1)
    second = adapter(still, novel="EN", chapter=1)                                # cache hit
    assert len(calls) == 1 and first.reused_existing is False and second.reused_existing is True and second.path == clip
    assert adapter(still, novel="EN", chapter=1).reused_existing is True and first.reused_existing is False   # the stored result is not mutated

    other = tmp_path / "b.png"; other.write_bytes(b"BBB")
    other.with_name(other.name + ".v2provenance.json").write_text(
        '{"source_character_intent": "not_governed", "CHARACTER_ID": "n/a", "asset_role": "scenery"}',
        encoding="utf-8",
    )
    existing = CadenceClipAdapter(store_root=tmp_path, wait_ready=lambda: True, cfg=ChapterVideoConfig.from_env({}),
                                  produce=lambda s, **kw: SimpleNamespace(outcome="SOCIAL_READY", hold_reason=None, asset_path=clip,
                                                                          backend_used="wan_22", social_hold=False, frame_count=0,
                                                                          duration_seconds=0, width=0, height=0, fallback_used=False,
                                                                          reused_existing=True))   # pipeline returned an existing clip byte-for-byte
    assert existing(other, novel="EN", chapter=2).reused_existing is True


def test_chapter_clip_result_carries_reused_existing_into_clip_metadata():
    from tools.chapter_video_wiring import ChapterClipResult, ChapterVideoConfig, clip_result_metadata

    cfg = ChapterVideoConfig.from_env({})
    assert clip_result_metadata(cfg, ChapterClipResult(outcome="SOCIAL_READY", backend_used="wan_22", reused_existing=True))["reused_existing"] is True
    assert clip_result_metadata(cfg, ChapterClipResult(outcome="SOCIAL_READY", backend_used="wan_22"))["reused_existing"] is False

