#!/usr/bin/env python

import os
import sys
import unittest

try:
    from io import StringIO
except ImportError:
    from io import StringIO


sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "lib")))

from py2_duplicity import Target
import py2_duplicity as duplicity
from unittest.mock import patch
from types import SimpleNamespace


class TargetTest(unittest.TestCase):
    def assert_target(self, source, expected_region, expected_address):
        stdout = sys.stdout
        output = StringIO()
        try:
            sys.stdout = output
            target = Target(source, None, None)
        finally:
            sys.stdout = stdout

        self.assertEqual(target.region, expected_region)
        self.assertEqual(target.address, expected_address)
        self.assertEqual(output.getvalue(), "")

    def test_legacy_default_s3_endpoint(self):
        self.assert_target(
            "s3://s3.amazonaws.com/tklbam-us-east-1-example/prefix",
            "us-east-1",
            "s3://tklbam-us-east-1-example/prefix")

    def test_regional_s3_endpoints(self):
        cases = (
            ("s3-eu-west-1.amazonaws.com", "eu-west-1"),
            ("s3.eu-central-1.amazonaws.com", "eu-central-1"),
            ("s3.dualstack.ap-southeast-2.amazonaws.com", "ap-southeast-2"),
        )
        for endpoint, region in cases:
            self.assert_target(
                "s3://%s/tklbam-example/prefix" % endpoint,
                region,
                "s3://tklbam-example/prefix")

    def test_non_s3_targets(self):
        for address in (
                "file:///var/backups/example",
                "rsync://backup.example/path",
                "ssh://backup.example/path",
                "ftp://backup.example/path"):
            self.assert_target(address, "", address)


class DuplicityProcessTest(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    @patch.object(duplicity, 'iamroot', return_value=False)
    @patch.object(duplicity, 'Popen')
    def test_role_s3_upload_checksum_default(self, popen, iamroot):
        popen.return_value.wait.return_value = 0
        target = Target('s3://s3.amazonaws.com/example/prefix',
                        SimpleNamespace(type='iamrole'), 'pass')
        duplicity.Uploader()('/source', target)
        cleanup, backup = popen.call_args_list
        key = 'AWS_REQUEST_CHECKSUM_CALCULATION'
        self.assertNotIn(key, cleanup.kwargs['env'])
        self.assertEqual(backup.kwargs['env'][key], 'when_required')
        self.assertNotIn('AWS_RESPONSE_CHECKSUM_VALIDATION', backup.kwargs['env'])
        self.assertNotIn(key, os.environ)
        self.assertFalse(os.path.exists(backup.kwargs['env']['AWS_CONFIG_FILE']))

        os.environ[key] = 'when_supported'
        duplicity.Uploader()('/source', target, force_cleanup=False)
        self.assertEqual(popen.call_args.kwargs['env'][key], 'when_supported')

    @patch.dict(os.environ, {}, clear=True)
    @patch.object(duplicity, 'iamroot', return_value=False)
    @patch.object(duplicity, 'Popen')
    def test_other_commands_keep_checksum_defaults(self, popen, iamroot):
        popen.return_value.wait.return_value = 0
        role = SimpleNamespace(type='iamrole')
        user = SimpleNamespace(type='iamuser', accesskey='key', secretkey='secret', sessiontoken='')
        for args, creds in (
                (('restore', 's3://example/prefix', '/dest'), role),
                (('backup', '/source', 'file:///dest'), role),
                (('backup', '/source', 's3://example/prefix'), user),
                (('backup', '/source', 's3://example/prefix'), None)):
            with self.subTest(args=args, credential_type=getattr(creds, 'type', None)):
                duplicity.Duplicity(*args).run('pass', creds)
                env = popen.call_args.kwargs['env']
                self.assertNotIn('AWS_REQUEST_CHECKSUM_CALCULATION', env)
                self.assertNotIn('AWS_RESPONSE_CHECKSUM_VALIDATION', env)

    def test_role_config_cleanup_on_failure(self):
        seen = {}

        class Child:
            def __init__(self, command, env):
                seen.update(env)
                self.path = env['AWS_CONFIG_FILE']
                with open(self.path) as f:
                    assert 'credential_process = /usr/bin/tklbam-internal stsagent --json' in f.read()
                assert os.stat(self.path).st_mode & 0o777 == 0o600
                assert all(name not in env for name in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN'))

            def wait(self):
                assert os.path.exists(self.path)
                return 7

        with patch.dict(os.environ, {'AWS_ACCESS_KEY_ID': 'old', 'AWS_SECRET_ACCESS_KEY': 'old',
                                     'AWS_SESSION_TOKEN': 'old', 'UNRELATED_FIXTURE': 'kept'}), \
             patch.object(duplicity, 'Popen', Child), patch.object(duplicity, 'iamroot', return_value=False):
            with self.assertRaises(duplicity.Error) as error:
                duplicity.Duplicity('backup', '/source', 'file:///target').run(
                    'synthetic-passphrase', SimpleNamespace(type='iamrole'))
        self.assertIn('exitcode (7)', str(error.exception))
        self.assertNotIn('synthetic-passphrase', str(error.exception))
        self.assertEqual(seen['UNRELATED_FIXTURE'], 'kept')
        self.assertFalse(os.path.exists(seen['AWS_CONFIG_FILE']))

    def test_static_credentials_and_unrelated_environment(self):
        seen = {}

        class Child:
            def __init__(self, command, env):
                seen.update(env)

            def wait(self):
                return 0

        creds = SimpleNamespace(type='iamuser', accesskey='access', secretkey='secret', sessiontoken='token')
        with patch.dict(os.environ, {'UNRELATED_FIXTURE': 'kept'}), \
             patch.object(duplicity, 'Popen', Child), patch.object(duplicity, 'iamroot', return_value=False):
            duplicity.Duplicity('backup', '/source', 'file:///target').run('pass', creds)
        self.assertEqual((seen['AWS_ACCESS_KEY_ID'], seen['AWS_SECRET_ACCESS_KEY'],
                          seen['X_AMZ_SECURITY_TOKEN'], seen['UNRELATED_FIXTURE']),
                         ('access', 'secret', 'token', 'kept'))


if __name__ == "__main__":
    unittest.main()
