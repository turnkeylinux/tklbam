#!/usr/bin/env python3
"""Exercise participant retention and rollback retry without system mutation."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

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

    def test_native_postgresql_capability_requires_signed_participant(self):
        dispatcher = fixture.hooks.Hooks('restore')
        path = self.profile / 'capabilities.json'
        with patch.object(fixture.hooks, '_verify_profile_hooks') as verify:
            for invalid in ({'native_postgresql': True}, dict(self.cap, native_postgresql=1),
                            dict(self.cap, native_postgresql=True, strict_postgresql=True)):
                path.write_text(json.dumps(invalid))
                with self.assertRaises(fixture.hooks.HookError):
                    dispatcher.restore_capabilities()
            native = dict(self.cap, native_postgresql=True)
            path.write_text(json.dumps(native))
            self.assertEqual(dispatcher.restore_capabilities(), native)
            self.assertEqual(verify.call_args.args[0], [str(path)])

    def test_native_postgresql_leaves_mysql_in_generic_rollback(self):
        with patch('rollback.mysql.backup') as mysql, patch('rollback.pgsql.backup') as postgres:
            self.rb.save_database(skip_postgresql=True)
            mysql.assert_called_once()
            postgres.assert_not_called()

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
        with self.assertRaisesRegex(Rollback.Error, 'Interrupted restore retains previous rollback'):
            Rollback.create(str(old))

    def test_committed_restore_preserves_predecessor_until_next_commit(self):
        self.register()
        with patch.object(fixture.hooks, '_verify_profile_hooks'):
            self.rb.commit_restore()
            self.assertTrue((self.root / 'rollback' / 'restore-complete').is_file())
            later = Rollback.create(str(self.root / 'rollback'))
            self.assertTrue((self.root / 'rollback.previous' / 'participant' / 'hook').is_file())
            later.commit_restore()
            self.assertFalse((self.root / 'rollback.previous').exists())
            self.assertTrue((self.root / 'rollback' / 'restore-complete').is_file())
            Rollback.create(str(self.root / 'rollback'))

    def test_interrupted_commit_keeps_previous_until_verified_resume(self):
        self.register()
        with patch.object(fixture.hooks, '_verify_profile_hooks'):
            self.rb.commit_restore()
            later = Rollback.create(str(self.root / 'rollback'))
            with self.assertRaisesRegex(Rollback.Error, 'Interrupted restore'):
                Rollback.create(str(self.root / 'rollback'))
            self.assertTrue((self.root / 'rollback.previous' / 'participant' / 'hook').exists())
            later.commit_restore()
            self.assertFalse((self.root / 'rollback.previous').exists())

    def test_successful_rollback_reattaches_previous_signed_participant(self):
        self.register()
        current = self.root / 'rollback'
        retained = current / 'participant' / 'recovery-data'
        retained.write_text('prior recovery')
        with patch.object(fixture.hooks, '_verify_profile_hooks'):
            self.rb.commit_restore()
            later = Rollback.create(str(current))
        self.rb = later
        self.register()
        with patch.object(fixture.hooks, '_verify_profile_hooks'), \
             patch.object(fixture.hooks.Hooks, 'acquire_operation_lock', return_value=None), \
             patch.object(fixture.hooks, '_run_hooks') as run:
            later.rollback()
            self.assertEqual(run.call_args.args[1], ('restore', 'rollback'))
            self.assertEqual(retained.read_text(), 'prior recovery')
            self.assertFalse((self.root / 'rollback.previous').exists())
            prior = Rollback(str(current))
            prior.rollback()
            self.assertFalse(current.exists())

    def test_handoff_resumes_after_removal_without_replaying_rollback(self):
        current = self.root / 'rollback'
        (current / 'recovery-data').write_text('prior recovery')
        interrupted = Rollback.create(str(current), preserve_existing=True)
        with patch('rollback.os.rename', side_effect=InterruptedError('interrupted during handoff')):
            with self.assertRaises(InterruptedError):
                interrupted.rollback()
        self.assertFalse(current.exists())
        self.assertTrue(Rollback.resume_rollback_handoff(str(current)))
        self.assertEqual((current / 'recovery-data').read_text(), 'prior recovery')
        self.assertFalse(Rollback.resume_rollback_handoff(str(current)))

    def test_concurrent_handoff_retries_preserve_recovery_directory(self):
        current = self.root / 'rollback'
        (current / 'recovery-data').write_text('prior recovery')
        Rollback.create(str(current), preserve_existing=True)
        (self.root / 'rollback.previous' / 'rollback-handoff').write_text('complete\n')
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(Rollback.resume_rollback_handoff, [str(current)] * 8))
        self.assertEqual(sum(results), 1)
        self.assertEqual((current / 'recovery-data').read_text(), 'prior recovery')

    def test_handoff_resumes_after_reattachment_without_removing_prior(self):
        current = self.root / 'rollback'
        (current / 'recovery-data').write_text('prior recovery')
        interrupted = Rollback.create(str(current), preserve_existing=True)
        real_unlink = os.unlink

        def interrupt_handoff(path, *args, **kwargs):
            if Path(path) == current / 'rollback-handoff':
                raise InterruptedError('interrupted during marker removal')
            return real_unlink(path, *args, **kwargs)

        with patch('rollback.os.unlink', side_effect=interrupt_handoff):
            with self.assertRaises(InterruptedError):
                interrupted.rollback()
        self.assertTrue(Rollback.resume_rollback_handoff(str(current)))
        self.assertEqual((current / 'recovery-data').read_text(), 'prior recovery')
        self.assertFalse(Rollback.resume_rollback_handoff(str(current)))

    def test_real_signed_participant_survives_profile_removal_and_rolls_back(self):
        home = self.root / 'gnupg'
        home.mkdir(mode=0o700)
        env = dict(os.environ, GNUPGHOME=str(home))
        gpg = ['gpg', '--batch', '--no-tty', '--pinentry-mode', 'loopback', '--passphrase', '']
        subprocess.run(gpg + ['--quick-generate-key', 'Offline Fixture <fixture@example.test>', 'ed25519', 'sign', '0'],
                       env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        keyring = self.root / 'profile-keyring.gpg'
        with keyring.open('wb') as out:
            subprocess.run(gpg + ['--export', 'fixture@example.test'], env=env, check=True, stdout=out)
        self.script.write_text('#!/bin/sh\nprintf "%s %s\\n" "$1" "$2" >> "$PARTICIPANT_TEST_LOG"\n')
        os.environ['PARTICIPANT_TEST_LOG'] = str(self.root / 'participant-calls')
        self.addCleanup(os.environ.pop, 'PARTICIPANT_TEST_LOG', None)
        self.cap['rollback_participant']['sha256'] = hashlib.sha256(self.script.read_bytes()).hexdigest()
        (self.profile / 'capabilities.json').write_text(json.dumps(self.cap))
        for name in ('native', 'capabilities.json'):
            subprocess.run(gpg + ['--yes', '--detach-sign', '--output', str(self.profile / (name + '.sig')), str(self.profile / name)],
                           env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def real_exec(path, *args):
            subprocess.check_call([path, *args])
        dispatcher = fixture.hooks.Hooks('restore')
        dispatcher.PROFILE_KEYRING = str(keyring)
        with patch.object(fixture.hooks.executil, 'system', side_effect=real_exec), \
             patch.object(fixture.hooks.Hooks, 'PROFILE_KEYRING', str(keyring)), \
             patch.object(fixture.hooks.Hooks, 'OPERATION_LOCK_DIR', str(self.root)):
            capabilities = dispatcher.restore_capabilities()
            dispatcher.register_participant(self.rb, capabilities)
            retained = self.root / 'rollback' / 'participant' / 'capabilities.json'
            original = retained.read_bytes()
            retained.write_bytes(original + b' ')
            with self.assertRaises(fixture.hooks.HookError):
                self.rb.commit_restore()
            retained.write_bytes(original)
            self.rb.commit_restore()
            shutil.rmtree(self.profile.parent)
            self.rb.rollback()
        self.assertFalse((self.root / 'rollback').exists())
        self.assertEqual((self.root / 'participant-calls').read_text().splitlines(), ['restore prepare', 'restore rollback'])
        os.environ.pop('TKLBAM_ROLLBACK_DIR', None)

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
