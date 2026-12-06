from __future__ import annotations

from types import SimpleNamespace

from tools.image_pipeline_v2_provenance import (
    build_v2_provenance_record,
    persist_v2_provenance,
    structured_intent_fields_from_job_context,
)


def test_structured_intent_comes_from_job_context_not_prompt():
    result = SimpleNamespace(
        provenance={"seed": 1, "prompt": "same person in the same pose walking into frame"},
        profile="main-posts",
        execution_id="e1",
        prompt_id="p1",
        status="success",
        output_path="out.png",
        output_sha256="abc",
        gpu_preflight={},
        ollama_preflight={},
        cleanup=None,
        primary_error=None,
        error_type=None,
        duplicate=False,
    )
    record = build_v2_provenance_record(
        result,
        source_character_intent="RELEASE",
        source_character_id_or_na="n/a",
        asset_role="release still",
        depicted_characters=[],
    )
    assert record["source_character_intent"] == "RELEASE"
    assert record["source_character_id_or_na"] == "n/a"
    assert record["CHARACTER_ID"] == "n/a"
    assert record["asset_role"] == "release still"
    assert record["depicted_characters"] == []
    # The writer must not infer a character from the prompt stored in provenance.
    assert "same person" not in str(record.get("source_character_intent") or "")


def test_structured_intent_omitted_when_caller_does_not_supply_it():
    result = SimpleNamespace(
        provenance={"prompt": "a woman walking into an empty hall"},
        profile="main-posts",
        execution_id="e2",
        prompt_id="p2",
        status="success",
        output_path="out.png",
        output_sha256="abc",
        gpu_preflight={},
        ollama_preflight={},
        cleanup=None,
        primary_error=None,
        error_type=None,
        duplicate=False,
    )
    record = build_v2_provenance_record(result)
    assert "source_character_intent" not in record
    assert "CHARACTER_ID" not in record
    assert "asset_role" not in record
    assert "depicted_characters" not in record


def test_persist_writes_structured_intent_fields(tmp_path):
    out = tmp_path / "SF_127_release.png"
    out.write_bytes(b"png")
    result = SimpleNamespace(
        provenance={},
        profile="main-posts",
        execution_id="e3",
        prompt_id="p3",
        status="success",
        output_path=str(out),
        output_sha256="abc",
        gpu_preflight={},
        ollama_preflight={},
        cleanup=None,
        primary_error=None,
        error_type=None,
        duplicate=False,
    )
    path = persist_v2_provenance(
        out,
        result,
        overwrite=True,
        source_character_intent="RELEASE",
        source_character_id_or_na="n/a",
        asset_role="release still",
        depicted_characters=[],
    )
    import json
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert rec["source_character_intent"] == "RELEASE"
    assert rec["CHARACTER_ID"] == "n/a"
    assert rec["asset_role"] == "release still"
    fields = structured_intent_fields_from_job_context(
        source_character_intent="CHARACTER",
        character_id="jarek",
        asset_role="character portrait",
        depicted_characters=["jarek"],
    )
    assert fields["source_character_intent"] == "CHARACTER"
    assert fields["CHARACTER_ID"] == "jarek"
    assert fields["depicted_characters"] == ["jarek"]
