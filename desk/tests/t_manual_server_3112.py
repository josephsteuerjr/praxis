"""Manual desktop connection: genuine HTTPS on loopback, without CORS or any profile."""
import datetime
import ipaddress
import json
import ssl
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import python_desktop_commands as commands


class ManualServer(unittest.TestCase):
    def test_native_https_only_with_bearer_and_no_redirects_or_secret_output(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = root / 'helene.json'
        config.write_text('{}')
        owner = SimpleNamespace(current=lambda: SimpleNamespace(config=config))
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'fixture.invalid')])
        now = datetime.datetime.now(datetime.timezone.utc)
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(minutes=1))
                .not_valid_after(now+datetime.timedelta(hours=1))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
                .sign(key, hashes.SHA256()))
        pem = root / 'tls.pem'
        pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(pem)
        seen = []

        class Origin(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                seen.append((self.path, self.headers.get('Origin'), self.headers.get('Authorization') == 'Bearer fixture'))
                self.send_response(status)
                if status == 302: self.send_header('Location', '/elsewhere')
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(('127.0.0.1', 0), Origin)
        self.addCleanup(server.server_close)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f'https://127.0.0.1:{server.server_port}'
        def verify(address):
            return commands.invoke(owner, 'server_connection', {'action': 'check-agent',
                'request': json.dumps({'base': address, 'key': 'fixture'})})
        status, body = 200, b'{"agent":"Hello", "private":"do not return"}'
        self.assertFalse(verify(base)['ok'])  # untrusted TLS
        self.assertEqual(seen, [])
        session = aiohttp.ClientSession
        trusted = ssl.create_default_context(cafile=str(pem))
        with patch.object(aiohttp, 'ClientSession', lambda **kw: session(connector=aiohttp.TCPConnector(ssl=trusted), **kw)):
            for other in (base.replace('https:', 'http:'), base+'/subpath', base+'?q', base+'#f', base.replace('://', '://user@')):
                self.assertFalse(verify(other)['ok'])
            self.assertEqual(seen, [])
            self.assertEqual(verify(base), {'ok': True})
            for status, body, reason in ((403, b'fixture', 'key'), (302, b'', 'unavailable'),
                                         (200, b'{}', 'agent'), (200, b'fixture', 'unavailable'),
                                         (200, b'{"agent":"x"}'+b' '*262144, 'unavailable')):
                self.assertEqual(verify(base), {'ok': False, 'reason': reason})
        self.assertEqual(seen, [('/api/state', None, True)] * 6)
        self.assertEqual(config.read_text(), '{}')


if __name__ == '__main__': unittest.main()
