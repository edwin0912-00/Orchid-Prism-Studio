"""Focused Prism timeline tool and compact-card contract checks without MCP SDK."""

import sys
import unittest
import uuid
from unittest.mock import patch


class PrismMCPConversationTests(unittest.TestCase):
    def test_timeline_tool_and_panel_expose_reply_text_without_message_ids(self):
        tools, annotations, resources = {}, {}, {}

        class ToolAnnotations:
            def __init__(self, readOnlyHint=False, destructiveHint=False):
                self.readOnlyHint = readOnlyHint
                self.destructiveHint = destructiveHint

        class FastMCP:
            def __init__(self, **_kwargs):
                pass

            def tool(self, name=None, annotations=None, **_kwargs):
                def register(function):
                    tools[name or function.__name__] = function
                    annotations_dict[name or function.__name__] = annotations
                    return function
                return register

            def resource(self, uri, **_kwargs):
                def register(function):
                    resources[uri] = function
                    return function
                return register

        annotations_dict = annotations
        modules = {
            'mcp': type(sys)('mcp'),
            'mcp.server': type(sys)('mcp.server'),
            'mcp.server.fastmcp': type(sys)('mcp.server.fastmcp'),
            'mcp.types': type(sys)('mcp.types'),
        }
        modules['mcp.server.fastmcp'].FastMCP = FastMCP
        modules['mcp.types'].ToolAnnotations = ToolAnnotations
        project_id = str(uuid.uuid4())
        other_id = str(uuid.uuid4())
        latest = {'id': str(uuid.uuid4()), 'author_display': 'Project owner',
                  'text': 'Actual latest reply', 'observed_state': 'completed', 'created_at': 1.0}
        calls = []

        class Client:
            def request(self, method, path, data=None):
                calls.append((method, path, data))
                if path == '/prism/snapshot':
                    return {'data': {'project': None, 'projects': [
                        {'id': project_id, 'name': 'Project'}, {'id': other_id, 'name': 'Other'}],
                        'tasks': [], 'attempts': [], 'routes': [], 'providers': []},
                        'observed_at': 1.0, 'connection_state': 'current'}
                if path.startswith('/prism/snapshot'):
                    return {'data': {'project': {'id': project_id, 'name': 'Project', 'uri': 'prism://project/' + project_id},
                                     'projects': [{'id': project_id, 'name': 'Project'}],
                                     'tasks': [], 'attempts': [], 'routes': [], 'providers': []},
                            'observed_at': 1.0, 'connection_state': 'current'}
                if path.startswith('/prism/timeline'):
                    return {'messages': [], 'latest_message': latest}
                if path.startswith('/prism/runtime'):
                    return {'project_id': project_id, 'sessions': [], 'observations': [{'text':'private payload'}],
                            'next_cursor': {'message': 0, 'event': 0}}
                raise AssertionError(f'unexpected request: {method} {path}')

        with patch.dict(sys.modules, modules):
            from orchid_mcp import PRISM_PANEL_RESOURCE_URI, create_server
            server = create_server(Client(), product='prism')
            result = tools['prism_timeline'](project_id, after=7, limit=3)
            panel = tools['prism_panel'](project_id)
            html = resources[PRISM_PANEL_RESOURCE_URI]()

        self.assertTrue(annotations['prism_timeline'].readOnlyHint)
        self.assertEqual(calls[0][1], f'/prism/timeline?project_id={project_id}&after=7&limit=3')
        self.assertEqual(result['latest_message']['text'], 'Actual latest reply')
        self.assertEqual(panel['latest_message']['text'], 'Actual latest reply')
        self.assertEqual(panel['latest_message']['status'], 'completed')
        self.assertEqual(len(panel['projects']), 2)
        self.assertEqual(panel['runtime']['observations'], [])
        self.assertNotIn('id', panel['latest_message'])
        self.assertIn('Prism · монітор проєкту', html)
        self.assertEqual(panel['runtime']['project_id'], project_id)
        with self.assertRaises(ValueError):
            tools['prism_timeline'](project_id, after=True)
        with self.assertRaises(ValueError):
            tools['prism_timeline'](project_id, limit=101)


if __name__ == '__main__':
    unittest.main()
