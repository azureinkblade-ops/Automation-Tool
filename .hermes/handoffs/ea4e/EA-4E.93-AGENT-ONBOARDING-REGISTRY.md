# EA-4E.93 Agent onboarding registry

Status: NON-LIVE REGISTRY HARDENING / FULL COMMUNICATION HOLD.

The existing receiver registry is the code entry point for new agent
adapters. This checkpoint rejects duplicate and tampered receiver
descriptors, missing or mismatched adapter bindings, and attempts to
replace an already registered adapter under the same ID. Descriptor
collections are frozen at construction. The onboarding document records
the separate identity, registration, qualification, authority, and
activation steps.

The focused registry test passed 19 cases before the final registration
guard. The final non-live adjacent run passed 196 tests with one parser
replay case deselected because its captured local JSONL file is absent in
this sandbox. The same 196 passed from isolated staged tree
`5f0d9fa8b23357752f0b9de6158896199eff7225`. A broader run's 15
OpenCode pipe-test failures were caused by the strict non-live process
guard blocking local Python subprocess fixtures; they are not evidence
of a receiver regression or a passing end-to-end path.

No agent was added to qualified routing. Kilo and OpenCode remain the
frozen production receiver set; Codex has a separate non-live adapter
path; Grok remains explicitly excluded from production routing. No real
receiver, model, Docker, GPU, ComfyUI, handoff, or production action ran.
The multi-agent communication goal remains incomplete.
