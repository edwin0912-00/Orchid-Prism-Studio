import http.client
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
import uuid
from http.cookies import SimpleCookie

from loopback_gateway import LoopbackGateway, MAX_ASSET_BYTES, MAX_BODY_BYTES, SESSION_TTL


class _Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class GatewayHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ui = Path(self.temp.name)
        (self.ui / "index.html").write_text("<main>panel</main>", encoding="utf-8")
        (self.ui / "gateway-client.js").write_text("export {}", encoding="utf-8")
        self.clock = _Clock()
        self.project = str(uuid.uuid4())
        self.operation = str(uuid.uuid4())
        self.calls = []
        self.closed = []

        def api(method, path, data, context):
            self.calls.append((method, path, data, context))
            if path == "/descriptor":
                return {"label": "<script>literal</script>"}
            if path.startswith("/snapshot"):
                return {"data": "source <script> stays data"}
            if path == "/actions":
                return {"status": "accepted", "operation_id": self.operation}
            return {"ok": True}

        def factory(session_id, expires_at):
            return {"principal": "server-only", "session": session_id, "expires_at": expires_at}

        self.gateway = LoopbackGateway(api, self.ui, factory, self.closed.append, self.clock, 0)
        self.origin = self.gateway.start()
        self.host = self.origin.removeprefix("http://")
        self.connection = http.client.HTTPConnection("127.0.0.1", int(self.host.rsplit(":", 1)[1]), timeout=3)

    def tearDown(self):
        self.connection.close()
        self.gateway.close()
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        request_headers = {"Host": self.host}
        if headers:
            request_headers.update(headers)
        encoded = None
        if body is not None:
            encoded = json.dumps(body, allow_nan=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        self.connection.request(method, path, body=encoded, headers=request_headers)
        response = self.connection.getresponse()
        raw = response.read()
        data = json.loads(raw) if response.getheader("Content-Type", "").startswith("application/json") else raw
        return response, data

    def handshake(self, project_id=None):
        url = self.gateway.open(project_id)
        nonce = url.rsplit("#bootstrap=", 1)[1]
        response, data = self.request(
            "POST", "/handshake", {"nonce": nonce}, {"Origin": self.origin}
        )
        self.assertEqual(response.status, 200)
        cookie = SimpleCookie(response.getheader("Set-Cookie"))
        session = cookie["prism_session"].value
        return data["csrf"], session

    def test_valid_handshake_reads_and_action_receive_opaque_context(self):
        csrf, session = self.handshake(self.project)
        headers = {"Origin": self.origin, "Cookie": f"prism_session={session}"}
        response, descriptor = self.request("GET", "/descriptor", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(descriptor["label"], "<script>literal</script>")
        response, snapshot = self.request(
            "GET", f"/snapshot?project_id={self.project}", headers=headers
        )
        self.assertEqual(response.status, 200)
        self.assertIn("<script>", snapshot["data"])
        response, events = self.request(
            "GET", f"/events?project_id={self.project}&after=0", headers=headers
        )
        self.assertEqual(response.status, 200)
        self.assertTrue(events["ok"])
        timeline_path = f"/timeline?project_id={self.project}&after=0&limit=1"
        response, timeline = self.request("GET", timeline_path, headers=headers)
        self.assertEqual(response.status, 200)
        self.assertTrue(timeline["ok"])
        self.assertEqual(self.calls[-1][1], timeline_path)
        calls_before_bad_limit = len(self.calls)
        response, _ = self.request(
            "GET", f"/timeline?project_id={self.project}&after=0&limit=101", headers=headers
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(len(self.calls), calls_before_bad_limit)
        response, operation = self.request(
            "GET", f"/result?operation_id={self.operation}", headers=headers
        )
        self.assertEqual(response.status, 200)
        self.assertTrue(operation["ok"])
        response, result = self.request(
            "POST",
            "/actions",
            {"action_id": "safe", "params": {"text": "<script>data</script>"}},
            {**headers, "X-CSRF-Token": csrf},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.calls[-1][3]["principal"], "server-only")
        self.assertNotIn(session, json.dumps(result))

    def test_runtime_read_uses_existing_browser_session_and_strict_lane_id(self):
        _csrf, session = self.handshake(self.project)
        path = f"/runtime?project_id={self.project}&after_message=0&after_event=0"
        response, result = self.request("GET", path, headers={"Cookie": f"prism_session={session}"})
        self.assertEqual(response.status, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(self.calls[-1][1], path)
        self.assertEqual(self.calls[-1][3]["principal"], "server-only")
        calls = len(self.calls)
        for bad in (path + "&selected_lane_id=worker:short",
                    path.replace("after_message=0", "after_message=-1"),
                    path + "&surprise=1"):
            response, _ = self.request("GET", bad, headers={"Cookie": f"prism_session={session}"})
            self.assertEqual(response.status, 400)
        response, _ = self.request("GET", path)
        self.assertEqual(response.status, 401)
        self.assertEqual(len(self.calls), calls)

    def test_wrong_host_origin_and_csrf_are_rejected(self):
        _csrf, session = self.handshake()
        base = {"Cookie": f"prism_session={session}"}
        response, _ = self.request("GET", "/descriptor", headers={**base, "Host": "localhost"})
        self.assertEqual(response.status, 403)
        response, _ = self.request(
            "GET", "/descriptor", headers={**base, "Origin": "http://foreign.invalid"}
        )
        self.assertEqual(response.status, 403)
        response, _ = self.request(
            "POST",
            "/actions",
            {"action_id": "safe"},
            {**base, "Origin": self.origin, "X-CSRF-Token": "wrong"},
        )
        self.assertEqual(response.status, 403)

    def test_nonce_reuse_expiry_and_session_revocation(self):
        url = self.gateway.open()
        nonce = url.rsplit("#bootstrap=", 1)[1]
        response, _ = self.request("POST", "/handshake", {"nonce": nonce}, {"Origin": self.origin})
        self.assertEqual(response.status, 200)
        response, _ = self.request("POST", "/handshake", {"nonce": nonce}, {"Origin": self.origin})
        self.assertEqual(response.status, 403)
        csrf, session = self.handshake()
        self.clock.value += SESSION_TTL + 1
        response, _ = self.request(
            "GET", "/descriptor", headers={"Origin": self.origin, "Cookie": f"prism_session={session}"}
        )
        self.assertEqual(response.status, 401)
        self.assertNotIn("/close", [call[1] for call in self.calls])
        self.assertTrue(self.closed)
        csrf, session = self.handshake()
        response, _ = self.request(
            "POST",
            "/close",
            {},
            {"Origin": self.origin, "Cookie": f"prism_session={session}", "X-CSRF-Token": csrf},
        )
        self.assertEqual(response.status, 200)
        response, _ = self.request(
            "GET", "/descriptor", headers={"Origin": self.origin, "Cookie": f"prism_session={session}"}
        )
        self.assertEqual(response.status, 401)

    def test_initial_catalog_snapshot_and_refresh_session(self):
        csrf, session = self.handshake()
        headers = {"Cookie": f"prism_session={session}"}
        response, snapshot = self.request("GET", "/snapshot", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertIn("<script>", snapshot["data"])
        response, resumed = self.request("GET", "/session", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(resumed["csrf"], csrf)
        self.assertIsNone(resumed["project_id"])
        self.clock.value += SESSION_TTL + 1
        response, _ = self.request("GET", "/session", headers=headers)
        self.assertEqual(response.status, 401)
        self.assertTrue(self.closed)

    def test_body_limit_traversal_and_security_headers(self):
        url = self.gateway.open()
        nonce = url.rsplit("#bootstrap=", 1)[1]
        response, _ = self.request(
            "POST", "/handshake", {"nonce": nonce, "padding": "x" * MAX_BODY_BYTES}, {"Origin": self.origin}
        )
        self.assertEqual(response.status, 413)
        self.connection.request("GET", "/assets/../loopback_gateway.py", headers={"Host": self.host})
        response = self.connection.getresponse()
        self.assertEqual(response.status, 404)
        response.read()
        self.connection.request("GET", "/index.html", headers={"Host": self.host})
        response = self.connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.read(), b"<main>panel</main>")

    def test_symlink_and_oversized_assets_are_rejected(self):
        try:
            (self.ui / "prism.js").symlink_to(self.ui / "index.html")
        except OSError as error:
            self.skipTest(f"symlink unavailable: {error}")
        self.connection.request("GET", "/prism.js", headers={"Host": self.host})
        response = self.connection.getresponse()
        self.assertEqual(response.status, 404)
        response.read()
        (self.ui / "styles.css").write_bytes(b"x" * (MAX_ASSET_BYTES + 1))
        self.connection.request("GET", "/styles.css", headers={"Host": self.host})
        response = self.connection.getresponse()
        self.assertEqual(response.status, 404)
        response.read()

    def test_callback_errors_are_sanitized(self):
        _csrf, session = self.handshake()

        def broken(*_args):
            raise RuntimeError("private backend secret")

        self.gateway.api = broken
        response, payload = self.request(
            "GET", "/descriptor", headers={"Cookie": f"prism_session={session}"}
        )
        self.assertEqual(response.status, 502)
        self.assertEqual(payload, {"error": "backend unavailable"})
        self.assertNotIn("private backend secret", json.dumps(payload))

    def test_slow_callback_does_not_block_assets(self):
        started = threading.Event()
        release = threading.Event()
        original = self.gateway.api

        def slow(method, path, data, context):
            if path == "/actions":
                started.set()
                release.wait(3)
            return original(method, path, data, context)

        self.gateway.api = slow
        csrf, session = self.handshake()
        action_result = {}

        def send_action():
            connection = http.client.HTTPConnection("127.0.0.1", int(self.host.rsplit(":", 1)[1]), timeout=3)
            try:
                payload = json.dumps({"action_id": "slow"}).encode()
                connection.request(
                    "POST",
                    "/actions",
                    body=payload,
                    headers={
                        "Host": self.host,
                        "Origin": self.origin,
                        "Cookie": f"prism_session={session}",
                        "X-CSRF-Token": csrf,
                        "Content-Type": "application/json",
                    },
                )
                response = connection.getresponse()
                action_result["status"] = response.status
                response.read()
            finally:
                connection.close()

        worker = threading.Thread(target=send_action)
        worker.start()
        self.assertTrue(started.wait(1), "slow callback did not start")
        asset_connection = http.client.HTTPConnection(
            "127.0.0.1", int(self.host.rsplit(":", 1)[1]), timeout=1
        )
        try:
            asset_connection.request("GET", "/index.html", headers={"Host": self.host})
            response = asset_connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
        finally:
            asset_connection.close()
            release.set()
            worker.join(timeout=3)
        self.assertEqual(action_result.get("status"), 200)

    def test_get_may_omit_origin_but_post_may_not(self):
        csrf, session = self.handshake()
        response, _ = self.request("GET", "/descriptor", headers={"Cookie": f"prism_session={session}"})
        self.assertEqual(response.status, 200)
        response, _ = self.request(
            "POST", "/actions", {}, {"Cookie": f"prism_session={session}", "X-CSRF-Token": csrf}
        )
        self.assertEqual(response.status, 403)


class GatewayClientNodeTests(unittest.TestCase):
    def test_bootstrap_and_refresh_session_fetches(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        script = r'''
const calls = [];
let replaced = null;
globalThis.window = {
  history: {replaceState(_state, _title, value) { replaced = value; }},
};
globalThis.fetch = async (path, options = {}) => {
  calls.push([path, options.method || "GET"]);
  const payload = path === "/handshake"
    ? {csrf: "csrf-bootstrap", project_id: null}
    : path === "/session"
      ? {csrf: "csrf-refresh", project_id: null}
      : {ok: true};
  return {ok: true, status: 200, json: async () => payload};
};
import fs from "node:fs/promises";
const source = await fs.readFile("./ui/gateway-client.js", "utf8");
const {createBrowserAdapter} = await import(`data:text/javascript,${encodeURIComponent(source)}`);
const firstLocation = {hash: "#bootstrap=one-use", pathname: "/index.html", search: ""};
const first = createBrowserAdapter({location: firstLocation, fetch: globalThis.fetch});
await first.ready;
await first.snapshot();
const project = "11111111-1111-4111-8111-111111111111";
const lane = "worker:" + "0".repeat(64);
await first.runtime(project, lane);
if (calls[2][0] !== `/runtime?project_id=${project}&after_message=0&after_event=0&selected_lane_id=${encodeURIComponent(lane)}`)
  throw new Error("runtime call was not project scoped");
let invalidLaneRejected = false;
try { await first.runtime(project, "worker:bad"); } catch { invalidLaneRejected = true; }
if (!invalidLaneRejected || calls.length !== 3) throw new Error("invalid lane reached gateway");
if (replaced !== "/index.html") throw new Error("bootstrap fragment was not removed");
if (calls[0][0] !== "/handshake" || calls[1][0] !== "/snapshot") throw new Error("bootstrap calls wrong");
const secondLocation = {hash: "", pathname: "/index.html", search: ""};
const second = createBrowserAdapter({location: secondLocation, fetch: globalThis.fetch});
await second.ready;
await second.descriptor();
if (calls[3][0] !== "/session" || calls[4][0] !== "/descriptor") throw new Error("refresh calls wrong");
'''
        result = subprocess.run(
            [node, "--input-type=module", "-e", script],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()
