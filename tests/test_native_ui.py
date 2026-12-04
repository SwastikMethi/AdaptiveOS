from http.client import HTTPConnection
import json
import threading
import unittest
from unittest.mock import patch

from adaptive_os import native_ui
from tests.test_native_linux import NativeCase


class NativeUITest(NativeCase):
    def setUp(self):
        super().setUp()
        self.server = native_ui.make_server(0, self.host)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body=None, headers=None):
        request = HTTPConnection('127.0.0.1', self.port, timeout=3)
        values = {'X-AdaptiveOS-Token': self.server.state.token,
                  'Origin': f'http://127.0.0.1:{self.port}', 'Content-Type': 'application/json'}
        values.update(headers or {})
        try:
            request.request('GET' if body is None else 'POST', path,
                            None if body is None else json.dumps(body), values)
            response = request.getresponse()
            return response.status, response.read().decode()
        finally:
            request.close()

    def test_site_is_loopback_only_and_rejects_foreign_host_origin_and_token(self):
        self.assertEqual(self.server.server_address[0], '127.0.0.1')
        self.assertEqual(self.request('/')[0], 200)
        self.assertEqual(self.request('/api/status', headers={'X-AdaptiveOS-Token': 'wrong'})[0], 403)
        self.assertEqual(self.request('/api/stop', {}, {'Origin': 'https://example.com'})[0], 403)
        self.assertEqual(self.request('/api/status', headers={'Host': 'example.com'})[0], 403)

    def test_connection_response_and_status_never_include_the_key(self):
        key = 'a-private-example'
        with patch('adaptive_os.native_jev.connection_check',
                   return_value={'model': 'jev-test', 'action': 'hold', 'latency_ms': 100}) as check:
            code, response = self.request('/api/jev', {'key': key})
        self.assertEqual(code, 200)
        self.assertEqual(check.call_args.args, (key,))
        self.assertNotIn(key, response + self.request('/api/status')[1])
        self.assertTrue(json.loads(self.request('/api/status')[1])['key_set'])

    def test_stale_selection_cannot_start_the_worker(self):
        result = self.request('/api/start', {'provider': 'rule', 'shadow': True, 'qualify': False,
            'foreground': {'unit': 'front.scope', 'identity': 'old'},
            'backgrounds': [{'unit': 'low.scope', 'identity': 'low.scope-1', 'importance': 'Low'}]})
        self.assertEqual(result[0], 409)
        self.assertFalse(json.loads(self.request('/api/status')[1])['running'])

    def test_memory_inventory_and_live_gate_are_separate_from_cpu(self):
        with patch('adaptive_os.native_memory.MemoryHost.discover', return_value=([{'name': 'work.slice'}], [])):
            self.assertEqual(json.loads(self.request('/api/memory-slices')[1])['slices'], [{'name': 'work.slice'}])
        state = self.server.state
        state.key = 'example'
        data = {'provider': 'jev', 'shadow': False, 'qualify': False, 'resource': 'memory', 'memory_slice': 'work.slice',
                'foreground': {'unit': 'front.scope', 'identity': 'front.scope-1'},
                'backgrounds': [{'unit': 'low.scope', 'identity': 'low.scope-1', 'importance': 'Low'}]}
        with patch('adaptive_os.native_ui.native_memory.MemoryHost') as memory, \
                patch('adaptive_os.native_jev.qualified', side_effect=lambda *args: len(args) == 1) as gate:
            memory.return_value.fingerprint.return_value = 'memory-profile'
            self.assertEqual(self.request('/api/start', data)[0], 409)
            gate.assert_called_with('memory-profile', 'memory')

    def test_stop_waits_for_session_restoration_before_reporting_idle(self):
        restored = threading.Event()

        def run(options, stop, host, *, emit, key):
            stop.wait(2)
            host.restore()
            emit('{"restoration":"confirmed"}')
            restored.set()
            return 0

        with patch('adaptive_os.native_linux.run', side_effect=run):
            data = {'provider': 'rule', 'shadow': False, 'qualify': False,
                    'foreground': {'unit': 'front.scope', 'identity': 'front.scope-1'},
                    'backgrounds': [{'unit': 'low.scope', 'identity': 'low.scope-1', 'importance': 'Low'}]}
            self.assertEqual(self.request('/api/start', data)[0], 202)
            self.assertEqual(self.request('/api/start', data)[0], 409)
            self.assertEqual(self.request('/api/stop', {})[0], 202)
            self.assertTrue(restored.wait(2))
            self.server.state.wait()
        response = json.loads(self.request('/api/status')[1])
        self.assertFalse(response['running'])
        self.assertIn({'restoration': 'confirmed'}, response['events'])
