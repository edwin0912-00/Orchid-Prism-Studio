import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import uuid

from service import make_server


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'requires installed MCP runtime')
class NativeMCPTests(unittest.TestCase):
    def test_initialize_resources_actions_and_project_context(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            state = root / 'state'
            state.mkdir(mode=0o700)
            workspace = root / 'project'
            workspace.mkdir()
            service = make_server(state, prism=True, dispatch_policy={'enabled': False, 'routes': []},
                                  runtime_factory=lambda _route: None)
            thread = threading.Thread(target=service.serve_forever, daemon=True)
            thread.start()

            def value(result):
                self.assertFalse(result.isError)
                if result.structuredContent is not None:
                    return result.structuredContent
                return json.loads(result.content[0].text)

            async def run():
                parameters = StdioServerParameters(command=sys.executable,
                    args=[str(Path(__file__).parent / 'orchid_mcp.py'), '--state-dir', str(state), '--product', 'prism'],
                    env={'PYTHONDONTWRITEBYTECODE': '1'})
                async with stdio_client(parameters) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        initialized = await session.initialize()
                        self.assertEqual(initialized.serverInfo.name, 'prism')
                        tools = await session.list_tools()
                        self.assertTrue({'prism_catalog', 'prism_action', 'prism_context', 'prism_open', 'prism_monitor_open', 'prism_panel', 'prism_timeline'} <=
                                        {tool.name for tool in tools.tools})
                        panel_tool = next(tool for tool in tools.tools if tool.name == 'prism_panel')
                        self.assertEqual(panel_tool.meta['ui']['resourceUri'], 'ui://prism/monitor-v2.html')
                        resources = await session.list_resources()
                        self.assertIn('prism://catalog', {str(item.uri) for item in resources.resources})
                        self.assertIn('ui://prism/monitor-v2.html', {str(item.uri) for item in resources.resources})
                        panel_resource = await session.read_resource('ui://prism/monitor-v2.html')
                        self.assertEqual(panel_resource.contents[0].mimeType, 'text/html;profile=mcp-app')
                        self.assertIn('ui/initialize', panel_resource.contents[0].text)
                        self.assertIn('Prism · монітор проєкту', panel_resource.contents[0].text)
                        catalog = value(await session.call_tool('prism_catalog', {}))
                        panel_catalog = value(await session.call_tool('prism_panel', {}))
                        self.assertIsNone(panel_catalog['project'])
                        self.assertEqual(panel_catalog['task_count'], 0)
                        request = {'request_id': str(uuid.uuid4()), 'ref': catalog['ref'],
                                   'action_id': 'project.create', 'expected_revision': catalog['revision'],
                                   'params': {'name': 'MCP roundtrip', 'goal': 'Preserve actual context', 'workspace': str(workspace)}}
                        action = value(await session.call_tool('prism_action', {'request': request}))
                        result = value(await session.call_tool('prism_result', {'operation_id': action['operation_id']}))
                        project = result['result']['project_id']
                        service.prism_api.controller.conversations.append(project, {
                            'kind': 'assistant', 'author_kind': 'owner', 'author_display': 'Project owner',
                            'text': 'Actual latest reply', 'observed_state': 'completed'})
                        timeline = value(await session.call_tool('prism_timeline', {'project_id': project}))
                        self.assertEqual(timeline['latest_message']['text'], 'Actual latest reply')
                        compact = value(await session.call_tool('prism_project', {'project_id': project}))
                        self.assertEqual(compact['data']['project']['id'], project)
                        self.assertNotIn('worker_evidence', compact['data'])
                        self.assertIn('evidence_counts', compact['data'])
                        value(await session.call_tool('prism_action', {'request': {
                            'request_id': str(uuid.uuid4()), 'ref': compact['ref'], 'action_id': 'task.create',
                            'expected_revision': compact['revision'],
                            'params': {'title': 'Read one task', 'description': 'Full task body is available on demand'}}}))
                        compact = value(await session.call_tool('prism_project', {'project_id': project}))
                        self.assertEqual(compact['data']['tasks'][0]['title'], 'Read one task')
                        self.assertNotIn('description', compact['data']['tasks'][0])
                        panel_project = value(await session.call_tool('prism_panel', {'project_id': project}))
                        self.assertEqual(panel_project['project']['name'], 'MCP roundtrip')
                        self.assertEqual(panel_project['handoffs'], [])
                        self.assertEqual(panel_project['runtime']['project_id'], project)
                        self.assertEqual(panel_project['latest_message']['text'], 'Actual latest reply')
                        self.assertEqual(panel_project['latest_message']['status'], 'completed')
                        self.assertNotIn('id', panel_project['latest_message'])
                        self.assertEqual(panel_project['tasks'][0]['title'], 'Read one task')
                        self.assertNotIn('description', panel_project['tasks'][0])
                        self.assertNotIn('task', panel_project['tasks'][0])
                        handoff_ids = [str(uuid.uuid4()) for _ in range(10)]
                        with service.prism_api.store.connect() as db:
                            for index, handoff_id in enumerate(handoff_ids):
                                db.execute('''INSERT INTO prism_handoffs
                                    (id,project_id,request_id,from_owner,from_generation,target_route_id,
                                     packet_hash,packet_json,state,candidate_session_id,failure_reason,created_at,updated_at)
                                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                                    (handoff_id, project, str(uuid.uuid4()), 'prior-owner', 1,
                                     'codex-fixture', 'hash', '{}', 'prepared', None, None,
                                     float(index + 1), float(index + 1)))
                        bounded_panel = value(await session.call_tool('prism_panel', {'project_id': project}))
                        self.assertEqual([item['id'] for item in bounded_panel['handoffs']], handoff_ids[-8:])
                        context = value(await session.call_tool('prism_context', {'project_id': project}))
                        self.assertEqual(context['project']['goal'], 'Preserve actual context')
                        resource = await session.read_resource('prism://project/' + project)
                        snapshot = json.loads(resource.contents[0].text)
                        self.assertEqual(snapshot['ref']['object_id'], project)
                        self.assertIn('worker_evidence', snapshot['data'])
                        self.assertEqual(snapshot['data']['tasks'][0]['description'], 'Full task body is available on demand')
                        self.assertNotIn((state / 'access-token').read_text(), json.dumps(snapshot))
                        replay = value(await session.call_tool('prism_action', {'request': request}))
                        self.assertEqual(replay['operation_id'], action['operation_id'])
                        self.assertEqual(replay['status'], action['status'])
                        opened = value(await session.call_tool('prism_open', {'project_id': project}))
                        self.assertEqual(opened['surface'], 'local-browser')
                        self.assertTrue(opened['url'].startswith('http://127.0.0.1:'))
            try:
                asyncio.run(run())
            finally:
                service.shutdown()
                service.server_close()
                thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
