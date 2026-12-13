import assert from "node:assert/strict";
import fs from "node:fs";

const source = fs.readFileSync(new URL("./ui/gateway-client.js", import.meta.url), "utf8");
const moduleUrl = `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
const { createBrowserAdapter } = await import(moduleUrl);
const projectId = "11111111-1111-4111-8111-111111111111";
const requests = [];
const adapter = createBrowserAdapter({
  location: { hash: "", pathname: "/index.html", search: `?project_id=${projectId}` },
  fetch: async (url, init = {}) => {
    requests.push({ url, init });
    return { ok: true, json: async () => ({ csrf: "fixture-csrf" }) };
  },
});

await adapter.ready;
await adapter.timeline(projectId, 20, 25, 9);
await adapter.timeline(projectId, 30, 50);
assert.match(requests[1].url, /\/timeline\?project_id=11111111-1111-4111-8111-111111111111&after=20&limit=25&before=9$/);
assert.match(requests[2].url, /\/timeline\?project_id=11111111-1111-4111-8111-111111111111&after=30&limit=50$/);
assert.throws(() => adapter.timeline(projectId, -1), /invalid cursor/);
assert.throws(() => adapter.timeline(projectId, 0, 101), /invalid limit/);
assert.throws(() => adapter.timeline(projectId, 0, 50, 0), /invalid before cursor/);
console.log("Timeline gateway query and cursor checks passed");
