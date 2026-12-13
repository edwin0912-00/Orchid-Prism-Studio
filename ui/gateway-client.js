/* The browser sees only this short-lived session adapter, never the private socket credential. */
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const LANE = /^(?:worker:[0-9a-f]{64}|attempt:[0-9a-f-]{36})$/;

function browserLocation() {
  if (typeof window === "undefined" || !window.location) {
    throw new Error("browser location unavailable");
  }
  return window.location;
}

function readBootstrap(location) {
  const fragment = location.hash.startsWith("#") ? location.hash.slice(1) : location.hash;
  if (!fragment) return null;
  const params = new URLSearchParams(fragment);
  const nonce = params.get("bootstrap");
  if (!nonce || params.getAll("bootstrap").length !== 1) throw new Error("missing bootstrap");
  const clean = `${location.pathname}${location.search}`;
  if (!globalThis.window?.history) throw new Error("browser history unavailable");
  globalThis.window.history.replaceState(null, "", clean);
  return nonce;
}

function projectFromLocation(location) {
  const projectId = new URLSearchParams(location.search).get("project_id");
  if (projectId && !UUID.test(projectId)) throw new Error("invalid project");
  return projectId;
}

function id(value, name) {
  if (typeof value !== "string" || !UUID.test(value)) throw new Error(`invalid ${name}`);
  return value;
}

async function responseData(response) {
  const data = await response.json();
  if (!response.ok) {
    const error = new Error("gateway request failed");
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

export function createBrowserAdapter(options = {}) {
  const location = options.location || browserLocation();
  const fetchImpl = options.fetch || globalThis.fetch;
  if (typeof fetchImpl !== "function") throw new Error("fetch unavailable");

  const bootstrap = readBootstrap(location);
  let csrf = null;
  let closed = false;
  let projectId = projectFromLocation(location);

  const handshake = (async () => {
    const data = bootstrap
      ? await responseData(
          await fetchImpl("/handshake", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ nonce: bootstrap }),
          }),
        )
      : await responseData(await fetchImpl("/session", { method: "GET", credentials: "same-origin" }));
    if (typeof data.csrf !== "string" || !data.csrf) throw new Error("invalid handshake response");
    if (!projectId && data.project_id !== null && data.project_id !== undefined) {
      projectId = id(data.project_id, "project_id");
    }
    csrf = data.csrf;
    return data;
  })();

  async function get(path) {
    if (closed) throw new Error("gateway session closed");
    await handshake;
    return responseData(await fetchImpl(path, { method: "GET", credentials: "same-origin" }));
  }

  async function post(path, data) {
    if (closed) throw new Error("gateway session closed");
    await handshake;
    return responseData(
      await fetchImpl(path, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify(data === undefined ? {} : data),
      }),
    );
  }

  return {
    ready: handshake,
    descriptor: () => get("/descriptor"),
    snapshot: (requestedProjectId = projectId) =>
      requestedProjectId === null || requestedProjectId === undefined
        ? get("/snapshot")
        : get(`/snapshot?project_id=${encodeURIComponent(id(requestedProjectId, "project_id"))}`),
    events: (requestedProjectId = projectId, after = 0) => {
      if (!Number.isSafeInteger(after) || after < 0) throw new Error("invalid cursor");
      return get(`/events?project_id=${encodeURIComponent(id(requestedProjectId, "project_id"))}&after=${after}`);
    },
    timeline: (requestedProjectId = projectId, after = 0, limit = 50, before = null) => {
      if (!Number.isSafeInteger(after) || after < 0) throw new Error("invalid cursor");
      if (!Number.isSafeInteger(limit) || limit < 1 || limit > 100) throw new Error("invalid limit");
      if (before !== null && (!Number.isSafeInteger(before) || before < 1)) throw new Error("invalid before cursor");
      const older = before === null ? "" : `&before=${before}`;
      return get(`/timeline?project_id=${encodeURIComponent(id(requestedProjectId, "project_id"))}&after=${after}&limit=${limit}${older}`);
    },
    runtime: (requestedProjectId = projectId, selectedLaneId = null) => {
      if (selectedLaneId !== null && (typeof selectedLaneId !== "string" || !LANE.test(selectedLaneId)))
        throw new Error("invalid selected lane");
      const selected = selectedLaneId === null ? "" : `&selected_lane_id=${encodeURIComponent(selectedLaneId)}`;
      return get(`/runtime?project_id=${encodeURIComponent(id(requestedProjectId, "project_id"))}&after_message=0&after_event=0${selected}`);
    },
    result: (operationId) => get(`/result?operation_id=${encodeURIComponent(id(operationId, "operation_id"))}`),
    action: (actionRequest) => post("/actions", actionRequest),
    close: async () => {
      if (closed) return;
      try {
        await post("/close", {});
      } finally {
        closed = true;
        csrf = null;
      }
    },
  };
}
