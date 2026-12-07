# Test baseline 2026-12-06 (America/Phoenix), .venv-ci312

This replaces the earlier 248-failure baseline. Those 248 failures came from running under `.venv-gpu`
against a copy of the working tree that also held untracked files (a dirty tree), not from a clean
archive. Product Performance could not reproduce them; 181 of the 248 pass on a clean ci312 run.

## How this was run

- Clean `git archive` extracts (tracked files only, no `.venv`, no `__pycache__`, no untracked files):
  - `C:\Users\David\Documents\at-video-wire-ci312-bb98a4b-r2` (bb98a4b, 1094 files)
  - `C:\Users\David\Documents\at-video-wire-ci312-c2c8ba9-r2` (c2c8ba9, 1093 files)
- Interpreter: `C:\Users\David\Documents\Automation tool\.venv-ci312\Scripts\python.exe` (Python 3.12.14, pytest 9.1.1), CPU only (`CUDA_VISIBLE_DEVICES` empty).
- Command, from each extract:

```
python -u -m pytest tests -p no:cacheprovider --tb=line -q --continue-on-collection-errors -rfEX
```

## Counts

| commit | failed | passed | skipped | errors | subtests passed | time |
|---|---|---|---|---|---|---|
| bb98a4b | 67 | 2767 | 27 | 15 | 12 | 281 s |
| c2c8ba9 | 67 | 2752 | 27 | 15 | 12 | 280 s |

- bb98a4b: `67 failed, 2767 passed, 27 skipped, 28 warnings, 15 errors, 12 subtests passed in 281.33s (0:04:41)`
- c2c8ba9: `67 failed, 2752 passed, 27 skipped, 28 warnings, 15 errors, 12 subtests passed in 279.55s (0:04:39)`

**No new failures.** The failed and error id sets are identical on both commits (82 ids each). bb98a4b has 15 more
passing tests, which are the tests added by dd7309b and bb98a4b.

PP's clean c2c8ba9 run reported 64 failed, 2677 passed, 105 skipped, 15 errors (same 2861 total). This run of the same
commit has the same 2861 total and 15 errors, with 3 more failures and 78 fewer skips. PP's per-test list was not
available here, so that gap is not classified per test; it is environmental (machine/fixture availability), since
both commits give identical failure sets on this machine.

## Rerun of each failing file on its own (bb98a4b, ci312)

Files whose failures pass when run alone are order-dependent in the full run (shared module state), not code defects in
these commits. Results per file when run alone:

- `tests/aivsb/test_slice2r_injection_boundary.py :: 6 failed, 2 passed, 2 warnings in 1.42s`
- `tests/test_agent_shortform_callsite.py :: 2 warnings, 1 error in 1.40s`
- `tests/test_agent_shortform_seo.py :: 2 warnings in 0.26s`
- `tests/test_aivsb_identity_path.py :: 77 passed, 2 warnings in 19.56s`
- `tests/test_aivsb_m2_to_v2_wiring.py :: 7 failed, 23 passed, 2 warnings in 16.77s`
- `tests/test_db_backup_restore.py :: 1 passed, 2 warnings, 13 errors in 0.11s`
- `tests/test_i2v_backend_registry.py :: 1 failed, 19 passed, 2 warnings in 0.10s`
- `tests/test_identity_coverage.py :: 33 passed, 4 warnings in 5.96s`
- `tests/test_identity_final_hardening.py :: 49 passed, 2 warnings in 8.20s`
- `tests/test_identity_production_paths.py :: 1 failed, 22 passed, 10 warnings in 49.38s`
- `tests/test_image_pipeline_v2_live_seam.py :: 4 failed, 12 passed, 2 warnings in 2.20s`
- `tests/test_image_pipeline_v2_weekend_caller.py :: 2 failed, 8 passed, 2 warnings in 0.16s`
- `tests/test_pose_resolver.py :: 2 failed, 6 passed, 2 warnings in 0.12s`
- `tests/test_release_automation.py :: 1 passed, 2 warnings in 2.75s`
- `tests/test_replace_written_chapter.py :: 17 passed, 2 warnings in 1.21s`
- `tests/test_storage_manifest.py :: 2 failed, 10 passed, 4 warnings in 5.09s`
- `tests/test_wan_frame_integrity_presentation_retry.py :: 1 failed, 27 passed, 2 warnings in 3.32s`
- `tests/test_wan22_png_frames_encode.py :: 2 failed, 15 passed, 2 warnings in 1.00s`
- `tests/test_weekday_cadence_wan_only.py :: 6 failed, 4 passed, 2 warnings in 0.19s`

Order-dependent (all pass alone): test_aivsb_identity_path (14), test_identity_coverage (4), test_identity_final_hardening (1),
test_release_automation (1), test_replace_written_chapter (8), and 3 of 4 in test_identity_production_paths. The
test_agent_shortform_seo collection error does not occur alone. The rest fail the same way alone and are inherited
(they fail identically on c2c8ba9).

## Failed and error ids (bb98a4b, 82)

1. `ERROR tests/test_agent_shortform_callsite.py`
1. `ERROR tests/test_agent_shortform_seo.py`
1. `ERROR tests/test_db_backup_restore.py::test_age_pruning_removes_old_preserving_min_keep`
1. `ERROR tests/test_db_backup_restore.py::test_backup_creates_file_and_manifest`
1. `ERROR tests/test_db_backup_restore.py::test_duplicate_paths_collapse`
1. `ERROR tests/test_db_backup_restore.py::test_health_gate_detects_retired_mirror`
1. `ERROR tests/test_db_backup_restore.py::test_health_gate_json_report`
1. `ERROR tests/test_db_backup_restore.py::test_invalid_or_absent_created_at_falls_back_to_mtime`
1. `ERROR tests/test_db_backup_restore.py::test_keep_two_retains_two_newest`
1. `ERROR tests/test_db_backup_restore.py::test_manifest_saved_after_pruning_not_before`
1. `ERROR tests/test_db_backup_restore.py::test_missing_files_dropped_from_manifest`
1. `ERROR tests/test_db_backup_restore.py::test_relative_and_absolute_same_path_dedupe`
1. `ERROR tests/test_db_backup_restore.py::test_restore_refuses_bad_integrity`
1. `ERROR tests/test_db_backup_restore.py::test_restore_round_trip_reverts_mutation`
1. `ERROR tests/test_db_backup_restore.py::test_successive_backups_do_not_collide`
1. `FAILED tests/aivsb/test_slice2r_injection_boundary.py::test_hits_without_mappable_domain_preserve_baseline_and_record_signal_fallback`
1. `FAILED tests/aivsb/test_slice2r_injection_boundary.py::test_off_path_identity_and_no_retrieval_call`
1. `FAILED tests/aivsb/test_slice2r_injection_boundary.py::test_rank_preservation_uses_first_mappable_hit_without_chunk_id_resort`
1. `FAILED tests/aivsb/test_slice2r_injection_boundary.py::test_retrieval_exception_equal_off_output_and_record_normalized_failure`
1. `FAILED tests/aivsb/test_slice2r_injection_boundary.py::test_unmapped_rank_one_is_skipped_and_rank_two_signal_is_recorded`
1. `FAILED tests/aivsb/test_slice2r_injection_boundary.py::test_zero_hits_equal_off_output_and_record_retrieval_fallback`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_governed_binding[SF-FULL]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_governed_binding[SF-SHORT]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_malformed_id_fail_closed[SF-FULL-context_character_id]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_malformed_id_fail_closed[SF-FULL-intent_depicted]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_malformed_id_fail_closed[SF-SHORT-context_character_id]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_malformed_id_fail_closed[SF-SHORT-intent_depicted]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-FULL-asset_role_scenery]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-FULL-background_only]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-FULL-scene_subject_scenery]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-SHORT-asset_role_scenery]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-SHORT-background_only]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-SHORT-scene_subject_scenery]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_scenery_text_without_structure_reviews[SF-FULL]`
1. `FAILED tests/test_aivsb_identity_path.py::test_aivsb_scenery_text_without_structure_reviews[SF-SHORT]`
1. `FAILED tests/test_aivsb_m2_to_v2_wiring.py::TestOffOnSingleFactor::test_off_on_main_posts_only_studio_bible_differs`
1. `FAILED tests/test_aivsb_m2_to_v2_wiring.py::TestOffOnSingleFactor::test_off_on_realistic_only_studio_bible_differs`
1. `FAILED tests/test_aivsb_m2_to_v2_wiring.py::TestPositiveConditioningReachesWorkflow::test_realistic_positive_has_subjects_palette_environment`
1. `FAILED tests/test_aivsb_m2_to_v2_wiring.py::TestProjectionDistinct::test_workflow_conditioning_distinct_en_vs_ha`
1. `FAILED tests/test_aivsb_m2_to_v2_wiring.py::TestRealisticPaletteHexExcludedFromClip::test_ha_structured_palette_survives_clip_has_no_hex`
1. `FAILED tests/test_aivsb_m2_to_v2_wiring.py::TestRealisticPaletteHexExcludedFromClip::test_structured_palette_survives_clip_has_no_hex`
1. `FAILED tests/test_aivsb_m2_to_v2_wiring.py::TestWrongNovelCanonAbsent::test_ha_workflow_free_of_en_canon`
1. `FAILED tests/test_i2v_backend_registry.py::test_adapter_wan_p1_submits_wan_workflow`
1. `FAILED tests/test_identity_coverage.py::TestAttribution::test_01_governed_kai_context_name_removed_skips_novel_protagonist_fallback`
1. `FAILED tests/test_identity_coverage.py::TestAttribution::test_02_governed_kael_context_title_removed_binds_kael`
1. `FAILED tests/test_identity_coverage.py::TestFallbackCallSites::test_13_tiktok_rotating_promo_reverified`
1. `FAILED tests/test_identity_coverage.py::TestFallbackCallSites::test_17_chapter_pack_reuse_governed`
1. `FAILED tests/test_identity_final_hardening.py::TestAppStaticWiring::test_v1_primitives_and_v2_accept_image_intent`
1. `FAILED tests/test_identity_production_paths.py::TestFallbackChainAndCallers::test_create_fresh_social_image_from_caption_on_blocks`
1. `FAILED tests/test_identity_production_paths.py::TestFallbackChainAndCallers::test_non_governed_prompt_on_is_not_blocked_but_logged`
1. `FAILED tests/test_identity_production_paths.py::TestV1OpenAI::test_off_legacy`
1. `FAILED tests/test_identity_production_paths.py::TestV1OpenAI::test_on_blocks`
1. `FAILED tests/test_image_pipeline_v2_live_seam.py::TestCallersReachBuildSpec::test_generate_tiktok_images_realistic_reaches_build_spec`
1. `FAILED tests/test_image_pipeline_v2_live_seam.py::TestCallersReachBuildSpec::test_prepare_tiktok_outro_main_posts_reaches_build_spec`
1. `FAILED tests/test_image_pipeline_v2_live_seam.py::TestCallersReachBuildSpec::test_weekend_realistic_reaches_build_spec`
1. `FAILED tests/test_image_pipeline_v2_live_seam.py::TestComicAndDisabledUseLegacy::test_comic_outro_uses_legacy_fallback`
1. `FAILED tests/test_image_pipeline_v2_live_seam.py::TestComicAndDisabledUseLegacy::test_disabled_main_posts_outro_uses_legacy`
1. `FAILED tests/test_image_pipeline_v2_live_seam.py::TestEnabledFailureDoesNotFallback::test_outro_failure_does_not_use_fallback`
1. `FAILED tests/test_image_pipeline_v2_live_seam.py::TestSeamForwardsContext::test_build_spec_receives_novel_chapter_scene_text`
1. `FAILED tests/test_image_pipeline_v2_weekend_caller.py::TestDeepTikTokOutroRetainsV2::test_outro_calls_v2_seam_when_enabled`
1. `FAILED tests/test_pose_resolver.py::test_app_command_includes_controlnet_when_set`
1. `FAILED tests/test_pose_resolver.py::test_resolver_known_template_id`
1. `FAILED tests/test_release_automation.py::test_release_automation_characterization`
1. `FAILED tests/test_replace_written_chapter.py::test_apply_end_to_end`
1. `FAILED tests/test_replace_written_chapter.py::test_compare_detects_a_changed_neighbour`
1. `FAILED tests/test_replace_written_chapter.py::test_dry_run_writes_nothing`
1. `FAILED tests/test_replace_written_chapter.py::test_refuses_to_overwrite_an_existing_backup`
1. `FAILED tests/test_replace_written_chapter.py::test_resume_finishes_local_steps_without_reuploading`
1. `FAILED tests/test_replace_written_chapter.py::test_resume_refuses_when_docs_do_not_match`
1. `FAILED tests/test_replace_written_chapter.py::test_splice_last_chapter_keeps_section_properties`
1. `FAILED tests/test_replace_written_chapter.py::test_splice_middle_chapter_only_changes_that_chapter`
1. `FAILED tests/test_storage_manifest.py::test_scan_detects_direct_posting_schedule_read_write`
1. `FAILED tests/test_storage_manifest.py::test_scan_detects_wrapper_write_for_deep_tiktok`
1. `FAILED tests/test_wan_frame_integrity_presentation_retry.py::test_encoded_mismatch_goes_through_the_adapter_failure_path`
1. `FAILED tests/test_wan22_png_frames_encode.py::test_adapter_passes_a_distinct_prefix_on_each_attempt`
1. `FAILED tests/test_wan22_png_frames_encode.py::test_short_frames_go_through_the_adapter_infra_retry_path`
1. `FAILED tests/test_weekday_cadence_wan_only.py::test_adapter_explicit_svd_opt_in_is_untouched`
1. `FAILED tests/test_weekday_cadence_wan_only.py::test_adapter_failed_wan_has_no_clip_and_a_clear_hold`
1. `FAILED tests/test_weekday_cadence_wan_only.py::test_adapter_failure_is_reused_and_a_deleted_clip_is_rendered_again`
1. `FAILED tests/test_weekday_cadence_wan_only.py::test_adapter_is_wan_only_and_retries_once_after_comfy_unreachable`
1. `FAILED tests/test_weekday_cadence_wan_only.py::test_adapter_params_are_part_of_the_cache_key`
1. `FAILED tests/test_weekday_cadence_wan_only.py::test_adapter_renders_each_unique_input_once_per_run`