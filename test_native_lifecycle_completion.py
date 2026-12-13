"""Focused native lifecycle checks against captured installed protocol shapes."""

from __future__ import annotations

import json
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid

from native_runtime import NativeRuntime, DispatchPacket, resume_identity_changed
from board import Store
import dispatcher as dispatcher_module
from dispatcher import DispatchRejected, Dispatcher
from attempts import Attempts


class CodexRPCFixture:
    def __init__(self, *, v2_limits=False, models=('example-codex-model-a',)) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.v2_limits = v2_limits
        self.models = models
        self.thread_id = "11111111-1111-4111-8111-111111111111"
        self.turn_id = "22222222-2222-4222-8222-222222222222"
        self.workspace = None
        self.status = 'inProgress'

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        if argv[1:4] == ["app-server", "daemon", "start"]:
            # The installed daemon start command is human-readable.  The route
            # supplies the independently verified socket; no output is parsed.
            return subprocess.CompletedProcess(argv, 0, "Codex app-server daemon started\n", "")
        if argv[1:3] == ["app-server", "--stdio"]:
            return self._rpc(argv, kwargs, account=True)
        if argv[1:3] == ["app-server", "proxy"]:
            return self._rpc(argv, kwargs)
        return subprocess.CompletedProcess(argv, 0, "Codex 0.155.0-alpha.9.2\n", "")

    def _rpc(self, argv, kwargs, *, account=False):
        lines = [json.loads(line) for line in (kwargs.get("input") or "").splitlines() if line.strip()]
        responses = []
        for message in lines:
            method = message.get("method")
            if method == "initialized":
                continue
            if method == "initialize":
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {"serverInfo": {"name": "codex"}}})
            elif method == "thread/start":
                self.workspace = message['params']['cwd']
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {"model": "example-codex-model-a", "modelProvider": "openai", "thread": {"id": self.thread_id}}})
            elif method == "thread/resume":
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {"model": "example-codex-model-a", "modelProvider": "openai", "thread": {"id": self.thread_id}}})
            elif method == "thread/read":
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {'thread': {
                    'id': self.thread_id, 'cwd': self.workspace, 'modelProvider': 'openai', 'model': 'example-codex-model-a',
                    'turns': [{'id': self.turn_id, 'status': self.status, 'items': []}]}}})
            elif method == "turn/start":
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {"turn": {"id": self.turn_id, "status": "inProgress"}}})
            elif method == "turn/interrupt":
                self.status = 'interrupted'
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            elif method == "account/read":
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {"requiresOpenaiAuth": False, "account": {"type": "chatgpt", "planType": "pro", "email": "fixture@example.invalid"}}})
            elif method == "account/rateLimits/read":
                limits = ({"rateLimitsByLimitId": {"codex": {"normalModelSlug": "example-codex-model-a",
                           "primary": {"windowDurationMins": 300, "usedPercent": 10},
                           "secondary": {"windowDurationMins": 10080, "usedPercent": 60}}}}
                          if self.v2_limits else
                          {"rateLimits": {"primary": {"windowDurationMins": 10080, "usedPercent": 1}, "secondary": None}})
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {"accountId": "acct-fixture", "ordinaryUsageAllowed": True,
                                  **limits, "credits": {"hasCredits": False, "unlimited": False}}})
            elif method == "model/list" and self.models is not None:
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {
                    "data": [{"model": model, "hidden": False} for model in self.models],
                    "nextCursor": None}})
        return subprocess.CompletedProcess(argv, 0, "\n".join(json.dumps(item) for item in responses) + "\n", "")


class PartialCodexReadFixture:
    def __init__(self, workspace: str, prompt: str, *, ambiguous: bool = False):
        self.workspace = workspace
        self.prompt = prompt
        self.ambiguous = ambiguous
        self.calls = []
        self.thread_id = "01a0c788-aebf-7181-abb3-2419de536875"
        self.turn_id = "01a0c796-337f-7412-9f46-fac80e75f112"

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        lines = [json.loads(line) for line in (kwargs.get("input") or "").splitlines() if line.strip()]
        responses = []
        for message in lines:
            if message.get("method") == "initialize":
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {"codexHome": "/tmp/codex"}})
            elif message.get("method") == "thread/read":
                turns = [{"id": self.turn_id, "status": "completed", "items": [
                    {"type": "userMessage", "clientId": "cmd-recover", "content": [{"type": "text", "text": self.prompt}]},
                ]}]
                if self.ambiguous:
                    turns.append({"id": "01a0c796-337f-7412-9f46-fac80e75f113", "status": "completed", "items": [
                        {"type": "userMessage", "content": [{"type": "text", "text": self.prompt}]},
                    ]})
                # This notification is deliberately unrelated and has no JSON-RPC id.
                responses.append({"method": "thread/started", "params": {"thread": {"id": "foreign-thread"}}})
                responses.append({"jsonrpc": "2.0", "id": message["id"], "result": {"thread": {
                    "id": self.thread_id, "cwd": self.workspace, "modelProvider": "openai",
                    "model": "example-codex-model-a", "turns": turns}}})
        return subprocess.CompletedProcess(argv, 0, "\n".join(json.dumps(item) for item in responses) + "\n", "")


class NativeLifecycleCompletionTests(unittest.TestCase):
    def test_codex_partial_journal_recovers_exact_turn_without_start(self):
        prompt = "continue exact command cmd-recover"
        with tempfile.TemporaryDirectory() as directory:
            runner = PartialCodexReadFixture(directory, prompt)
            runtime = NativeRuntime({
                "id": "codex-configured", "provider": "codex", "executable": "/bin/codex",
                "profile": "/tmp/codex", "model": "example-codex-model-a", "effort": "medium",
                "enabled": True, "daemon_socket": "/tmp/codex.sock",
            }, runner=runner)
            handle = runtime.recover_codex_partial({
                "runtime": "codex", "profile": "/tmp/codex", "workspace": directory,
                "route_id": "codex-configured", "thread_id": runner.thread_id,
                "native_session_id": runner.thread_id, "read_only": True,
            }, prompt_hash=hashlib.sha256(prompt.encode()).hexdigest(),
                client_user_message_id="cmd-recover", expected_thread_id=runner.thread_id)
            self.assertEqual(handle["turn_id"], runner.turn_id)
            self.assertEqual(len(runner.calls), 1)
            payload = runner.calls[0][1]["input"]
            self.assertIn('"thread/read"', payload)
            self.assertNotIn('"turn/start"', payload)
            self.assertIsNone(runtime.recover_codex_partial(
                {"runtime": "codex", "profile": "/tmp/codex", "workspace": directory,
                 "thread_id": runner.thread_id, "native_session_id": runner.thread_id},
                prompt_hash=hashlib.sha256(prompt.encode()).hexdigest(),
                client_user_message_id="wrong-client-id", expected_thread_id=runner.thread_id))

    def test_codex_partial_recovery_ambiguity_stays_unknown(self):
        prompt = "same prompt twice"
        with tempfile.TemporaryDirectory() as directory:
            runner = PartialCodexReadFixture(directory, prompt, ambiguous=True)
            runtime = NativeRuntime({
                "id": "codex-configured", "provider": "codex", "executable": "/bin/codex",
                "profile": "/tmp/codex", "model": "example-codex-model-a", "effort": "medium",
                "enabled": True, "daemon_socket": "/tmp/codex.sock",
            }, runner=runner)
            self.assertIsNone(runtime.recover_codex_partial(
                {"runtime": "codex", "profile": "/tmp/codex", "workspace": directory,
                 "thread_id": runner.thread_id, "native_session_id": runner.thread_id},
                prompt_hash=hashlib.sha256(prompt.encode()).hexdigest(),
                expected_thread_id=runner.thread_id))
            self.assertEqual(len(runner.calls), 1)

    def test_codex_journal_persists_nonsecret_recovery_pins_before_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            (state / "native-commands").mkdir(parents=True)
            runtime = NativeRuntime({
                "id": "codex-configured", "provider": "codex", "executable": "/bin/codex",
                "profile": "/tmp/codex", "model": "example-codex-model-a", "effort": "medium",
                "state_dir": str(state), "version": "0.155.0", "executable_sha256": "a" * 64,
            }, runner=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "", ""))
            runtime._journal(DispatchPacket("cmd-journal", "attempt", directory, "recover me", True),
                             "turn_request", {"runtime": "codex", "thread_id": "thread"})
            journal = json.loads((state / "native-commands" / "cmd-journal.json").read_text())
            self.assertEqual(journal["prompt_hash"], hashlib.sha256(b"recover me").hexdigest())
            self.assertTrue(journal["read_only"])
            self.assertEqual(journal["client_user_message_id"], "cmd-journal")
            self.assertEqual(journal["route_pins"]["model"], "example-codex-model-a")

    def test_dispatcher_partial_codex_journal_recovery_returns_verified_handle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            journal_dir = root / "native-commands"
            journal_dir.mkdir()
            thread_id = "01a0c788-aebf-7181-abb3-2419de536875"
            partial = {"runtime": "codex", "route_id": "codex-configured", "profile": "/tmp/codex",
                       "workspace": str(root), "thread_id": thread_id, "native_session_id": thread_id,
                       "requested_model": "example-codex-model-a", "read_only": True}
            (journal_dir / "cmd-partial.json").write_text(json.dumps({
                "command_id": "cmd-partial", "attempt_id": "attempt-partial",
                "phase": "resume_identity_unverified", "route_id": "codex-configured",
                "workspace": str(root), "prompt_hash": hashlib.sha256(b"recover").hexdigest(),
                "client_user_message_id": "cmd-partial", "handle": partial,
            }))
            (journal_dir / "cmd-partial.json").chmod(0o600)

            class RecoveryRuntime:
                def __init__(self, route, runner=None):
                    self.route = route

                def recover_codex_partial(self, value, **kwargs):
                    self.seen = (value, kwargs)
                    return {**value, "turn_id": "turn-recovered", "prompt_hash": kwargs["prompt_hash"]}

            dispatcher = Dispatcher.__new__(Dispatcher)
            dispatcher.state_dir = root
            dispatcher.routes = {"codex-configured": {"id": "codex-configured", "provider": "codex",
                                                  "runtime": "codex", "executable": "/bin/codex",
                                                  "profile": "/tmp/codex", "model": "example-codex-model-a",
                                                  "effort": "medium", "trusted": True,
                                                  "autostart_allowed": True, "enabled": True}}
            dispatcher.policy = {}
            dispatcher.updater = None
            dispatcher.runner = lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "", "")
            dispatcher.runtime_factory = RecoveryRuntime
            dispatcher.session_store = type("Sessions", (), {"get": lambda self, _id: {
                "handle": {**partial, "read_only": True, "account_pool_id": "acct-shared",
                            "owner_daemon_id": "daemon-1"}}})()
            dispatcher.command_ledger = type("Ledger", (), {"get": lambda self, _id: {"handle": None}})()
            recovered = dispatcher.recovery_handle({"id": "attempt-partial", "command_id": "cmd-partial",
                                                    "session_ref": "session", "route_id": "codex-configured", "runtime": "codex"})
            self.assertEqual(recovered["turn_id"], "turn-recovered")
            self.assertEqual(recovered["thread_id"], thread_id)
            self.assertTrue(recovered["read_only"])
            self.assertEqual(recovered["account_pool_id"], "acct-shared")

            from native_runtime import NativeSessionStore
            dispatcher.store = Store(root / 'state.sqlite', schema_version=2)
            dispatcher.session_store = NativeSessionStore(dispatcher.store)
            job = dispatcher.store.submit('recovery-job', 'continue', str(root))
            retained = dispatcher.session_store.bind({**partial, 'turn_id': 'old-turn',
                'account_pool_id': 'acct-shared', 'effort': 'medium'})
            with dispatcher.store.connect() as db:
                db.execute('''INSERT INTO attempts
                    (id,job_id,request_key,request_hash,runtime,route_id,owner_token,state,created_at,updated_at,session_ref)
                    VALUES ('previous',?,'previous','hash','codex','codex-configured','owner','awaiting_review',1,1,?)''',
                    (job, retained['id']))
            pending = {'id': 'attempt-partial', 'job_id': job, 'command_id': 'cmd-partial',
                       'session_ref': None, 'route_id': 'codex-configured', 'runtime': 'codex'}
            recovered = dispatcher.recovery_handle(pending)
            self.assertEqual(recovered['account_pool_id'], 'acct-shared')
            self.assertEqual(recovered['turn_id'], 'turn-recovered')
            with patch.object(RecoveryRuntime, 'recover_codex_partial', return_value=None):
                self.assertIsNone(dispatcher.recovery_handle({**pending, 'session_ref': retained['id']}))

    def test_native_resume_requires_same_session_and_new_execution(self):
        previous = {'native_session_id': 'session', 'execution_id': 'turn-one'}
        self.assertTrue(resume_identity_changed('claude', previous, {**previous, 'execution_id': 'turn-two'}))
        self.assertFalse(resume_identity_changed('claude', previous, previous))
        self.assertFalse(resume_identity_changed('claude', previous, {'native_session_id': 'clone', 'execution_id': 'turn-two'}))
        self.assertFalse(resume_identity_changed('codex', {'thread_id': 'one', 'turn_id': 'old'},
                                               {'thread_id': 'two', 'turn_id': 'new'}))

    def test_claude_readonly_keeps_core_mcp_ready_and_tool_discovery_available(self):
        runtime = NativeRuntime({'id': 'claude', 'provider': 'claude', 'executable': '/bin/false',
                                 'profile': '/profile', 'model': 'claude-sonnet-4-6', 'effort': 'medium',
                                 'mcp_server': {'command': '/usr/bin/python3', 'args': ['mcp.py']}})
        packet = DispatchPacket('command', 'attempt', '/workspace', 'read project', True, '/scope/principal')
        command = runtime._generic_cmd('start', packet)
        tools = command[command.index('--tools') + 1].split(',')
        self.assertIn('ToolSearch', tools)
        self.assertTrue({'Bash', 'Edit', 'Write'}.isdisjoint(tools))
        config = json.loads(command[command.index('--mcp-config') + 1])
        self.assertTrue(config['mcpServers']['prism']['alwaysLoad'])
        self.assertEqual(config['mcpServers']['prism']['env']['PRISM_PRINCIPAL_FILE'], '/scope/principal')

    def test_codex_initializes_each_proxy_and_uses_schema_text_input(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = CodexRPCFixture()
            runtime = NativeRuntime({
                "id": "codex-configured", "provider": "codex", "executable": "/bin/codex",
                "profile": "/tmp/codex-profile", "model": "example-codex-model-a", "effort": "medium",
                "enabled": True, "daemon_socket": "/tmp/codex.sock", "owner_daemon_id": None,
            }, runner=runner)
            receipt = runtime.start({"command_id": "cmd", "attempt_id": "attempt", "workspace": directory, "prompt": "read only\nproject context"})
            self.assertEqual(receipt["state"], "running")
            self.assertEqual(receipt["handle"]["thread_id"], runner.thread_id)
            self.assertEqual(receipt["handle"]["turn_id"], runner.turn_id)
            proxy_inputs = [call[1]["input"] for call in runner.calls if " proxy " in f" {call[0][1]} {call[0][2]} "]
            self.assertEqual(len(proxy_inputs), 2)
            for payload in proxy_inputs:
                messages = [json.loads(line) for line in payload.splitlines() if line.strip()]
                self.assertEqual(messages[0]["method"], "initialize")
                self.assertEqual(messages[1], {"jsonrpc": "2.0", "method": "initialized"})
            turn_message = next(json.loads(line) for line in proxy_inputs[1].splitlines() if '"turn/start"' in line)
            self.assertEqual(turn_message["params"]["input"], [{"type": "text", "text": "read only\nproject context"}])
            self.assertEqual(turn_message["params"]["clientUserMessageId"], "cmd")

    def test_codex_cancel_targets_exact_thread_and_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = CodexRPCFixture()
            runner.workspace = directory
            runtime = NativeRuntime({
                "id": "codex-configured", "provider": "codex", "executable": "/bin/codex",
                "profile": "/tmp/codex-profile", "model": "example-codex-model-a", "effort": "medium",
                "enabled": True, "daemon_socket": "/tmp/codex.sock",
            }, runner=runner)
            handle = {"runtime": "codex", "profile": "/tmp/codex-profile", "workspace": directory,
                      "native_session_id": runner.thread_id, "thread_id": runner.thread_id, "turn_id": runner.turn_id}
            receipt = runtime.cancel(handle)
            self.assertEqual(receipt["state"], "cancelled")
            payload = next(call[1]["input"] for call in runner.calls if "turn/interrupt" in call[1].get("input", ""))
            message = next(json.loads(line) for line in payload.splitlines() if '"turn/interrupt"' in line)
            self.assertEqual(message["params"], {"threadId": runner.thread_id, "turnId": runner.turn_id})

    def test_codex_probe_uses_real_account_rpc_and_keeps_credit_state(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = CodexRPCFixture()
            runtime = NativeRuntime({
                "id": "codex-configured", "provider": "codex", "executable": "/bin/codex",
                "profile": "/tmp/codex-profile", "model": "example-codex-model-a", "effort": "medium", "enabled": True,
            }, runner=runner)
            probe = runtime.probe()
            self.assertTrue(probe["identity_verified"])
            self.assertEqual(probe["identity"]["account_id"], "acct-fixture")
            self.assertTrue(probe["raw_usage"]["ordinaryUsageAllowed"])
            self.assertTrue(any('"account/read"' in call[1].get("input", "") for call in runner.calls))
            self.assertTrue(any('"account/rateLimits/read"' in call[1].get("input", "") for call in runner.calls))

    def test_codex_v2_rate_limits_reach_preflight_and_weekly_health(self):
        from provider_health import collect
        runner = CodexRPCFixture(v2_limits=True)
        runtime = NativeRuntime({
            "id": "codex-configured", "provider": "codex", "executable": "/bin/codex",
            "profile": "/tmp/codex-profile", "model": "example-codex-model-a", "effort": "medium", "enabled": True,
        }, runner=runner)
        probe = runtime.probe()
        self.assertEqual(len(probe["raw_usage"]["windows"]), 2)
        self.assertIn(60, {window["usedPercent"] for window in probe["raw_usage"]["windows"]})
        health = collect("codex", native_probe=lambda _: probe)
        self.assertEqual(health["state"], "ready")
        self.assertEqual(health["quota"]["remaining_percent"], 40.0)
        self.assertEqual(health["source"], "Codex account/rateLimits/read")

    def test_codex_account_catalog_blocks_unlisted_exact_model_before_start(self):
        from provider_health import collect
        runner = CodexRPCFixture(v2_limits=True, models=('example-codex-model-b', 'example-codex-model-a'))
        runtime = NativeRuntime({
            'id': 'codex-six-primary', 'provider': 'codex', 'executable': '/bin/codex',
            'profile': '/tmp/codex-profile', 'model': 'example-codex-model-not-listed', 'effort': 'medium',
            'enabled': True,
        }, runner=runner)
        probe = runtime.probe()
        self.assertEqual(probe['availability'], 'unavailable')
        self.assertEqual(probe['model_access'], 'not_listed')
        self.assertEqual(probe['model_access_reason'], 'model_not_in_account_catalog')
        self.assertEqual(collect('codex', native_probe=lambda _: probe)['state'], 'unavailable')
        native_calls = '\n'.join(str(call[1].get('input', '')) for call in runner.calls)
        self.assertIn('"model/list"', native_calls)
        self.assertNotIn('"thread/start"', native_calls)
        self.assertNotIn('"turn/start"', native_calls)

    def test_codex_missing_account_catalog_cannot_prove_model_access(self):
        from provider_health import collect
        runner = CodexRPCFixture(v2_limits=True, models=None)
        runtime = NativeRuntime({
            'id': 'codex-six-primary', 'provider': 'codex', 'executable': '/bin/codex',
            'profile': '/tmp/codex-profile', 'model': 'example-codex-model-not-listed', 'effort': 'medium',
            'enabled': True,
        }, runner=runner)
        probe = runtime.probe()
        self.assertEqual(probe['availability'], 'unknown')
        self.assertEqual(probe['model_access'], 'unknown')
        self.assertEqual(collect('codex', native_probe=lambda _: probe)['state'], 'unknown')

    def test_claude_uses_subprocess_cwd_and_plain_background_session_id(self):
        session_id = str(uuid.uuid4())
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            output = (json.dumps([{'id': session_id[:8], 'sessionId': session_id, 'cwd': kwargs['cwd'],
                                  'pid': 42, 'startedAt': 1, 'state': 'running'}]) if argv[1] == 'agents'
                      else 'backgrounded · ' + session_id[:8] + '\n')
            return subprocess.CompletedProcess(argv, 0, output, "")

        with tempfile.TemporaryDirectory() as directory:
            runtime = NativeRuntime({
                "id": "claude-subscription", "provider": "claude", "executable": "/bin/claude",
                "profile": "/tmp/claude-profile", "secure_profile": "/tmp/claude-secure",
                "model": "claude-sonnet", "effort": "high", "enabled": True,
            }, runner=runner)
            receipt = runtime.start({"command_id": "cmd", "attempt_id": "attempt", "workspace": directory, "prompt": "inspect"})
            self.assertEqual(receipt["state"], "running")
            self.assertEqual(receipt["handle"]["native_session_id"], session_id)
            argv, kwargs = calls[0]
            self.assertIn("--background", argv)
            self.assertNotIn("--cwd", argv)
            self.assertNotIn('--print', argv)
            self.assertEqual(argv[-2:], ['--', 'inspect'])
            self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
            self.assertEqual(kwargs["cwd"], directory)
            self.assertEqual(kwargs["env"]["CLAUDE_CONFIG_DIR"], "/tmp/claude-profile")
            self.assertEqual(kwargs["env"]["CLAUDE_SECURESTORAGE_CONFIG_DIR"], "/tmp/claude-secure")

    def test_claude_active_resume_clone_is_reconciliation(self):
        old_id = str(uuid.uuid4())
        new_id = str(uuid.uuid4())
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv[1:4] == ["agents", "--json", "--all"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{'id': old_id[:8], 'sessionId': old_id,
                    'cwd': kwargs['cwd'], 'pid': 42, 'startedAt': 1, 'state': 'working', 'status': 'idle'}]), "")
            return subprocess.CompletedProcess(argv, 0, new_id + "\n", "")

        with tempfile.TemporaryDirectory() as directory:
            runtime = NativeRuntime({
                "id": "claude-subscription", "provider": "claude", "executable": "/bin/claude",
                "profile": "/tmp/claude-profile", "model": "claude-sonnet", "effort": "high", "enabled": True,
            }, runner=runner)
            handle = {"runtime": "claude", "profile": "/tmp/claude-profile", "workspace": directory,
                      "native_session_id": old_id, "process_start_identity": {'pid': 42, 'started_at': 1},
                      'requested_model': 'claude-sonnet', 'effort': 'high', 'read_only': False}
            receipt = runtime.resume(handle, {"command_id": "cmd", "attempt_id": "attempt", "workspace": directory, "prompt": "continue"})
            self.assertEqual(receipt["state"], "failed")
            self.assertIsNone(receipt["handle"])
            self.assertFalse(receipt["external_effect"])
            self.assertFalse(any('--background' in command for command in calls))

    def test_codex_missing_socket_fails_closed_without_guessing_path(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "daemon started\n", "")

        with tempfile.TemporaryDirectory() as directory:
            runtime = NativeRuntime({
                "id": "codex-configured", "provider": "codex", "executable": "/bin/codex",
                "profile": "/tmp/codex-profile", "model": "example-codex-model-a", "effort": "medium", "enabled": True,
            }, runner=runner)
            receipt = runtime.start({"command_id": "cmd", "attempt_id": "attempt", "workspace": directory, "prompt": "x"})
            self.assertEqual(receipt["state"], "needs_reconcile")
            self.assertEqual(len(calls), 1)

    def test_scoped_principal_requires_and_enters_per_thread_mcp_config(self):
        session_id = str(uuid.uuid4())
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            output = (json.dumps([{'id': session_id[:8], 'sessionId': session_id, 'cwd': kwargs['cwd'],
                                  'pid': 42, 'startedAt': 1, 'state': 'running'}]) if argv[1] == 'agents'
                      else 'backgrounded · ' + session_id[:8] + '\n')
            return subprocess.CompletedProcess(argv, 0, output, "")

        with tempfile.TemporaryDirectory() as directory:
            route = {
                "id": "claude-subscription", "provider": "claude", "executable": "/bin/claude",
                "profile": "/tmp/claude-profile", "model": "claude-sonnet", "effort": "high", "enabled": True,
                "mcp_config": {"mcpServers": {"prism": {"command": "/bin/prism"}}},
            }
            runtime = NativeRuntime(route, runner=runner)
            receipt = runtime.start({"command_id": "cmd", "attempt_id": "attempt", "workspace": directory,
                                     "prompt": "inspect", "principal_file": "/tmp/principal"})
            self.assertEqual(receipt["state"], "running")
            argv, _ = calls[0]
            config = json.loads(argv[argv.index("--mcp-config") + 1])
            self.assertEqual(config["mcpServers"]["prism"]["env"]["PRISM_PRINCIPAL_FILE"], "/tmp/principal")

            missing_calls = []
            missing = NativeRuntime({k: v for k, v in route.items() if k != "mcp_config"}, runner=lambda *args, **kwargs: missing_calls.append(args) or subprocess.CompletedProcess(args[0], 0, session_id, ""))
            blocked = missing.start({"command_id": "cmd", "attempt_id": "attempt", "workspace": directory,
                                    "prompt": "inspect", "principal_file": "/tmp/principal"})
            self.assertEqual(blocked["state"], "needs_reconcile")
            self.assertEqual(missing_calls, [])

    def test_claude_read_only_does_not_enter_native_plan_mode_and_keeps_mcp_scope(self):
        session_id = str(uuid.uuid4())
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            output = (json.dumps([{'id': session_id[:8], 'sessionId': session_id, 'cwd': kwargs['cwd'],
                                  'pid': 42, 'startedAt': 1, 'state': 'running'}]) if argv[1] == 'agents'
                      else 'backgrounded · ' + session_id[:8] + '\n')
            return subprocess.CompletedProcess(argv, 0, output, "")

        with tempfile.TemporaryDirectory() as directory:
            route = {"id": "claude", "provider": "claude", "runtime": "claude", "executable": "/usr/bin/python3",
                     "profile": "/tmp/claude-profile", "model": "claude-sonnet-5", "effort": "high", "enabled": True,
                     "mcp_config": {"mcpServers": {"prism": {"command": "/bin/prism"}}}}
            runtime = NativeRuntime(route, runner=runner)
            receipt = runtime.start({"command_id": "cmd", "attempt_id": "attempt", "workspace": directory,
                                     "prompt": "read", "read_only": True, "principal_file": "/tmp/principal"})
            self.assertEqual(receipt["state"], "running")
            argv, _ = calls[0]
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")
            self.assertEqual(argv.count("--permission-mode"), 1)
            self.assertEqual(argv.count("--allowedTools"), 1)
            self.assertIn("mcp__prism__prism_project", argv)

    def test_dispatch_replay_and_uncertain_receipt_do_not_start_again(self):
        class FixtureRuntime:
            starts = 0
            fail = False

            def __init__(self, route, runner=None):
                self.route = route

            def start(self, packet):
                type(self).starts += 1
                if type(self).fail:
                    raise RuntimeError("fixture lost before receipt")
                return {"state": "running", "handle": {
                    "runtime": "claude", "profile": "p", "workspace": packet.workspace,
                    "native_session_id": "session", "process_start_identity": "proc",
                    "requested_model": "m", 'route_id': self.route['id'], 'effort': self.route['effort'],
                }}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = Store(root / "state.sqlite", schema_version=2)
            job = store.submit("replay", "fixture", directory)
            route = {"id": "claude", "provider": "claude", "runtime": "claude", "executable": "/usr/bin/python3",
                     "profile": "p", "model": "m", "effort": "high", "enabled": True,
                     "probe_native": lambda: {"provider": "claude", "identity_verified": True, "availability": "available",
                                               "identity": {"source": "profile"}, "raw_usage": {"windows": [{"usedPercent": 1}]},
                                               "observed": {"executable": "/usr/bin/python3", "profile": "p"}}}
            dispatcher = Dispatcher(store, root, {"enabled": True, "routes": [route]}, runtime_factory=FixtureRuntime)
            first = dispatcher.start(job)
            self.assertEqual(first['state'], 'running')
            second = dispatcher.start(job)
            self.assertEqual(first["id"], second["id"])
            self.assertEqual(FixtureRuntime.starts, 1)

            job2 = store.submit("uncertain", "fixture", directory)
            FixtureRuntime.fail = True
            uncertain = dispatcher.start(job2)
            replay = dispatcher.start(job2)
            self.assertEqual(uncertain["state"], "needs_reconcile")
            self.assertEqual(replay["state"], "needs_reconcile")
            self.assertEqual(FixtureRuntime.starts, 2)

    def test_preflight_rejects_before_claim_on_unverified_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = Store(root / "state.sqlite", schema_version=2)
            job = store.submit("preflight", "fixture", directory)
            calls = []
            route = {"id": "codex", "provider": "codex", "runtime": "codex", "executable": "/bin/codex",
                     "profile": "p", "model": "example-codex-model-a", "effort": "medium", "enabled": True,
                     "probe_native": lambda: {"provider": "codex", "identity_verified": False, "availability": "available"}}
            dispatcher = Dispatcher(store, root, {"enabled": True, "routes": [route]},
                                    runtime_factory=lambda *_args, **_kwargs: calls.append(True))
            with self.assertRaises(DispatchRejected) as error:
                dispatcher.start(job)
            self.assertFalse(error.exception.external_effect)
            self.assertEqual(calls, [])
            self.assertEqual(store.list()[0]["state"], "queued")

    def test_native_command_journal_recovery_and_bounded_runtime_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            journal = state / "native-commands"
            journal.mkdir(parents=True, mode=0o700)
            handle = {"runtime": "codex", "route_id": "codex", "profile": "/tmp/profile",
                      "executable": "/usr/bin/python3", "requested_model": "example-codex-model-a",
                      "native_session_id": "thread", "thread_id": "thread", "turn_id": "turn"}
            journal_file = journal / "command.json"
            journal_file.write_text(json.dumps({"command_id": "command", "phase": "turn_observed", "handle": handle}), encoding="utf-8")
            journal_file.chmod(0o600)
            dispatcher = Dispatcher.__new__(Dispatcher)
            dispatcher.state_dir = state
            dispatcher.command_ledger = type("Ledger", (), {"get": lambda self, _id: {"handle": None}})()
            dispatcher.session_store = None
            self.assertEqual(dispatcher.recovery_handle({"command_id": "command"}), handle)

            dispatcher.runner = subprocess.run
            route = {"provider": "codex", "executable": "/usr/bin/python3", "profile": "/tmp/profile"}
            dispatcher._pin_runtime_source(route)
            self.assertRegex(route["version"], r"^\d+\.\d+")
            self.assertEqual(len(route["executable_sha256"]), 64)

    def test_agy_help_provenance_keeps_version_unknown_and_uses_stat_cache(self):
        dispatcher = Dispatcher.__new__(Dispatcher)
        probe_calls = []

        def fake_probe(argv, **kwargs):
            probe_calls.append((list(argv), dict(kwargs)))
            return subprocess.CompletedProcess(argv, 0, "usage: provider-runtime [options]\n", "")

        with tempfile.TemporaryDirectory() as directory:
            link = Path(directory) / "provider-runtime"
            link.symlink_to("/usr/bin/python3")
            route = {"provider": "antigravity", "executable": str(link)}
            with patch.object(dispatcher_module.subprocess, "run", side_effect=fake_probe):
                dispatcher.runner = dispatcher_module.subprocess.run
                dispatcher._pin_runtime_source(route)
                dispatcher._pin_runtime_source(route)
                route["version"] = "1.0.0"
                with self.assertRaises(DispatchRejected) as error:
                    dispatcher._pin_runtime_source(route)
                self.assertEqual(error.exception.code, "version_unverified")
                route["version"] = None
            self.assertEqual(route["executable"], str(link.resolve()))
            self.assertIsNone(route["version"])
            self.assertEqual(len(route["executable_sha256"]), 64)
            self.assertEqual(len(probe_calls), 1)
            self.assertEqual(probe_calls[0][0][1:], ["--help"])

    def test_active_native_handle_freezes_executable_profile_model_and_version(self):
        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.routes = {"route": {
            "id": "route", "provider": "claude", "runtime": "claude",
            "executable": "/new/claude", "profile": "/new/profile",
            "model": "new-model", "effort": "low", "version": "new-version",
        }}
        dispatcher.runner = lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "", "")
        dispatcher.state_dir = Path("/tmp/prism-state")
        dispatcher.runtime_factory = lambda route, runner=None: route
        handle = {
            "runtime": "claude", "route_id": "route", "workspace": "/workspace",
            "executable": "/old/claude", "profile": "/old/profile",
            "requested_model": "old-model", "effort": "high",
            "adapter_version": "old-version", "executable_sha256": "a" * 64,
            "native_session_id": "session", "process_start_identity": {"pid": 1, "started_at": 2},
        }
        route, _ = dispatcher._native_attempt_runtime({
            "route_id": "route", "runtime": "claude", "native_handle": handle,
        })
        self.assertEqual(route["executable"], "/old/claude")
        self.assertEqual(route["profile"], "/old/profile")
        self.assertEqual(route["model"], "old-model")
        self.assertEqual(route["version"], "old-version")
        self.assertEqual(route["executable_sha256"], "a" * 64)

    def test_agy_status_uses_provider_state_and_binds_observed_conversation(self):
        calls = []
        run_id = "run-2026-09-22T035818.021202Z-43fb62ae"
        conversation_id = "36c8e54e-77da-4112-b391-3c0bd1f9b14b"

        def runner(argv, **kwargs):
            calls.append(list(argv))
            if len(calls) == 1:
                payload = [{"run_id": run_id, "status": "running"}]
            elif len(calls) == 2:
                payload = [{"run_id": run_id, "status": "running", "attention_required": True}]
            else:
                payload = [{"run_id": run_id, "conversation_id": conversation_id,
                            "status": "completed", "result": {"preview": "authentication required"}}]
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        with tempfile.TemporaryDirectory() as directory:
            runtime = NativeRuntime({
                "id": "agy", "provider": "antigravity", "executable": "/usr/bin/python3",
                "profile": "/tmp/agy-profile", "model": "example-antigravity-model",
                "effort": "high", "enabled": True,
            }, runner=runner)
            receipt = runtime.start({"command_id": "cmd", "attempt_id": "attempt", "workspace": directory,
                                     "prompt": "inspect"})
            self.assertEqual(receipt["state"], "running")
            handle = receipt["handle"]
            self.assertEqual(handle["run_id"], run_id)
            self.assertNotIn("native_session_id", handle)
            self.assertTrue(handle["conversation_pending"])

            self.assertEqual(runtime.observe(handle)['state'], 'waiting_on_approval')
            observed = runtime.observe(handle)
            self.assertEqual(observed["state"], "awaiting_review")
            self.assertEqual(observed["handle"]["native_session_id"], conversation_id)
            self.assertEqual(observed["handle"]["source_uri"], f"antigravity://conversations/{conversation_id}")
            self.assertEqual(observed["output"], "authentication required")

    def test_dispatcher_durably_enriches_same_agy_run_conversation_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = Store(root / "state.sqlite", schema_version=2)
            attempts = Attempts(store)
            job = store.submit("agy-enrich", "fixture", directory)
            token = store.claim(job, "prism-dispatcher")
            prepared = attempts.prepare(job, token, "agy-enrich-attempt", "hash", "antigravity", "agy")
            handle = {"runtime": "antigravity", "route_id": "agy", "profile": "/tmp/agy-profile",
                      "workspace": str(Path(directory).resolve()), "run_id": "run-1", "conversation_pending": True,
                      "requested_model": "example-antigravity-model", "effort": "high"}
            attempts.acknowledge(prepared["id"], token, native_handle=handle)
            dispatcher = Dispatcher(store, root, {"enabled": True, "routes": [{
                "id": "agy", "provider": "antigravity", "runtime": "antigravity",
                "executable": "/usr/bin/python3", "profile": "/tmp/agy-profile",
                "model": "example-antigravity-model", "effort": "high", "enabled": True,
            }]}, runner=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "", ""))
            observed = {**handle, "native_session_id": "conv-1", "conversation_id": "conv-1",
                        "source_uri": "antigravity://conversations/conv-1"}
            enriched = dispatcher._enrich_antigravity_observation(attempts.get(prepared["id"]), observed)
            self.assertEqual(enriched["native_handle"]["native_session_id"], "conv-1")
            with store.connect() as db:
                session = db.execute("SELECT * FROM native_sessions").fetchone()
                persisted = json.loads(session["handle_json"])
                self.assertEqual(session["native_session_id"], "conv-1")
                self.assertEqual(persisted["source_uri"], "antigravity://conversations/conv-1")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM native_sessions").fetchone()[0], 1)

    def test_pre_effect_resume_rejection_fails_attempt_and_rejects_command_without_old_handle(self):
        class Ledger:
            def __init__(self):
                self.command = {"id": "cmd", "action": "task.resume", "state": "admitted", "generation": 1}
                self.rejected = None

            def get(self, command_id):
                return dict(self.command)

            def reject(self, command_id, reason):
                self.rejected = (command_id, reason)
                self.command["state"] = "rejected"

        class Runtime:
            def __init__(self, route, runner=None):
                pass

            def resume(self, handle, packet):
                return {"state": "failed", "handle": None, "external_effect": False,
                        "pre_effect_rejection": True, "reason": "latest native user turn is not terminal"}

        class AttemptBook:
            def prepare(self, *args, **kwargs):
                return {"id": "attempt-new", "dispatch_allowed": True}

            def observe(self, attempt_id, token, state):
                return {"id": attempt_id, "state": state}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = Store(root / "state.sqlite", schema_version=2)
            job = store.submit("resume-rejected", "fixture", str(root))
            ledger = Ledger()
            route = {"id": "claude", "provider": "claude", "runtime": "claude", "executable": "/usr/bin/python3",
                     "profile": "profile", "model": "claude-sonnet-4-6", "effort": "high", "enabled": True}
            dispatcher = Dispatcher(store, root, {"enabled": True, "routes": [route]},
                                    runtime_factory=Runtime,
                                    runner=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "", ""),
                                    command_ledger=ledger)
            dispatcher._fresh_route_evidence = lambda _route: {}
            dispatcher._command_for = lambda command_id, **kwargs: ledger.get(command_id)
            dispatcher.attempts = AttemptBook()
            old_handle = {"runtime": "claude", "route_id": "claude", "profile": "profile",
                          "workspace": str(root), "native_session_id": "old-session",
                          "requested_model": "claude-sonnet-4-6", "effort": "high"}
            result = dispatcher._start_native(job, "claude", "cmd", resume_handle=old_handle)
            self.assertEqual(result["state"], "failed")
            self.assertIsNone(result.get("native_handle"))
            self.assertEqual(ledger.command["state"], "rejected")
            self.assertEqual(ledger.rejected[0], "cmd")

    def test_verified_observation_reconciles_an_unknown_command(self):
        class Ledger:
            def __init__(self):
                self.reconciled = None

            def get(self, command_id):
                return {"id": command_id, "state": "unknown"}

            def reconcile(self, command_id, result):
                self.reconciled = (command_id, result)

        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.command_ledger = Ledger()
        dispatcher._command_observed({"command_id": "cmd"}, "awaiting_review", {"verified": True})
        self.assertEqual(dispatcher.command_ledger.reconciled[0], "cmd")
        self.assertEqual(dispatcher.command_ledger.reconciled[1]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
