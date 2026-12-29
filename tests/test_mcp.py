"""Read-only MCP adapter tests use the same synthetic history as the CLI."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls.commands import execute_command
from codex_session_controls.mcp import handle_request, serve
from codex_session_controls.memory import journal
from codex_session_controls.transcript import sync


class MCPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / 'one.jsonl'
        env = patch.dict(os.environ, CODEX_HOME=str(self.root),
                         CODEX_SESSION_CONTROLS_HOME=str(self.root),
                         CODEX_SESSION_CONTROLS_HISTORY='1')
        env.start()
        self.addCleanup(env.stop)
        self.add('session_meta', id='one')
        self.add('task_started', turn_id='t')
        self.add('user_message', message='数据库迁移记录')
        self.add('agent_message', message='复测通过')
        with journal('one', self.root) as memory:
            sync(memory, self.log, 'one')

    def add(self, kind, **payload):
        with self.log.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': kind, 'payload': payload,
                                     'timestamp': '2026-06-01T00:00:00Z'},
                                    ensure_ascii=False) + '\n')

    def call(self, name, arguments=None, request_id=1):
        return handle_request({'jsonrpc': '2.0', 'id': request_id,
                               'method': 'tools/call',
                               'params': {'name': name, 'arguments': arguments or {}}},
                              'one', self.root)

    def payload(self, response):
        self.assertEqual(response['jsonrpc'], '2.0')
        return json.loads(response['result']['content'][0]['text'])

    def test_initialize_and_tools_list(self):
        init = handle_request({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                               'params': {'protocolVersion': '2024-11-05'}},
                              'one', self.root)
        self.assertEqual(init['result']['protocolVersion'], '2024-11-05')
        listed = handle_request({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list',
                                 'params': {}}, 'one', self.root)
        names = {item['name'] for item in listed['result']['tools']}
        self.assertIn('history_search', names)
        self.assertNotIn('history_grant', names)

    def test_mcp_search_and_show_match_cli(self):
        cli_search = json.loads(execute_command('one', 'history search 迁移', self.root))
        mcp_search = self.payload(self.call('history_search', {'query': '迁移'}))
        self.assertEqual(mcp_search, cli_search)
        cli_show = json.loads(execute_command('one', 'history show 1 --limit 3', self.root))
        mcp_show = self.payload(self.call('history_show', {'id': 1, 'limit': 3}))
        self.assertEqual(mcp_show, cli_show)

    def test_mcp_enforces_cross_session_access(self):
        denied = handle_request(
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
             'params': {'name': 'history_show', 'arguments': {'id': 'other#1'}}},
            'one', self.root)
        self.assertTrue(denied['result']['isError'])
        self.assertIn('access denied', denied['result']['content'][0]['text'])

    def test_framed_stdio_round_trip(self):
        request = json.dumps({'jsonrpc': '2.0', 'id': 9, 'method': 'ping'}).encode()
        source = io.BytesIO(f'Content-Length: {len(request)}\r\n\r\n'.encode() + request)
        target = io.BytesIO()
        self.assertEqual(serve('one', self.root, reader=source, writer=target), 0)
        output = target.getvalue().split(b'\r\n\r\n', 1)[1]
        self.assertEqual(json.loads(output)['result'], {})


if __name__ == '__main__':
    unittest.main()
