"""Root-owned acceptance cases; import adapters from the selected checkout."""
import json
import unittest

from adapters import codex, claude, antigravity


class AdapterAcceptance(unittest.TestCase):
    def test_real_codex_events(self):
        data = '\n'.join(json.dumps(x) for x in (
            {"type": "thread.started", "thread_id": "thread-proof"},
            {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
        ))
        result = codex.classify_result(0, data, '')
        self.assertEqual(result['state'], 'awaiting_review')
        self.assertEqual(result['session_id'], 'thread-proof')

    def test_codex_max_and_resume(self):
        for sid in (None, 'thread-proof'):
            argv = codex.build_command('codex', 'example-codex-model-b', 'max', '/tmp/work', '/tmp/prompt', sid)
            self.assertIn('model_reasoning_effort="max"', argv)
            self.assertNotIn('--last', argv)
            if sid:
                self.assertIn(sid, argv)

    def test_report_prose_is_not_error(self):
        report = 'Fixed unauthorized requests, authentication failed messages and quota exceeded tests.'
        for adapter, payload in (
            (antigravity, {'status': 'completed', 'result': report}),
            (claude, {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': report}),
        ):
            self.assertEqual(adapter.classify_result(0, json.dumps(payload), '')['state'], 'awaiting_review')

    def test_request_model_is_not_runtime_identity(self):
        payload = {'status': 'running', 'model': 'example-antigravity-model', 'run_id': 'run-proof'}
        result = antigravity.classify_result(0, json.dumps(payload), '')
        self.assertEqual(result['state'], 'needs_reconcile')
        self.assertIsNone(result['model_observed'])

    def test_completed_bridge_metadata_still_is_requested_model(self):
        result = antigravity.classify_result(0, json.dumps({
            'status': 'completed', 'model': 'example-antigravity-model', 'result': 'report'}), '')
        self.assertIsNone(result['model_observed'])

    def test_claude_incomplete_or_contradictory_result_is_not_success(self):
        for payload in ({'type': 'result'}, {'type': 'result', 'subtype': 'success', 'is_error': True},
                        {'type': 'result', 'subtype': 'error_during_execution', 'is_error': False}):
            with self.subTest(payload=payload):
                self.assertNotEqual(claude.classify_result(0, json.dumps(payload), '')['state'], 'awaiting_review')

    def test_no_shell_option_injection(self):
        for adapter, model, effort in ((codex, 'example-codex-model-a', 'low'),
                                      (claude, 'claude-fable-5-1', 'max'),
                                      (antigravity, 'example-antigravity-model', 'high')):
            with self.assertRaises(ValueError):
                adapter.build_command('provider', model, effort, '/tmp', '/tmp/prompt', '--last')

    def test_malformed_envelope_cannot_contain_success(self):
        for adapter, payload in ((codex, {'type': 'turn.completed'}),
                                 (claude, {'type': 'result', 'subtype': 'success', 'is_error': False}),
                                 (antigravity, {'status': 'completed'})):
            result = adapter.classify_result(0, 'broken {' + json.dumps(payload), '')
            self.assertNotEqual(result['state'], 'awaiting_review')


if __name__ == '__main__':
    unittest.main()
