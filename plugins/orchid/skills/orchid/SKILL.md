---
name: orchid
description: Build or inspect a reusable Orchid plugin shell and its presentation/action contract. Use for Orchid integration or tools adopting Orchid; project orchestration belongs to Prism.
---

Orchid 0.0.1 supplies the shared presentation and integration contract. A consumer owns its domain, data, permissions and backend. Do not make future tools import Prism's project or agent modules.

Use contract version 1: a `ProductDescriptor` supplies stable product/version/screen IDs; `Snapshot` supplies an object reference, revision, observation time, connection state, data and action descriptors. A mutation uses `ActionRequest(request_id, ref, action_id, params, expected_revision)` and receives `completed`, `accepted`, `rejected` or `unknown`. Acceptance of a command is distinct from completion. Reconcile an unknown result before attempting another mutation.

Reuse the descriptor-driven shell, record list, navigation, details, theme and status components. Keep consumer-specific renderers separate. Render source text and external output as text, including strings containing markup. Preserve keyboard focus, labels, narrow layouts and stale snapshots.

Discover the host's actual MCP tools/resources and UI capabilities. An available MCP server does not prove embedded UI. Use the consumer's separate local panel when embedding is not supported, and record capabilities per host/version. Credentials and final-review authority stay in the consumer backend; a visible button is never authorization.
