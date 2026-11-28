#!/usr/bin/python3
"""Loopback-only synthetic Hub fixture. Run inside a network-isolated test guest.

Usage: python3 port-hub-fixture.py CERT KEY
Serves the Hub API on https://127.0.0.1:18443. Credentials are synthetic.
"""
import json
import os
import ssl
import socket
import sys
import subprocess
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit, parse_qs

CREDS = dict(type='iamrole', accesskey='FIXTUREACCESSKEY',
             secretkey='fixture-secret-key', sessiontoken='fixture-token',
             expiration='2099-01-01T00:00:00Z')

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path)
        if path.path == '/api/backup/subkey/':
            body = {'subkey': 'fixture-subkey'}
        elif path.path == '/api/backup/credentials/':
            body = dict(CREDS)
            query = parse_qs(path.query)
            if 'scheduled' in query:
                body['scheduled'] = ('disabled' if os.path.exists('/root/scheduled-disabled')
                                     else 'allowed')
            if 'initialize' in query:
                body['daily_ready'] = True
        else:
            self.send_error(404)
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        # Never log request headers or synthetic credentials.
        sys.stderr.write('%s\n' % (fmt % args))

def check():
    """Run in a fresh network-none guest with Moto on loopback port 5000."""
    if os.geteuid() or os.environ.get('TKLBAM_DISPOSABLE_GUEST') != '1':
        raise SystemExit('requires root in an explicitly marked disposable guest')
    if any(line.split()[1] == '00000000' for line in
           Path('/proc/net/route').read_text().splitlines()[1:]):
        raise SystemExit('guest has a default network route')
    reg = Path('/var/lib/tklbam')
    if reg.exists() and any(reg.iterdir()):
        raise SystemExit('default registry must be empty')
    cert = '/usr/local/share/ca-certificates/tklbam-fixture.crt'
    key = '/root/tklbam-fixture.key'
    if Path(cert).exists() or Path(key).exists():
        raise SystemExit('fixture TLS files already exist')
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', key, '-out', cert, '-days', '2', '-subj', '/CN=localhost',
                    '-addext', 'subjectAltName=IP:127.0.0.1'], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    server = subprocess.Popen([sys.executable, __file__, cert, key],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    env = os.environ.copy()
    env.update(TKLBAM_APIURL='https://127.0.0.1:18443/api/backup/',
               AWS_ENDPOINT_URL_S3='http://127.0.0.1:5000',
               AWS_EC2_METADATA_DISABLED='true', AWS_DEFAULT_REGION='us-east-1',
               AWS_CONFIG_FILE='/root/tklbam-fixture-aws')
    for name in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN',
                 'CURL_CA_BUNDLE', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE'):
        env.pop(name, None)
    pypy = '/usr/lib/tklbam-pypy2/bin/pypy'
    prefix = 'import sys; sys.path[:0]=["/usr/lib/tklbam", "/usr/lib/tklbam/deps/lib"]; '
    probe = prefix + 'import hub; assert hub.Backups.get_sub_apikey("synthetic")=="fixture-subkey"'
    def run(args, **kw):
        return subprocess.run(args, env=env, check=True, **kw)
    try:
        deadline = time.monotonic() + 10
        while True:
            if server.poll() is not None:
                raise RuntimeError('fixture server exited before becoming ready')
            try:
                with socket.create_connection(('127.0.0.1', 18443), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('fixture server did not become ready')
                time.sleep(0.1)
        negative = prefix + """import hub
try:
    hub.Backups.get_sub_apikey('synthetic')
except hub.APIError as e:
    assert e.code == 500 and e.name == 'exception', str(e)
    assert '(60,' in e.description and 'certificate' in e.description.lower(), str(e)
else:
    raise AssertionError('untrusted certificate unexpectedly accepted')
"""
        run([pypy, '-c', negative])
        run(['update-ca-certificates'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        run([pypy, '-c', probe])
        print('PASS: guest-trusted HTTPS (untrusted certificate rejected first)', flush=True)
        setup = prefix + """import connection,registry,os
r=registry.registry
ident='a'*32
token='tklbam2.'+ident+'.'+'b'*43
r.sub_apikey=token
r.secret='fixture-secret'
r.key='fixture-key'
r._file_str(os.path.join(r.path,'hub-managed-daily'),ident+' managed')
connection.complete_daily_initialization(r)
assert connection.initialized_daily(r)==token
assert connection.authorize_scheduled(r)[1].type=='iamrole'
"""
        run([pypy, '-c', setup])
        Path(env['AWS_CONFIG_FILE']).write_text('[default]\ncredential_process = /usr/bin/tklbam-internal stsagent --json\n')
        os.chmod(env['AWS_CONFIG_FILE'], 0o600)
        boto = """import boto3
s=boto3.client('s3')
assert s.meta.endpoint_url=='http://127.0.0.1:5000'
s.create_bucket(Bucket='fixture-bucket')
s.put_object(Bucket='fixture-bucket',Key='probe',Body=b'fixture')
assert s.get_object(Bucket='fixture-bucket',Key='probe')['Body'].read()==b'fixture'
"""
        run(['/usr/bin/python3', '-c', boto])
        source = Path('/root/tklbam-fixture-source'); source.mkdir()
        (source / 'payload').write_text('synthetic payload\n')
        target = Path('/root/tklbam-fixture-restore'); target.mkdir()
        dup = prefix + """import hub,py2_duplicity as d
c=hub.Backups('fixture-subkey').get_credentials()
t=d.Target('s3://s3.amazonaws.com/fixture-bucket/chain',c,'fixture-passphrase')
d.Uploader(verbose=False)('/root/tklbam-fixture-source',t,force_cleanup=False)
d.Downloader()('/root/tklbam-fixture-restore',t)
assert open('/root/tklbam-fixture-restore/payload').read()=='synthetic payload\\n'
"""
        run([pypy, '-c', dup], stdout=subprocess.DEVNULL)
        print('PASS: Boto3 endpoint and real Duplicity upload/restore with STS', flush=True)
        listing = "import boto3,json; s=boto3.client('s3'); print(json.dumps(s.list_objects_v2(Bucket='fixture-bucket').get('Contents',[]),sort_keys=True,default=str))"
        before = subprocess.check_output(['/usr/bin/python3', '-c', listing], env=env)
        Path('/root/scheduled-disabled').touch()
        result = subprocess.run(['/usr/bin/tklbam-backup', '--scheduled', '--quiet'],
                                env=env, capture_output=True)
        after = subprocess.check_output(['/usr/bin/python3', '-c', listing], env=env)
        assert result.returncode == 0 and not result.stdout and not result.stderr
        assert before == after, 'scheduled denial changed S3 objects'
        print('PASS: scheduled denial exits quietly without changing S3 objects', flush=True)
    finally:
        server.terminate()
        server.wait()

if __name__ == '__main__':
    if sys.argv[1:] == ['--check']:
        check()
    elif len(sys.argv) == 3:
        server = HTTPServer(('127.0.0.1', 18443), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(sys.argv[1], sys.argv[2])
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.serve_forever()
    else:
        raise SystemExit(__doc__)
