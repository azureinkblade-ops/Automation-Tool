# Agent onboarding boundary

Hermes owns governance decisions. An agent record, receiver descriptor,
adapter registration, route qualification, execution authorization, and
production activation are different steps. None implies the next.

## Where to add an agent

1. Add the agent's governance identity under the `hermes.agent` schema and
   keep its authority no broader than its reviewed role.
2. Implement the receiver-neutral `ReceiverAdapter` contract in a dedicated
   module. Construct a descriptor with `build_receiver_descriptor()` from
   `tools/hermes_core/receiver_registry.py`; a disabled descriptor may be
   recorded without making the agent runnable.
3. Register the adapter explicitly with `register_adapter()`. Duplicate IDs,
   invalid descriptor hashes, absent adapters, and adapter identity/version
   mismatches fail closed. Adapter registration does not qualify a route.
4. Qualify the pinned binary, transport, output schema, model binding,
   child policy, cleanup, and replay behavior with independent evidence.
   Only a separately reviewed change to the frozen qualified-receiver set
   in `receiver_router.py` can make a route selectable.
5. Execution still requires a separate authority artifact and the runtime's
   activation gates. Do not infer permission from a registry entry or a
   successful fake test.

The current frozen production wiring supports only Kilo and OpenCode.
Codex has a separate non-live adapter qualification path. Grok is explicitly
excluded from current production routing. Its transport and authority
contract must be specified and reviewed before any adapter could be
qualified; adding a disabled candidate must not remove that exclusion.

This document is an onboarding location, not an authorization to call a
receiver, model, external service, or production path.
