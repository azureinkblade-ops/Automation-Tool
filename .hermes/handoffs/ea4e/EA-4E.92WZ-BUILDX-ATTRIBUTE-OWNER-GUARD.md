# EA-4E.92WZ Buildx attribute-owner guard

Status: SOURCE-LEVEL OWNERSHIP FIX / NATIVE LAUNCHER HOLD.

After a Buildx creation owner claims an attribute list, direct closure of
that list is denied until owner cleanup is in progress and any attached
process owner is closed. This preserves the intended process, attributes,
job cleanup order for ordinary callers. Unclaimed attribute lists retain
their existing cleanup behavior.

The focused and adjacent injected suite passed 117 tests in the working
tree and in an isolated snapshot of staged tree
`927edd6f3431ca58d34d4c07de539e5dbbe2acec`. This is source-level
qualification, not a security boundary against object mutation or direct
native API calls.

Native job membership, hard-deadline child termination, zero active job
members, bounded output, plugin identity through load, and independent
builder/daemon locality remain unproven. No native process, Docker,
Buildx, model, GPU, receiver, handoff, or production action ran. Native
and production gates remain HOLD.
