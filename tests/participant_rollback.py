#!/usr/bin/env python3
"""Exercise participant retention and rollback retry without system mutation."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import profile_hooks as fixture
fixture.pylib.__path__ = [str(Path(__file__).resolve().parents[1] / 'lib' / 'pylib')]
sys.modules['hooks'] = fixture.hooks
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from rollback import Rollback


class ParticipantRollbackTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.profile = self.root / 'profile' / 'hooks.d'
        self.profile.mkdir(parents=True)
        fixture.registry.profile = str(self.profile.parent)
        self.addCleanup(setattr, fixture.registry, 'profile', None)
        self.script = self.profile / 'native'
        self.script.write_text('#!/bin/sh\nexit 0\n')
        self.script.chmod(0o755)
        (self.profile / 'native.sig').write_text('signature')
        self.cap = {'operation_lock': 'discourse', 'preflight_hook': True,
                    'rollback_participant': {'name': 'native',
                        'sha256': hashlib.sha256(self.script.read_bytes()).hexdigest()}}
        (self.profile / 'capabilities.json').write_text(json.dumps(self.cap))
        (self.profile / 'capabilities.json.sig').write_text('signature')
        self.rb = Rollback.create(str(self.root / 'rollback'))

    def register(self):
        with patch.object(fixture.hooks, '_verify_profile_hooks'), patch.object(fixture.hooks, '_run_hooks') as run:
            fixture.hooks.Hooks('restore').register_participant(self.rb, self.cap)
            self.assertEqual(run.call_args.args[1], ('restore', 'prepare'))
        os.environ.pop('TKLBAM_ROLLBACK_DIR', None)

    def test_capability_requires_signed_identity_and_valid_lock(self):
        dispatch = fixture.hooks.Hooks('restore')
        with patch.object(fixture.hooks, '_verify_profile_hooks') as verify:
            self.assertEqual(dispatch.restore_capabilities(), self.cap)
            self.assertEqual(verify.call_args.args[0], [str(self.profile / 'capabilities.json')])
            invalid = dict(self.cap, rollback_participant={'name': '../unsafe', 'sha256': '0' * 64})
            (self.profile / 'capabilities.json').write_text(json.dumps(invalid))
            with self.assertRaises(fixture.hooks.HookError):
                dispatch.restore_capabilities()

    def test_tamper_rejected_and_old_state_cannot_be_replaced(self):
        self.register()
        with self.assertRaisesRegex(Rollback.Error, 'Unfinished'):
            Rollback.create(str(self.root / 'rollback'))
        hook = self.root / 'rollback' / 'participant' / 'hook'
        hook.write_text('altered')
        with patch.object(fixture.hooks, '_verify_profile_hooks'):
            with self.assertRaisesRegex(fixture.hooks.HookError, 'digest mismatch'):
                fixture.hooks.verify_participant(str(hook.parent), 'unused')
        self.assertTrue(hook.exists())

    def test_failed_participant_retry_skips_completed_generic_rollback(self):
        self.register()
        generic = []
        with patch.object(fixture.hooks, '_verify_profile_hooks'), \
             patch.object(fixture.hooks.Hooks, 'acquire_operation_lock', return_value=None), \
             patch.object(fixture.hooks, '_run_hooks', side_effect=[RuntimeError('native failure'), None]), \
             patch.object(self.rb, 'rollback_database', side_effect=lambda: generic.append('db')), \
             patch.object(self.rb, 'rollback_files', side_effect=lambda: generic.append('files')), \
             patch.object(self.rb, 'rollback_new_packages', side_effect=lambda: generic.append('packages')):
            with self.assertRaisesRegex(RuntimeError, 'native failure'):
                self.rb.rollback()
            self.assertTrue((self.root / 'rollback' / 'participant' / 'generic-complete').is_file())
            self.rb.rollback()
        self.assertEqual(generic, ['db', 'files', 'packages'])
        self.assertFalse((self.root / 'rollback').exists())

    def test_prepare_failure_keeps_both_recovery_states(self):
        old = self.root / 'older'
        old.mkdir()
        (old / 'data').write_text('prior recovery')
        operation = Rollback.create(str(old), preserve_existing=True)
        with patch.object(fixture.hooks, '_verify_profile_hooks'), \
             patch.object(fixture.hooks, '_run_hooks', side_effect=RuntimeError('prepare failed')):
            with self.assertRaisesRegex(RuntimeError, 'prepare failed'):
                fixture.hooks.Hooks('restore').register_participant(operation, self.cap)
        os.environ.pop('TKLBAM_ROLLBACK_DIR', None)
        self.assertEqual((self.root / 'older.previous' / 'data').read_text(), 'prior recovery')
        self.assertTrue((old / 'participant' / 'hook').exists())

    def test_previous_rollback_is_preserved_and_cannot_be_replaced(self):
        old = self.root / 'old'
        old.mkdir()
        (old / 'data').write_text('prior recovery')
        Rollback.create(str(old), preserve_existing=True)
        self.assertEqual((self.root / 'old.previous' / 'data').read_text(), 'prior recovery')
        with self.assertRaisesRegex(Rollback.Error, 'Previous rollback retained'):
            Rollback.create(str(old))

    def test_invalid_signature_prevents_generic_rollback(self):
        self.register()
        with patch.object(fixture.hooks, '_verify_profile_hooks', side_effect=fixture.hooks.HookError('bad signature')), \
             patch.object(self.rb, 'rollback_database') as database:
            with self.assertRaises(fixture.hooks.HookError):
                self.rb.rollback()
            database.assert_not_called()
        self.assertTrue((self.root / 'rollback').exists())

if __name__ == '__main__':
    unittest.main()
