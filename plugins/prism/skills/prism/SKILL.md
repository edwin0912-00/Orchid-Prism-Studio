---
name: prism
description: Continue and control persistent Prism projects through MCP, including native agent sessions, context, tasks, handoff and delivery evidence. Use when the user selects Prism or a prism:// project link.
---

Use `prism_catalog` to select the project, then `prism_timeline` for its recent conversation and `prism_project` for current agent/route state. A `prism://project/<uuid>` link selects a project; opening it never launches a model. If a new host chat has no unique verified binding, ask which project once or attach its exact native source; never guess from the last-used project.

The project conversation is the primary view. Show the latest user, lead and child-agent replies, visible tool activity and real provider approval state. `prism_open` opens the local chat panel. To continue there, send from its composer; through MCP use the advertised `conversation.send` action with a fresh request ID and current revision. If one verified idle read-only native owner exists, Prism resumes it exactly. Otherwise Prism may select an eligible subscription route or the user can choose one. The lead chat reads the project; writable code work runs through an owned task worktree. `accepted` means admission, not a finished reply; read the exact `prism_result` operation before claiming completion. An `unknown` outcome must be reconciled, never resent with a new ID.

Submit only actions advertised by the current snapshot, with a fresh request ID and its expected revision. Reuse the same request ID when checking a lost response. Keep queued, dispatching, running, awaiting review, accepted and integrated states distinct.

Resume the exact native session when the runtime supports it. Across runtimes, prepare a new source-linked continuation. Transfer ownership only after Prism has verified the successor's route, native result, workspace and packet hashes. The current owner remains responsible until activation succeeds; late results cannot bypass generation fencing.

Use recorded provider identities, usage windows, capabilities and project model locks. Unknown quota is unknown. Native runtimes retain process ownership; do not add another supervisor or bypass a rejected permission/model route. Worker credentials cannot approve their own work or activate a successor.

For delivery, use the project's task/worktree/commit/PR/check/review bindings as secondary evidence. New commits invalidate old review evidence. Publish, merge or spend only under the stored project policy and the user's authorization. Keep raw conversations and credentials private.

When the user wants to monitor parallel work, call `prism_panel` with the exact project ID. In an MCP Apps host, its three compact views show up to 200 supervised lanes, one selected agent's source-backed activity, and distinct route/account limit windows. A lane is not a simultaneous process; a native reply is not an accepted result. Unknown child tokens, process load, or account limits stay unknown. `prism_runtime_snapshot` reads one selected lane without launching an agent. `prism_open` issues a short-lived **local** link to the separate full project workspace; never paste its bootstrap URL into logs or conversation. Temporary Internet access is not enabled. Tool discovery, an MCP result, or a browser simulation does not prove the Codex/Claude host rendered the card; verify each host's actual iframe and refresh separately.

If this Codex or Claude Code host does not render MCP Apps, call `prism_monitor_open` with the exact selected project ID when the user asks to open monitoring. It opens the authenticated local 200-lane browser monitor on this Mac and returns no bootstrap URL. The project conversation, task/review actions and provider settings remain in the separate web workspace.
