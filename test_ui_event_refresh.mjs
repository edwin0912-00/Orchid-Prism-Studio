import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const source = fs.readFileSync(new URL("./ui/prism.js", import.meta.url), "utf8");
const from = source.indexOf("  async function loadProject(projectId");
const to = source.indexOf("\n  function openAction(", from);
assert(from >= 0 && to > from);

const state = {
  selectedProjectId: "project", eventCursor: 0, pending: new Set(),
  snapshot: { revision: 1 }, lastSnapshot: { revision: 1 }, connectionState: "current",
};
let revision = 2;
let snapshotReads = 0;
let eventsFail = false;
let snapshotFails = false;
const adapter = {
  events: async (_project, cursor) => {
    if (eventsFail) throw new Error("connection lost");
    return { events: cursor < revision - 1 ? [{ cursor: revision - 1, revision }] : [] };
  },
  snapshot: async () => {
    snapshotReads++;
    if (snapshotFails) throw new Error("snapshot unavailable");
    return { revision, observed_at: revision, connection_state: "current" };
  },
};
const context = { state, adapter, render() {}, list: value => Array.isArray(value) ? value : [],
  normalizeError: () => "offline" };
vm.createContext(context);
vm.runInContext(source.slice(from, to) + "\nthis.poll = pollEvents;", context);

await context.poll();
assert.equal(state.snapshot.revision, 2, "external events must refresh visible project data");
assert.equal(state.eventCursor, 1);
assert.equal(snapshotReads, 1);

revision = 3;
snapshotFails = true;
await context.poll();
assert.equal(state.eventCursor, 1, "do not acknowledge an event before the snapshot loads");
assert.equal(state.connectionState, "stale");

snapshotFails = false;
await context.poll();
assert.equal(state.snapshot.revision, 3);
assert.equal(state.eventCursor, 2);

eventsFail = true;
await context.poll();
assert.equal(state.connectionState, "stale", "a failed poll must not claim synchronization");

const gateStart = source.indexOf("function actionTargetGate(");
const gateEnd = source.indexOf("\nfunction heading(", gateStart);
assert(gateStart >= 0 && gateEnd > gateStart);
vm.runInContext(source.slice(gateStart, gateEnd) + "\nthis.gate = actionTargetGate;", context);
assert.equal(context.gate("review.request", { state: "accepted" }).allowed, false);
assert.equal(context.gate("task.retry", { state: "accepted" }).allowed, false);
assert.equal(context.gate("task.retry", { state: "rejected" }).allowed, true);
assert.equal(context.gate("attempt.cancel", { state: "running" }).allowed, false);
assert.equal(context.gate("attempt.cancel", { state: "running", native_handle: { runtime: "codex" } }).allowed, true);
assert.equal(context.gate("task.resume", { state: "awaiting_review", hasNativeSession: true }).allowed, true);

const worktreeStart = source.indexOf("function taskWorktreeReady(");
const worktreeEnd = source.indexOf("\nfunction taskCard(", worktreeStart);
assert(worktreeStart >= 0 && worktreeEnd > worktreeStart);
vm.runInContext(source.slice(worktreeStart, worktreeEnd) + "\nthis.worktreeReady = taskWorktreeReady;", context);
const task = { id: "task" };
const data = { github: [{ job_id: "task", binding: { local: { branch: "main", commit: "abc" } } }] };
assert.equal(context.worktreeReady(task, data), false, "a branch is not an isolated worktree");
data.github[0].binding.local.worktree = "/tmp/task-worktree";
assert.equal(context.worktreeReady(task, data), true);

const oldProject = "11111111-1111-4111-8111-111111111111";
const newProject = "22222222-2222-4222-8222-222222222222";
let finishOldSnapshot;
context.UUID = /^[0-9a-f-]{36}$/i;
context.refreshUrl = () => {};
vm.runInContext(source.slice(source.indexOf("  function setProject("), source.indexOf("\n  function setCatalogSearch(")) +
  "\nthis.selectProject = setProject; this.loadProject = loadProject;", context);
state.selectedProjectId = oldProject;
state.snapshot = { revision: 3, ref: { object_id: oldProject } };
state.lastSnapshot = state.snapshot;
adapter.snapshot = projectId => projectId === oldProject
  ? new Promise(resolve => { finishOldSnapshot = resolve; })
  : Promise.resolve({ revision: 4, ref: { object_id: newProject }, connection_state: "current" });
const oldLoad = context.loadProject(oldProject);
context.selectProject(newProject);
assert.equal(state.snapshot, null, "switching projects must hide old actionable data immediately");
assert.equal(state.lastSnapshot, null, "old project data must not be a fallback for the new project");
finishOldSnapshot({ revision: 4, ref: { object_id: oldProject } });
await oldLoad;
await new Promise(resolve => setImmediate(resolve));
assert.equal(state.snapshot.ref.object_id, newProject, "late old response must not replace new project data");

console.log("Prism event refresh, stale-state, and action gate checks passed");
