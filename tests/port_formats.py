#!/usr/bin/python3
"""Persisted format and shared I/O compatibility checks."""
import os
import io
import subprocess
import stat
import sys
import tempfile
import types
import unittest
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lib")))

sys.modules['hub'] = types.SimpleNamespace(Backups=type('Backups', (), {'NotInitialized': type('NotInitialized', (Exception,), {})}))
sys.modules['py2_duplicity'] = types.ModuleType('py2_duplicity')
os.environ['TKLBAM_REGISTRY'] = tempfile.mkdtemp(prefix='tklbam-registry-')
import dirindex
import keypacket
import passphrase
import registry
from pylib import executil
from pylib.command import Command
from pylib.temp import TempFile, TempDir
from pylib.paths import Paths
from pylib.stdtrap import getoutput

FIXTURE = os.environ.get('TKLBAM_PORT_FIXTURE')

class Formats(unittest.TestCase):
    def test_packets(self):
        for phrase in ('', 'fixture-passphrase', 'café-fixture'):
            packet = keypacket.fmt('secret-café', phrase)
            self.assertEqual(keypacket.parse(packet, phrase), 'secret-café')
            with self.assertRaises(keypacket.Error):
                keypacket.parse(packet, 'wrong')
            with self.assertRaises(keypacket.Error):
                keypacket.parse(packet[:-5], phrase)
        self.assertRegex(passphrase.random_passphrase(), r'^[A-Z2-7]{4}(-[A-Z2-7]{4}){3}$')

    @unittest.skipUnless(FIXTURE, 'set TKLBAM_PORT_FIXTURE to legacy fixture')
    def test_legacy_packets(self):
        with open(os.path.join(FIXTURE, 'registry/secret'), encoding='utf-8', errors='surrogateescape') as f:
            secret = f.read().strip()
        for name, phrase in [('empty', ''), ('ascii', 'fixture-passphrase'), ('utf8', 'café-fixture')]:
            with open(os.path.join(FIXTURE, 'packets', name)) as f:
                packet = f.read()
            self.assertEqual(keypacket.parse(packet, phrase), secret)
            with self.assertRaises(keypacket.Error):
                keypacket.parse(packet, 'wrong')

    def test_directory_index(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.fsdecode(os.fsencode(root) + b'/invalid-\xff')
            with open(path, 'w') as f: f.write('content')
            os.symlink(os.path.basename(path), os.path.join(root, 'link'))
            index = dirindex.DirIndex(); index.walk(root)
            filename = os.path.join(root, 'index')
            index.save(filename)
            loaded = dirindex.DirIndex(filename)
            self.assertEqual(set(index), set(loaded))
            self.assertEqual(loaded.diff(loaded), ([], [], []))
            self.assertEqual(loaded[os.path.join(root, 'link')].symlink, os.path.basename(path))
            self.assertEqual(loaded[path].mod, index[path].mod)

    def test_directory_byte_order_and_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            paths = [os.fsdecode(os.fsencode(root) + b'/' + suffix)
                     for suffix in (b'\x80', b'\xc3\xa9')]
            for path in paths:
                with open(path, 'w') as f: f.write('x')
                os.utime(path, (1000.5, 1000.5))
            link = os.path.join(root, 'link')
            os.symlink('prefix\r-middle\u00a0', link)
            index = dirindex.DirIndex(); index.walk(root)
            self.assertEqual(index[paths[0]].mtime, 1000.5)
            filename = os.path.join(root, 'index')
            index.save(filename)
            with open(filename, 'rb') as f: data = f.read()
            self.assertLess(data.index(os.fsencode(paths[0])), data.index(os.fsencode(paths[1])))
            loaded = dirindex.DirIndex(filename)
            self.assertEqual(loaded[link].symlink, 'prefix\r-middle\u00a0')
            self.assertEqual(loaded[paths[0]].mtime, 1000)
            self.assertIn(paths[0], index.diff(loaded)[1])

    def test_profile_paths_preserve_legacy_bytes(self):
        self.assertEqual(dirindex.read_paths(io.StringIO('/data/keep\u00a0\n')), ['/data/keep\u00a0'])
        import backup
        with tempfile.TemporaryDirectory() as root:
            raw_path = os.fsencode(root) + b'/file-\xff\xc2\xa0'
            with open(raw_path, 'wb') as f: f.write(b'data')
            config = os.path.join(root, 'dirindex.conf')
            with open(config, 'wb') as f: f.write(raw_path + b'\n')
            empty = os.path.join(root, 'empty-index')
            with open(empty, 'w'): pass
            delta, olist = os.path.join(root, 'delta'), os.path.join(root, 'olist')
            worker = backup.Backup.__new__(backup.Backup); worker.verbose = False
            worker._write_whatchanged(delta, olist, empty, config)
            with open(olist, 'rb') as f: self.assertEqual(f.read(), raw_path + b'\n')
            cli = os.path.join(os.path.dirname(__file__), '..', 'lib', 'cmd_internal.py')
            for source in (config, '-'):
                index = os.path.join(root, 'index-' + ('stdin' if source == '-' else 'file'))
                subprocess.run([sys.executable, cli, 'dirindex', '-c', '-i', source, index],
                               input=raw_path + b'\n' if source == '-' else None,
                               check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                with open(index, 'rb') as f: self.assertIn(raw_path + b'\t', f.read())

    def test_temp_file_and_directory(self):
        tmp = TempFile('format-', '.txt')
        path = tmp.path
        self.assertTrue(os.path.basename(path).startswith('format-'))
        print('café', file=tmp)
        tmp.close()
        with open(path, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'café\n')
        pid = os.fork()
        if pid == 0:
            tmp.remove()
            os._exit(0)
        self.assertEqual(os.waitpid(pid, 0)[1], 0)
        self.assertTrue(os.path.exists(path))
        tmp.remove(); tmp.remove()
        self.assertFalse(os.path.exists(path))

        directory = TempDir(prefix='profile-')
        profile = Paths(directory)
        self.assertEqual(str(profile), directory.path)
        with TempFile() as index:
            dirindex.create(index.path, [directory])
            self.assertIn(directory.path, dirindex.DirIndex(index.path))
        pid = os.fork()
        if pid == 0:
            directory.remove()
            os._exit(0)
        self.assertEqual(os.waitpid(pid, 0)[1], 0)
        self.assertTrue(os.path.isdir(directory))
        directory.remove(); directory.remove()
        self.assertFalse(os.path.exists(directory))

    def test_pty_command(self):
        command = Command(['sh', '-c', 'printf "ready\\n"; exec sleep 30'], pty=True)
        try:
            self.assertEqual(command.fromchild.readline().strip(), 'ready')
            command.terminate()
            self.assertTrue(command.wait(timeout=3))
            self.assertFalse(command.running)
        finally:
            if command.running: command.terminate()

    def test_registry_and_subprocess(self):
        with tempfile.TemporaryDirectory() as root:
            reg = registry._Registry(root)
            reg.secret = 'secret-café'; self.assertEqual(reg.secret, 'secret-café')
            self.assertEqual(stat.S_IMODE(os.stat(reg.path.secret).st_mode), 0o600)
        self.assertEqual(executil.getoutput_popen(['printf', 'café']), 'café')
        self.assertEqual(os.fsencode(executil.getoutput('printf', r'\377')), b'\xff')
        with self.assertRaises(executil.ExecError) as invalid:
            executil.getoutput("sh -c", r"printf '\377'; exit 7")
        self.assertEqual(invalid.exception.exitcode, 7)
        self.assertEqual(os.fsencode(invalid.exception.output), b'\xff')
        self.assertEqual(getoutput(lambda: os.system('printf café')), 'café')
        with self.assertRaises(executil.ExecError) as error:
            executil.getoutput_popen(['sh', '-c', 'printf café >&2; exit 3'])
        self.assertEqual(error.exception.exitcode, 3)
        self.assertIn('café', str(error.exception))

if __name__ == '__main__': unittest.main()
