# Test baseline 2026-12-06 (America/Phoenix)

Recorded so PP has a reproducible number after the `force=` test-fake fix and the postable / reel-postable / lock / review-audit work in this commit (parent `d324e7d`).

## How this was run

- Clean copy of the at-video-wire working tree (tracked files plus untracked tools/tests from this work; no `.venv`, `__pycache__`, or live `daily-social` packs): `C:\Users\David\Documents\at-video-wire-pp-baseline`
- Interpreter: `C:\Users\David\Documents\Automation tool\.venv-gpu\Scripts\python.exe`
- Command (from the clean copy):

```
python -u -m pytest tests -p no:cacheprovider --tb=line -q --continue-on-collection-errors --junitxml=grok-jobs/TEST_BASELINE_2026-12-06.xml -rfEX
```

`--continue-on-collection-errors` is required: without it, two pre-existing collection errors (`tests/test_agent_shortform_callsite.py` and `tests/test_agent_shortform_seo.py`, `ValueError: invalid literal for int() with base 16: 'h-...'` in `app.py` `deep_tiktok_setup_line`) abort the suite after 0 tests. Those two are counted in the 15 errors below. `app.py` was not modified.

- Elapsed: 415.65s (0:06:55)
- Date: 2026-12-06, America/Phoenix

## Counts

These are the exact pytest totals from the run:

- **passed:** 2549
- **failed:** 248
- **errors:** 15
- **skipped:** 49
- **subtests passed:** 12
- **warnings:** 29

Pytest summary line:

```
248 failed, 2549 passed, 49 skipped, 29 warnings, 15 errors, 12 subtests passed in 415.65s (0:06:55)
```

JUnit recorded 2873 cases (2549 + 248 + 15 + 49 + 12 subtests = 2873).

The 30 `force=` TypeErrors from test fakes around `chapter_video_wiring` (fakes now accept `force=False` or `**kwargs`; assertions were not changed) are not in this failing list. Remaining failures and errors are the inherited suite baseline, not this change.

## Failing test ids (248)

1. `tests/aivsb/test_slice2r_injection_boundary.py::test_off_path_identity_and_no_retrieval_call`
2. `tests/aivsb/test_slice2r_injection_boundary.py::test_rank_preservation_uses_first_mappable_hit_without_chunk_id_resort`
3. `tests/aivsb/test_slice2r_injection_boundary.py::test_unmapped_rank_one_is_skipped_and_rank_two_signal_is_recorded`
4. `tests/aivsb/test_slice2r_injection_boundary.py::test_hits_without_mappable_domain_preserve_baseline_and_record_signal_fallback`
5. `tests/aivsb/test_slice2r_injection_boundary.py::test_zero_hits_equal_off_output_and_record_retrieval_fallback`
6. `tests/aivsb/test_slice2r_injection_boundary.py::test_retrieval_exception_equal_off_output_and_record_normalized_failure`
7. `tests/test_aivsb_identity_path.py::test_aivsb_governed_binding[SF-FULL]`
8. `tests/test_aivsb_identity_path.py::test_aivsb_governed_binding[SF-SHORT]`
9. `tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-FULL-asset_role_scenery]`
10. `tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-FULL-background_only]`
11. `tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-FULL-scene_subject_scenery]`
12. `tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-SHORT-asset_role_scenery]`
13. `tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-SHORT-background_only]`
14. `tests/test_aivsb_identity_path.py::test_aivsb_scenery_label_cannot_override_governed_text[SF-SHORT-scene_subject_scenery]`
15. `tests/test_aivsb_identity_path.py::test_aivsb_scenery_text_without_structure_reviews[SF-FULL]`
16. `tests/test_aivsb_identity_path.py::test_aivsb_scenery_text_without_structure_reviews[SF-SHORT]`
17. `tests/test_aivsb_identity_path.py::test_aivsb_malformed_id_fail_closed[SF-FULL-context_character_id]`
18. `tests/test_aivsb_identity_path.py::test_aivsb_malformed_id_fail_closed[SF-FULL-intent_depicted]`
19. `tests/test_aivsb_identity_path.py::test_aivsb_malformed_id_fail_closed[SF-SHORT-context_character_id]`
20. `tests/test_aivsb_identity_path.py::test_aivsb_malformed_id_fail_closed[SF-SHORT-intent_depicted]`
21. `tests/test_aivsb_m2_to_v2_wiring.py::TestProjectionDistinct::test_workflow_conditioning_distinct_en_vs_ha`
22. `tests/test_aivsb_m2_to_v2_wiring.py::TestPositiveConditioningReachesWorkflow::test_realistic_positive_has_subjects_palette_environment`
23. `tests/test_aivsb_m2_to_v2_wiring.py::TestWrongNovelCanonAbsent::test_ha_workflow_free_of_en_canon`
24. `tests/test_aivsb_m2_to_v2_wiring.py::TestOffOnSingleFactor::test_off_on_main_posts_only_studio_bible_differs`
25. `tests/test_aivsb_m2_to_v2_wiring.py::TestOffOnSingleFactor::test_off_on_realistic_only_studio_bible_differs`
26. `tests/test_aivsb_m2_to_v2_wiring.py::TestRealisticPaletteHexExcludedFromClip::test_ha_structured_palette_survives_clip_has_no_hex`
27. `tests/test_aivsb_m2_to_v2_wiring.py::TestRealisticPaletteHexExcludedFromClip::test_structured_palette_survives_clip_has_no_hex`
28. `tests/test_i2v_backend_registry.py::test_adapter_wan_p1_submits_wan_workflow`
29. `tests/test_identity_coverage.py::TestAttribution::test_01_governed_kai_context_name_removed_skips_novel_protagonist_fallback`
30. `tests/test_identity_coverage.py::TestAttribution::test_02_governed_kael_context_title_removed_binds_kael`
31. `tests/test_identity_coverage.py::TestFallbackCallSites::test_13_tiktok_rotating_promo_reverified`
32. `tests/test_identity_coverage.py::TestFallbackCallSites::test_17_chapter_pack_reuse_governed`
33. `tests/test_identity_final_hardening.py::TestAppStaticWiring::test_v1_primitives_and_v2_accept_image_intent`
34. `tests/test_identity_production_paths.py::TestV1OpenAI::test_off_legacy`
35. `tests/test_identity_production_paths.py::TestV1OpenAI::test_on_blocks`
36. `tests/test_identity_production_paths.py::TestFallbackChainAndCallers::test_create_fresh_social_image_from_caption_on_blocks`
37. `tests/test_identity_production_paths.py::TestFallbackChainAndCallers::test_non_governed_prompt_on_is_not_blocked_but_logged`
38. `tests/test_image_pipeline_v2_live_seam.py::TestSeamForwardsContext::test_build_spec_receives_novel_chapter_scene_text`
39. `tests/test_image_pipeline_v2_live_seam.py::TestCallersReachBuildSpec::test_generate_tiktok_images_realistic_reaches_build_spec`
40. `tests/test_image_pipeline_v2_live_seam.py::TestCallersReachBuildSpec::test_prepare_tiktok_outro_main_posts_reaches_build_spec`
41. `tests/test_image_pipeline_v2_live_seam.py::TestCallersReachBuildSpec::test_weekend_realistic_reaches_build_spec`
42. `tests/test_image_pipeline_v2_live_seam.py::TestEnabledFailureDoesNotFallback::test_outro_failure_does_not_use_fallback`
43. `tests/test_image_pipeline_v2_live_seam.py::TestComicAndDisabledUseLegacy::test_comic_outro_uses_legacy_fallback`
44. `tests/test_image_pipeline_v2_live_seam.py::TestComicAndDisabledUseLegacy::test_disabled_main_posts_outro_uses_legacy`
45. `tests/test_image_pipeline_v2_weekend_caller.py::TestDeepTikTokOutroRetainsV2::test_outro_calls_v2_seam_when_enabled`
46. `tests/test_imports_fresh.py::test_all_modules_import_fresh`
47. `tests/test_pose_resolver.py::test_resolver_known_template_id`
48. `tests/test_pose_resolver.py::test_app_command_includes_controlnet_when_set`
49. `tests/test_release_automation.py::test_release_automation_characterization`
50. `tests/test_replace_written_chapter.py::test_splice_middle_chapter_only_changes_that_chapter`
51. `tests/test_replace_written_chapter.py::test_splice_last_chapter_keeps_section_properties`
52. `tests/test_replace_written_chapter.py::test_compare_detects_a_changed_neighbour`
53. `tests/test_replace_written_chapter.py::test_dry_run_writes_nothing`
54. `tests/test_replace_written_chapter.py::test_apply_end_to_end`
55. `tests/test_replace_written_chapter.py::test_refuses_to_overwrite_an_existing_backup`
56. `tests/test_replace_written_chapter.py::test_resume_finishes_local_steps_without_reuploading`
57. `tests/test_replace_written_chapter.py::test_resume_refuses_when_docs_do_not_match`
58. `tests/test_scene_environment_place_detection_r20.py::Architecture::test_single_parse`
59. `tests/test_scene_environment_place_detection_r20.py::Positive::test_crosswalk`
60. `tests/test_scene_environment_place_detection_r20.py::Positive::test_entry`
61. `tests/test_scene_environment_place_detection_r20.py::Positive::test_halted_motion`
62. `tests/test_scene_environment_place_detection_r20.py::Positive::test_loft`
63. `tests/test_scene_environment_place_detection_r20.py::Positive::test_named_setting_no_list`
64. `tests/test_scene_environment_place_detection_r20.py::Positive::test_stairs`
65. `tests/test_scene_environment_place_detection_r20.py::Positive::test_terrace`
66. `tests/test_scene_environment_place_detection_r20.py::Positive::test_threshold_binds_itself`
67. `tests/test_scene_environment_place_detection_r20.py::Negative::test_ambiguous_neutral`
68. `tests/test_scene_environment_place_detection_r20.py::Negative::test_gate_owner_boundary`
69. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_completed_motion_binds[Kai shuffled into the attic.-attic]`
70. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_completed_motion_binds[Marta barreled into the warehouse.-warehouse]`
71. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_completed_motion_binds[Liang waltzed inside the shrine.-shrine]`
72. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_completed_motion_binds[Kai drifted into the hallway.-hallway]`
73. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_completed_motion_binds[Wen tiptoed into the library.-library]`
74. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_motion_negative_controls[The cart rolled into the hangar.-hangar]`
75. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_motion_negative_controls[The smoke drifted into the hallway.-hallway]`
76. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_motion_negative_controls[Kai would shuffle into the attic.-attic]`
77. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_motion_negative_controls[Kai was shuffling into the attic.-attic]`
78. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_motion_negative_controls[Kai poured the cider into the basement.-basement]`
79. `tests/test_scene_environment_semantic_parser_r16.py::test_p2_motion_negative_controls[Kai never shuffled into the attic.-attic]`
80. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_activity_binds[Liang ate his rice in the kitchen.-kitchen]`
81. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_activity_binds[Kai scrolled his phone on the bus.-bus]`
82. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_activity_binds[Kai dozed quietly in the cabin.-cabin]`
83. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_activity_binds[Mira knitted in the attic.-attic]`
84. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_no_bind_from_location_phrase_alone[The kitchen.-kitchen]`
85. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_no_bind_from_location_phrase_alone[Kai on the skybridge.-skybridge]`
86. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_no_bind_from_location_phrase_alone[Kai put the book in the library.-library]`
87. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_no_bind_from_location_phrase_alone[Kai lost faith in the temple.-temple]`
88. `tests/test_scene_environment_semantic_parser_r16.py::test_p3_no_bind_from_location_phrase_alone[The lamps flickered in the hallway.-hallway]`
89. `tests/test_scene_environment_semantic_parser_r16.py::test_p4_object_pp_recovered[Kai restrung the bow in the workshop.-workshop]`
90. `tests/test_scene_environment_semantic_parser_r16.py::test_p4_object_pp_recovered[Marta polished the brass at the foundry.-foundry]`
91. `tests/test_scene_environment_semantic_parser_r16.py::test_p4_noun_complement_not_recovered[Kai bought a ticket to the palace.-palace]`
92. `tests/test_scene_environment_semantic_parser_r16.py::test_p4_noun_complement_not_recovered[Kai found the key to the tower.-tower]`
93. `tests/test_scene_environment_semantic_parser_r16.py::test_p4_noun_complement_not_recovered[Kai studied a map of the city.-city]`
94. `tests/test_scene_environment_semantic_parser_r16.py::test_p4_noun_complement_not_recovered[Kai noticed the lamp at the shrine.-shrine]`
95. `tests/test_scene_environment_semantic_parser_r16.py::test_p5_no_occupancy[Kai watched the parade at the plaza.-plaza]`
96. `tests/test_scene_environment_semantic_parser_r16.py::test_p5_no_occupancy[Kai told Mira about the shrine.-shrine]`
97. `tests/test_scene_environment_semantic_parser_r16.py::test_p5_no_occupancy[Kai said that he was in the shrine.-shrine]`
98. `tests/test_scene_environment_semantic_parser_r16.py::test_p5_no_occupancy[Kai remembered the evenings in the kitchen.-kitchen]`
99. `tests/test_scene_environment_semantic_parser_r16.py::test_p5_no_occupancy[Kai told Mira a story in the kitchen.-kitchen]`
100. `tests/test_scene_environment_semantic_parser_r16.py::test_p6_cessation[Kai no longer lived in the apartment.-apartment]`
101. `tests/test_scene_environment_semantic_parser_r16.py::test_p6_cessation[Kai did not work in the factory anymore.-factory]`
102. `tests/test_scene_environment_semantic_parser_r16.py::test_p6_cessation[Kai ceased to sleep in the dungeon.-dungeon]`
103. `tests/test_scene_environment_semantic_parser_r16.py::test_p6_cessation[Kai stopped working in the factory.-factory]`
104. `tests/test_scene_environment_semantic_parser_r16.py::test_p6_positive_control`
105. `tests/test_scene_environment_semantic_parser_r16.py::test_p7_completion_upgrades[Kai was granted passage into the fortress. He crossed inside.-fortress]`
106. `tests/test_scene_environment_semantic_parser_r16.py::test_p7_completion_upgrades[Kai was granted passage and entered the fortress.-fortress]`
107. `tests/test_scene_environment_semantic_parser_r16.py::test_p7_completion_upgrades[Kai was cleared to enter the fortress, then entered.-fortress]`
108. `tests/test_scene_environment_semantic_parser_r16.py::test_p7_permission_alone_never_completes[Kai was granted passage into the fortress.-fortress]`
109. `tests/test_scene_environment_semantic_parser_r16.py::test_p7_permission_alone_never_completes[Kai was cleared to enter the fortress.-fortress]`
110. `tests/test_scene_environment_semantic_parser_r16.py::test_p7_permission_alone_never_completes[Kai was granted passage into the fortress. Mira crossed inside.-fortress]`
111. `tests/test_scene_environment_semantic_parser_r16.py::test_p8_failure[Kai was allowed toward the fortress but stopped.-fortress]`
112. `tests/test_scene_environment_semantic_parser_r16.py::test_p8_failure[Kai approached the fortress and was turned away.-fortress]`
113. `tests/test_scene_environment_semantic_parser_r16.py::test_unresolved_pronoun_fail_neutral`
114. `tests/test_scene_environment_semantic_parser_r16.py::test_cross_subject_nonleak`
115. `tests/test_scene_environment_semantic_parser_r16.py::test_p10_tagger_robust_completed_motion[Wen slunk into the basement.-basement]`
116. `tests/test_scene_environment_semantic_parser_r16.py::test_p10_tagger_robust_completed_motion[Kael crept inside the Nexus Pod.-pod]`
117. `tests/test_scene_environment_semantic_parser_r16.py::test_p10_tagger_robust_completed_motion[Jarek strode into the hangar.-hangar]`
118. `tests/test_scene_environment_semantic_parser_r16.py::test_p10_irrealis_controls[Kai said Wen slunk into the basement.-basement]`
119. `tests/test_scene_environment_semantic_parser_r16.py::test_p10_irrealis_controls[If Wen slunk into the basement, Kai would follow.-basement]`
120. `tests/test_scene_environment_semantic_parser_r16.py::test_p10_irrealis_controls[Wen did not slink into the basement.-basement]`
121. `tests/test_scene_environment_semantic_parser_r16.py::test_p10_irrealis_controls[Kai was creeping into the tower.-tower]`
122. `tests/test_scene_environment_semantic_parser_r16.py::test_p11_noncharacter_metaphorical_motion[The rain slid into the alley.-alley]`
123. `tests/test_scene_environment_semantic_parser_r16.py::test_p11_noncharacter_metaphorical_motion[The beam swept into the hall.-hall]`
124. `tests/test_scene_environment_semantic_parser_r16.py::test_p11_noncharacter_metaphorical_motion[The rumor spread into the city.-city]`
125. `tests/test_scene_environment_semantic_parser_r16.py::test_p11_noncharacter_metaphorical_motion[The shadow moved into the corridor.-corridor]`
126. `tests/test_scene_environment_semantic_parser_r16.py::test_p11_noncharacter_metaphorical_motion[The cart rolled into the courtyard.-courtyard]`
127. `tests/test_scene_environment_semantic_parser_r16.py::test_p12_object_attachment_current[Liang ate rice in the kitchen.-kitchen]`
128. `tests/test_scene_environment_semantic_parser_r16.py::test_p12_object_attachment_current[Kai scrolled his phone on the bus.-bus]`
129. `tests/test_scene_environment_semantic_parser_r16.py::test_p12_object_attachment_current[Kael repaired the latch in the apartment.-apartment]`
130. `tests/test_scene_environment_semantic_parser_r16.py::test_p12_object_attachment_current[Jarek sorted bolts at the forge.-forge]`
131. `tests/test_scene_environment_semantic_parser_r16.py::test_p12_object_attachment_current[Kael checked the readouts in the chamber.-chamber]`
132. `tests/test_scene_environment_semantic_parser_r16.py::test_p12_nondepicted_subject_no_bind`
133. `tests/test_scene_environment_semantic_parser_r16.py::test_p13_perception_communication_memory[Kael stared at the Nexus Pod.-pod]`
134. `tests/test_scene_environment_semantic_parser_r16.py::test_p13_perception_communication_memory[Kai pointed at the System Hall.-hall]`
135. `tests/test_scene_environment_semantic_parser_r16.py::test_p13_perception_communication_memory[Liang frowned at the ruined sect hall.-hall]`
136. `tests/test_scene_environment_semantic_parser_r16.py::test_p13_perception_communication_memory[Jarek noticed the forge.-forge]`
137. `tests/test_scene_environment_semantic_parser_r16.py::test_p13_perception_communication_memory[Kael talked about Mira's apartment.-apartment]`
138. `tests/test_scene_environment_semantic_parser_r16.py::test_p13_perception_communication_memory[Kai remembered the alley.-alley]`
139. `tests/test_scene_environment_semantic_parser_r16.py::test_p14_cessation[Kael was no longer in the Nexus Pod.-pod]`
140. `tests/test_scene_environment_semantic_parser_r16.py::test_p14_cessation[Jarek no longer worked in the forge.-forge]`
141. `tests/test_scene_environment_semantic_parser_r16.py::test_p14_cessation[Kai was not inside the System Hall anymore.-hall]`
142. `tests/test_scene_environment_semantic_parser_r16.py::test_p14_cessation[Liang had ceased living in the ruined sect hall.-hall]`
143. `tests/test_scene_environment_semantic_parser_r16.py::test_p14_cessation[Kai stopped being in the hall.-hall]`
144. `tests/test_scene_environment_semantic_parser_r16.py::test_p14_cessation[Kai had left the hall.-hall]`
145. `tests/test_scene_environment_semantic_parser_r16.py::test_p14_cessation[Kai was formerly in the hall.-hall]`
146. `tests/test_scene_environment_semantic_parser_r16.py::test_p15_completion[Kael waited at the gate until the steward admitted him into the Nexus Pod.-pod]`
147. `tests/test_scene_environment_semantic_parser_r16.py::test_p15_completion[Kael was granted passage and passed through into the Nexus Pod.-pod]`
148. `tests/test_scene_environment_semantic_parser_r16.py::test_p15_completion[Kai was cleared to enter and hurried inside the System Hall.-hall]`
149. `tests/test_scene_environment_semantic_parser_r16.py::test_p15_completion[Liang was allowed to enter, then crossed into the ruined sect hall.-hall]`
150. `tests/test_scene_environment_semantic_parser_r16.py::test_p15_failure[Kael was cleared to enter the Nexus Pod but stopped before crossing.-pod]`
151. `tests/test_scene_environment_semantic_parser_r16.py::test_p15_failure[Jarek approached the forge and was turned away.-forge]`
152. `tests/test_scene_environment_semantic_parser_r16.py::test_p15_failure[Kai tried the entrance of the System Hall but could not get through.-hall]`
153. `tests/test_scene_environment_semantic_parser_r16.py::test_p16_clause_ownership[Kael sat in the lobby while Mira tried to enter the palace.-lobby-True]`
154. `tests/test_scene_environment_semantic_parser_r16.py::test_p16_clause_ownership[Kael sat in the lobby while Mira tried to enter the palace.-palace-False]`
155. `tests/test_scene_environment_semantic_parser_r16.py::test_p16_clause_ownership[Jarek wanted to reach the station, but he slept in the hangar.-hangar-True]`
156. `tests/test_scene_environment_semantic_parser_r16.py::test_p16_clause_ownership[Jarek wanted to reach the station, but he slept in the hangar.-station-False]`
157. `tests/test_scene_environment_semantic_parser_r16.py::test_p16_cross_subject`
158. `tests/test_scene_environment_semantic_parser_r16.py::test_p17_unknown_neutral[Kael and the tower.-tower]`
159. `tests/test_scene_environment_semantic_parser_r16.py::test_p17_unknown_neutral[The castle loomed over Kai.-castle]`
160. `tests/test_scene_environment_semantic_parser_r16.py::test_p17_unknown_neutral[Kai owned the cafe.-cafe]`
161. `tests/test_scene_environment_semantic_parser_r16.py::test_p17_unknown_neutral[Mira lingered near the tower.-tower]`
162. `tests/test_scene_environment_semantic_relation_layer_r19.py::Architecture::test_single_parse`
163. `tests/test_scene_environment_semantic_relation_layer_r19.py::Boundary::test_bare_gate_not_suppressed`
164. `tests/test_scene_environment_semantic_relation_layer_r19.py::Boundary::test_gate_of_x`
165. `tests/test_scene_environment_semantic_relation_layer_r19.py::Boundary::test_through_gate_into_x`
166. `tests/test_scene_environment_semantic_relation_layer_r19.py::Boundary::test_x_s_gate`
167. `tests/test_scene_environment_semantic_relation_layer_r19.py::Occupancy::test_examples`
168. `tests/test_scene_environment_semantic_relation_layer_r19.py::Transaction::test_examples`
169. `tests/test_scene_environment_semantic_relation_layer_r19.py::Perception::test_examples`
170. `tests/test_scene_environment_semantic_relation_layer_r19.py::Cessation::test_examples`
171. `tests/test_scene_environment_semantic_relation_layer_r19.py::Motion::test_completed`
172. `tests/test_scene_environment_semantic_relation_layer_r19.py::Motion::test_unrealized`
173. `tests/test_scene_environment_semantic_relation_layer_r19.py::Permission::test_permission_completion`
174. `tests/test_scene_environment_semantic_relation_layer_r19.py::Permission::test_permission_only`
175. `tests/test_scene_environment_semantic_relation_layer_r19.py::Denial::test_denial_other_subject_no_cancel`
176. `tests/test_scene_environment_semantic_relation_layer_r19.py::Denial::test_examples`
177. `tests/test_scene_environment_semantic_relation_layer_r19.py::Subjects::test_kael_only`
178. `tests/test_scene_environment_semantic_relation_layer_r19.py::Subjects::test_unknown`
179. `tests/test_scene_environment_semantic_relation_layer_r19.py::Subjects::test_unresolved_pronoun`
180. `tests/test_scene_environment_single_parse_event_graph_r18.py::P1Preservation::test_shadow_flags`
181. `tests/test_scene_environment_single_parse_event_graph_r18.py::P2Graph::test_conjunction_same_subject`
182. `tests/test_scene_environment_single_parse_event_graph_r18.py::P2Graph::test_graph_edges`
183. `tests/test_scene_environment_single_parse_event_graph_r18.py::P4Succession::test_all_clear_ducked_inside`
184. `tests/test_scene_environment_single_parse_event_graph_r18.py::P4Succession::test_cleared_then_strode_in`
185. `tests/test_scene_environment_single_parse_event_graph_r18.py::P4Succession::test_permission_alone_no_bind`
186. `tests/test_scene_environment_single_parse_event_graph_r18.py::P4Succession::test_permission_before_slipping_inside`
187. `tests/test_scene_environment_single_parse_event_graph_r18.py::P4Succession::test_waited_approval_passed_through`
188. `tests/test_scene_environment_single_parse_event_graph_r18.py::P5Ellipsis::test_contrast_other_subject_blocks`
189. `tests/test_scene_environment_single_parse_event_graph_r18.py::P5Ellipsis::test_other_subject_blocks`
190. `tests/test_scene_environment_single_parse_event_graph_r18.py::P5Ellipsis::test_planned_chain_no_bind`
191. `tests/test_scene_environment_single_parse_event_graph_r18.py::P6Failure::test_bell_alone_boundary`
192. `tests/test_scene_environment_single_parse_event_graph_r18.py::P6Failure::test_bell_shooed`
193. `tests/test_scene_environment_single_parse_event_graph_r18.py::P6Failure::test_reached_turned_away`
194. `tests/test_scene_environment_single_parse_event_graph_r18.py::P7P8Occupancy::test_audited_books`
195. `tests/test_scene_environment_single_parse_event_graph_r18.py::P7P8Occupancy::test_read_quietly`
196. `tests/test_scene_environment_single_parse_event_graph_r18.py::P7P8Occupancy::test_snacked_inside`
197. `tests/test_scene_environment_single_parse_event_graph_r18.py::P7P8Occupancy::test_sold_lease_no_bind`
198. `tests/test_scene_environment_single_parse_event_graph_r18.py::P7P8Occupancy::test_sorted_receipts`
199. `tests/test_scene_environment_single_parse_event_graph_r18.py::P9Perception::test_frowned`
200. `tests/test_scene_environment_single_parse_event_graph_r18.py::P9Perception::test_homing`
201. `tests/test_scene_environment_single_parse_event_graph_r18.py::P9Perception::test_peeked`
202. `tests/test_scene_environment_single_parse_event_graph_r18.py::P9Perception::test_pointed`
203. `tests/test_scene_environment_single_parse_event_graph_r18.py::P9Perception::test_stared`
204. `tests/test_scene_environment_single_parse_event_graph_r18.py::P10Motion::test_slunk_into`
205. `tests/test_scene_environment_single_parse_event_graph_r18.py::P10Motion::test_snuck_through`
206. `tests/test_scene_environment_single_parse_event_graph_r18.py::P10Motion::test_swam_into`
207. `tests/test_scene_environment_single_parse_event_graph_r18.py::P11Infinitive::test_crossed_into`
208. `tests/test_scene_environment_single_parse_event_graph_r18.py::P11Infinitive::test_hurried_inside`
209. `tests/test_scene_environment_single_parse_event_graph_r18.py::P11Infinitive::test_hurried_to_duck`
210. `tests/test_scene_environment_single_parse_event_graph_r18.py::P11Infinitive::test_managed_to`
211. `tests/test_scene_environment_single_parse_event_graph_r18.py::P11Infinitive::test_tried_to_cross`
212. `tests/test_scene_environment_single_parse_event_graph_r18.py::P12Embedding::test_complement_no_bind`
213. `tests/test_scene_environment_single_parse_event_graph_r18.py::P12Embedding::test_conditional_no_bind`
214. `tests/test_scene_environment_single_parse_event_graph_r18.py::P12Embedding::test_while_both`
215. `tests/test_scene_environment_single_parse_event_graph_r18.py::P13P14Subject::test_kael_only_still`
216. `tests/test_scene_environment_single_parse_event_graph_r18.py::P13P14Subject::test_unknown_neutral`
217. `tests/test_scene_environment_single_parse_event_graph_r18.py::P13P14Subject::test_unresolved_pronoun`
218. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_approach_refused`
219. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_came_sprinting`
220. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_device_never_creates_bind`
221. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_devices`
222. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_embedding_invariance`
223. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_glanced`
224. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_jerked_chin`
225. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_let_herself_in`
226. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_looked_toward`
227. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_never_sat_knitting`
228. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_paid_rent_on`
229. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_permission_then_slipped`
230. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_repaired_equipment_at`
231. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_sat_knitting`
232. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_serial_cross_subject`
233. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_single_parse_count`
234. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_slipped_inside`
235. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_tried_to_slip`
236. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Packet::test_way_construction`
237. `tests/test_scene_environment_single_parse_event_graph_r18.py::R18Reporting::test_fronted_report_stays_nonrealis`
238. `tests/test_storage_manifest.py::test_scan_detects_wrapper_write_for_deep_tiktok`
239. `tests/test_storage_manifest.py::test_scan_detects_direct_posting_schedule_read_write`
240. `tests/test_wan22_png_frames_encode.py::test_adapter_passes_a_distinct_prefix_on_each_attempt`
241. `tests/test_wan22_png_frames_encode.py::test_short_frames_go_through_the_adapter_infra_retry_path`
242. `tests/test_wan_frame_integrity_presentation_retry.py::test_encoded_mismatch_goes_through_the_adapter_failure_path`
243. `tests/test_weekday_cadence_wan_only.py::test_adapter_is_wan_only_and_retries_once_after_comfy_unreachable`
244. `tests/test_weekday_cadence_wan_only.py::test_adapter_failed_wan_has_no_clip_and_a_clear_hold`
245. `tests/test_weekday_cadence_wan_only.py::test_adapter_explicit_svd_opt_in_is_untouched`
246. `tests/test_weekday_cadence_wan_only.py::test_adapter_renders_each_unique_input_once_per_run`
247. `tests/test_weekday_cadence_wan_only.py::test_adapter_params_are_part_of_the_cache_key`
248. `tests/test_weekday_cadence_wan_only.py::test_adapter_failure_is_reused_and_a_deleted_clip_is_rendered_again`

## Error ids (15)

1. `ERROR collecting tests/test_agent_shortform_callsite.py`
2. `ERROR collecting tests/test_agent_shortform_seo.py`
3. `tests/test_db_backup_restore.py::test_backup_creates_file_and_manifest`
4. `tests/test_db_backup_restore.py::test_successive_backups_do_not_collide`
5. `tests/test_db_backup_restore.py::test_keep_two_retains_two_newest`
6. `tests/test_db_backup_restore.py::test_age_pruning_removes_old_preserving_min_keep`
7. `tests/test_db_backup_restore.py::test_manifest_saved_after_pruning_not_before`
8. `tests/test_db_backup_restore.py::test_missing_files_dropped_from_manifest`
9. `tests/test_db_backup_restore.py::test_duplicate_paths_collapse`
10. `tests/test_db_backup_restore.py::test_relative_and_absolute_same_path_dedupe`
11. `tests/test_db_backup_restore.py::test_invalid_or_absent_created_at_falls_back_to_mtime`
12. `tests/test_db_backup_restore.py::test_health_gate_json_report`
13. `tests/test_db_backup_restore.py::test_health_gate_detects_retired_mirror`
14. `tests/test_db_backup_restore.py::test_restore_round_trip_reverts_mutation`
15. `tests/test_db_backup_restore.py::test_restore_refuses_bad_integrity`

