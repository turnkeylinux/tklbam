#!/usr/bin/env python3
"""Exercise the installed py3curl-wrapper through a real TLS endpoint."""
import json
import os
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import hub

class Handler(BaseHTTPRequestHandler):
    def handle(self):
        try:
            super().handle()
        except ConnectionResetError:
            pass

    def do_GET(self):
        case = self.path.split('?')[0].strip('/')
        errors = {'missing': (404, 'BackupRecord.NotFound:missing café'),
                  'subscription': (401, 'BackupAccount.NotSubscribed:subscribe'),
                  'limit': (403, 'BackupRecord.PlanLimitExceeded:limit café')}
        if case in errors:
            code, value = errors[case]
            body = value.encode('utf-8')
        else:
            code, body = 200, json.dumps({'scheduled': 'disabled'}).encode()
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

class HubHTTPTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cert = os.path.join(cls.tmp.name, 'cert.pem')
        key = os.path.join(cls.tmp.name, 'key.pem')
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                        '-keyout', key, '-out', cls.cert, '-days', '1', '-subj',
                        '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1'],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.server = HTTPServer(('127.0.0.1', 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.cert, key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = 'https://127.0.0.1:%d/' % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()
        cls.tmp.cleanup()

    def test_named_errors(self):
        api = hub.API(cainfo=self.cert)
        with self.assertRaises(hub.InvalidBackupError) as e:
            api.request('GET', self.url + 'missing')
        self.assertEqual(str(e.exception), 'missing café')
        with self.assertRaises(hub.NotSubscribed):
            api.request('GET', self.url + 'subscription')
        with self.assertRaises(hub.APIError) as e:
            api.request('GET', self.url + 'limit')
        self.assertEqual((e.exception.code, e.exception.name, e.exception.description),
                         (403, 'BackupRecord.PlanLimitExceeded', 'limit café'))

    def test_scheduled_denial(self):
        backups = hub.Backups('fixture')
        backups.api = hub.API(cainfo=self.cert)
        backups.API_URL = self.url
        with self.assertRaises(hub.ScheduleDisabled):
            backups.get_credentials(scheduled=True)

    def test_untrusted_tls_is_transport_error(self):
        with self.assertRaises(hub.APIError) as e:
            hub.API().request('GET', self.url + 'missing')
        self.assertEqual(e.exception.name, 'exception')
        self.assertIn('certificate', e.exception.description.lower())

if __name__ == '__main__':
    unittest.main()
