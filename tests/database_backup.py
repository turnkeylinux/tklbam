#!/usr/bin/env python
"""Database export failures must prevent a successful backup."""
import os
import shutil
import sys
import tempfile
import types
import unittest
import io

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', 'lib')))

import backup
import mysql
import pgsql
import cliwrapper
import restore
from changes import Change, Changes
from pylib import executil
from utils import AttrDict
from unittest.mock import patch


class DatabaseBackupTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.originals = []
        self.profile = AttrDict(path=self.root, profile_id='test')
        self.overrides = AttrDict(fs=[], mydb=[], pgdb=[])
        self.patch(mysql.MysqlService, 'is_running', lambda: False)
        self.patch(pgsql.PgsqlService, 'is_running', lambda: False)

    def tearDown(self):
        for obj, name, value in reversed(self.originals):
            setattr(obj, name, value)
        shutil.rmtree(self.root)

    def patch(self, obj, name, value):
        self.originals.append((obj, name, obj.__dict__[name]))
        if isinstance(obj, type):
            value = staticmethod(value)
        setattr(obj, name, value)

    def create_backup(self, skip_database=False, **kwargs):
        return backup.Backup(self.profile, self.overrides,
                             skip_files=True, skip_packages=True,
                             skip_database=skip_database,
                             verbose=False, extras_root=self.root, **kwargs)

    def assert_export_aborts(self, module, service):
        self.patch(service, 'is_running', lambda: True)

        def fail(*args, **kwargs):
            raise module.Error('database export: No space left on device')

        self.patch(module, 'backup', fail)
        with self.assertRaises(module.Error) as raised:
            self.create_backup()
        self.assertIn('No space left on device', str(raised.exception))
        self.assertFalse(os.path.exists(os.path.join(self.root, 'TKLBAM')))

    def test_postgresql_failure_aborts_backup(self):
        self.assert_export_aborts(pgsql, pgsql.PgsqlService)

    def test_mysql_failure_aborts_backup(self):
        self.assert_export_aborts(mysql, mysql.MysqlService)

    def test_absent_databases_allow_file_backup(self):
        result = self.create_backup()
        self.assertTrue(os.path.isfile(result.extras_paths.backup_conf))

    def test_running_databases_are_exported(self):
        calls = []
        for module, service in [(mysql, mysql.MysqlService),
                                (pgsql, pgsql.PgsqlService)]:
            self.patch(service, 'is_running', lambda: True)
            self.patch(module, 'backup', lambda *args, **kwargs: calls.append(args[0]))
        result = self.create_backup()
        self.assertEqual(calls, [result.extras_paths.myfs, result.extras_paths.pgfs])

    def test_native_postgresql_preserves_mysql_and_invalidates_generic_resume(self):
        calls = []
        for module, service in ((mysql, mysql.MysqlService), (pgsql, pgsql.PgsqlService)):
            self.patch(service, 'is_running', lambda: True)
            self.patch(module, 'backup', lambda *args, **kwargs: calls.append(args[0]))
        generic = self.create_backup()
        os.mkdir(generic.extras_paths.pgfs)
        calls.clear()

        native = self.create_backup(resume=True, native_postgresql=True)
        self.assertFalse(native.resume)
        self.assertEqual(calls, [native.extras_paths.myfs])
        self.assertFalse(os.path.lexists(native.extras_paths.pgfs))
        self.assertTrue(backup.BackupConf.fromfile(native.extras_paths.backup_conf).native_postgresql)

    def test_native_postgresql_rejects_mixed_or_unowned_archive_before_rollback(self):
        native = self.create_backup(native_postgresql=True)
        with patch.object(restore.Rollback, 'create') as create:
            with self.assertRaisesRegex(restore.Error, 'requires a signed'):
                restore.Restore(self.root)
            os.symlink('/nonexistent', native.extras_paths.pgfs)
            with self.assertRaisesRegex(restore.Error, 'without generic PostgreSQL data'):
                restore.Restore(self.root, native_postgresql=True)
            create.assert_not_called()

    def test_native_postgresql_keeps_generic_mysql_restore(self):
        native = self.create_backup(native_postgresql=True)
        os.mkdir(native.extras_paths.myfs)
        with patch.object(restore.Rollback, 'create') as create, \
             patch.object(mysql, 'restore') as mysql_restore, \
             patch.object(pgsql, 'restore') as pgsql_restore, \
             patch('sys.stdout', new_callable=io.StringIO):
            runner = restore.Restore(self.root, native_postgresql=True)
            runner.database()
            create.return_value.save_database.assert_called_once_with(skip_postgresql=True)
            mysql_restore.assert_called_once()
            pgsql_restore.assert_not_called()

    def test_explicit_skip_does_not_export_running_databases(self):
        for module, service in [(mysql, mysql.MysqlService),
                                (pgsql, pgsql.PgsqlService)]:
            self.patch(service, 'is_running', lambda: True)

            def unexpected(*args, **kwargs):
                self.fail('database export requested despite skip_database')

            self.patch(module, 'backup', unexpected)
        self.create_backup(skip_database=True)


class PgDumpPipelineTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.source = os.path.join(self.root, 'source')
        os.mkdir(self.source)
        with open(os.path.join(self.source, 'toc.dat'), 'w') as stream:
            stream.write('dump fixture\n')
        self.original_su = pgsql.su
        self.original_path = os.environ['PATH']
        self.output = os.path.join(self.root, 'dump')
        os.mkdir(self.output)

    def tearDown(self):
        pgsql.su = self.original_su
        os.environ['PATH'] = self.original_path
        shutil.rmtree(self.root)

    def producer(self, status):
        # A complete tar stream followed by an exporter failure reproduces the
        # case where tar succeeds but the database exporter does not.
        pgsql.su = lambda command: '(tar c -C %s toc.dat; exit %d)' % (
            executil.mkarg(self.source), status)

    def test_success_writes_manifest_and_extracts_dump(self):
        self.producer(0)
        pgsql.dumpdb(self.output, 'example')
        with open(os.path.join(self.output, 'example', 'manifest.txt')) as stream:
            self.assertEqual(stream.read(), 'toc.dat\n')
        self.assertTrue(os.path.isfile(os.path.join(self.output, 'example', 'toc.dat')))

    def test_producer_failure_is_not_hidden_by_successful_tar(self):
        self.producer(7)
        with self.assertRaises(executil.ExecError):
            pgsql.dumpdb(self.output, 'example')
        self.assertFalse(os.path.exists(os.path.join(self.output, 'example', 'manifest.txt')))

    def test_failed_export_removes_partial_backup_and_reports_error(self):
        self.producer(7)
        original_list_databases = pgsql.list_databases
        pgsql.list_databases = lambda: ['example']
        try:
            with self.assertRaises(pgsql.Error) as raised:
                pgsql.backup(self.output)
        finally:
            pgsql.list_databases = original_list_databases
        self.assertIn('pgsql backup failed', str(raised.exception))
        self.assertIn('exitcode (7)', str(raised.exception))
        self.assertFalse(os.path.exists(self.output))

    def test_consumer_failure_aborts_dump(self):
        self.producer(0)
        bindir = os.path.join(self.root, 'bin')
        os.mkdir(bindir)
        path = os.path.join(bindir, 'tar')
        with open(path, 'w') as stream:
            stream.write('#!/bin/sh\nif [ "$1" = c ]; then exec /bin/tar "$@"; fi\nexit 9\n')
        os.chmod(path, 0o755)
        os.environ['PATH'] = bindir + os.pathsep + self.original_path
        with self.assertRaises(executil.ExecError):
            pgsql.dumpdb(self.output, 'example')
        self.assertFalse(os.path.exists(os.path.join(self.output, 'example', 'manifest.txt')))


class ProcessBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.environ['PATH']
        os.environ['PATH'] = self.tmp + os.pathsep + self.path

    def tearDown(self):
        os.environ['PATH'] = self.path
        shutil.rmtree(self.tmp)

    def test_mariadb_sandbox_preamble_preserves_first_database(self):
        sql = (
            "CREATE DATABASE `mediawiki`;\n"
            "USE `mediawiki`;\n"
            "CREATE TABLE `page` (`id` int);\n"
            "INSERT INTO `page` VALUES (17);\n"
            "CREATE DATABASE `mysql`;\n"
            "USE `mysql`;\n"
            "CREATE TABLE `example` (`id` int);\n"
            "INSERT INTO `example` VALUES (23);\n"
        )
        for marker in ("/*M!", "/*!"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory(dir=self.tmp) as directory:
                preamble = marker + r"999999\- enable the sandbox mode */ " + "\n"
                mysql.mysql2fs(io.StringIO(preamble + sql), directory)
                restored = io.StringIO()
                mysql.fs2mysql(restored, directory)
                result = restored.getvalue()
                self.assertIn("CREATE DATABASE `mediawiki`;", result)
                self.assertIn("INSERT INTO `page` VALUES \n(17);", result)
                self.assertIn("CREATE DATABASE `mysql`;", result)
                self.assertIn("INSERT INTO `example` VALUES \n(23);", result)

    def executable(self, name, body):
        path = os.path.join(self.tmp, name)
        with open(path, 'w') as f:
            f.write('#!/bin/sh\n' + body + '\n')
        os.chmod(path, 0o755)

    def test_mysql_sql_roundtrip_preserves_non_ascii_bytes(self):
        source = (b'CREATE DATABASE `example`;\nUSE `example`;\n'
                  b'CREATE TABLE `items` (v text);\n'
                  b"INSERT INTO `items` VALUES ('caf\xc3\xa9\x80');\n")
        text = source.decode('utf-8', 'surrogateescape')
        mysql.mysql2fs(io.StringIO(text), self.tmp)
        output = io.StringIO()
        mysql.fs2mysql(output, self.tmp)
        self.assertIn(b'caf\xc3\xa9\x80', output.getvalue().encode('utf-8', 'surrogateescape'))

    def test_mysql_service_retries_and_raises_last_error(self):
        errors = [executil.ExecError('first', 1), executil.ExecError('second', 2)]
        with patch.object(mysql.MysqlService, 'is_running', return_value=False), \
             patch.object(mysql.executil, 'getoutput', side_effect=errors) as run:
            with self.assertRaises(executil.ExecError) as raised:
                mysql.MysqlService.start()
        self.assertIs(raised.exception, errors[-1])
        self.assertEqual(run.call_count, 2)

    def test_mysql_database_init_matches_python2_print_spacing(self):
        dbdir = os.path.join(self.tmp, 'example')
        os.mkdir(dbdir)
        init = os.path.join(dbdir, 'init')
        for ending, expected in [('\n', '\n'), ('', ' '), (' ', '  '), ('\t', '\t'), ('\r', '\r')]:
            with open(init, 'w', newline='') as f:
                f.write('CREATE DATABASE `example`;' + ending)
            # Retained dumps have an LF; preserve the original byte spelling
            # when checking the other historic print cases as well.
            reader = mysql.MyFS_Reader(self.tmp)
            db = reader.Database(reader, 'example')
            db.sql_init = 'CREATE DATABASE `example`;' + ending
            result = io.StringIO()
            db.tofile(result)
            self.assertEqual(result.getvalue(), 'CREATE DATABASE `example`;' + expected + 'USE `example`;\n')

    def test_overlay_lists_keep_unicode_line_separator_characters(self):
        paths = ['/data/next\u0085name', '/data/next\u2028name', '/data/after']
        path = os.path.join(self.tmp, 'overlay')
        with open(path, 'wb') as f:
            f.write((paths[0] + '\r\n' + paths[1] + '\r' + paths[2] + '\n').encode('utf-8'))
        self.assertEqual(restore.Restore._get_fsdelta_olist(path), paths)
        seen = []
        def create_extras(self, extras, profile, conf):
            os.mkdir(extras.path)
            shutil.copy(path, extras.fsdelta_olist)
        def filter_deleted(values):
            seen.extend(values)
            return []
        profile = AttrDict(path=self.tmp, profile_id='test')
        overrides = AttrDict(fs=[], mydb=[], pgdb=[])
        with patch.object(backup.Backup, '_create_extras', create_extras), \
             patch.object(backup, '_fpaths', return_value=[]), \
             patch.object(backup, '_filter_deleted', side_effect=filter_deleted), \
             patch('sys.stdout', new_callable=io.StringIO):
            backup.Backup(profile, overrides, skip_packages=True, skip_database=True,
                          verbose=True, extras_root=self.tmp)
        self.assertEqual(seen, paths)

    def test_mysql_dump_producer_failure_after_output(self):
        self.executable('mysqldump', "printf 'CREATE DATABASE `example`;\\n'; exit 7")
        stream = mysql.mysqldump()
        self.assertIn('CREATE DATABASE', next(iter(stream)))
        with self.assertRaisesRegex(mysql.Error, r'mysqldump error \(7\)'):
            stream.close()

    def test_mysql_restore_consumer_failure(self):
        self.executable('mysql', 'cat >/dev/null; exit 9')
        stream = mysql.mysql()
        stream.write('SELECT 1;\n')
        with self.assertRaisesRegex(mysql.Error, r'mysql error \(9\)'):
            stream.close()

    def test_postgresql_restore_middle_stage_failure(self):
        dump = os.path.join(self.tmp, 'dump')
        os.mkdir(dump)
        with open(os.path.join(dump, 'manifest.txt'), 'w') as f:
            f.write('toc.dat\n')
        with open(os.path.join(dump, 'toc.dat'), 'w') as f:
            f.write('fixture')
        self.executable('pg_restore', 'cat >/dev/null; exit 8')
        original = pgsql.su
        pgsql.su = lambda command: 'cat >/dev/null' if command.startswith('cd ') else 'true'
        try:
            with self.assertRaises(executil.ExecError) as e:
                pgsql.restoredb(dump, 'example')
            self.assertEqual(e.exception.exitcode, 8)
        finally:
            pgsql.su = original

    def test_strict_postgresql_requests_pg_restore_exit_on_error(self):
        dump = os.path.join(self.tmp, 'strict-command')
        os.mkdir(dump)
        with open(os.path.join(dump, 'manifest.txt'), 'w') as f:
            f.write('toc.dat\n')
        calls = []
        with patch.object(pgsql, 'getoutput', return_value=''), \
             patch.object(pgsql, 'system', side_effect=lambda *args: calls.append(args)), \
             patch.object(pgsql, 'su', side_effect=lambda command: command):
            pgsql.restoredb(dump, 'example', strict=True)
            self.assertIn('--exit-on-error', calls[-1][-1])
            self.assertIn('ON_ERROR_STOP=1', calls[-1][-1])
            pgsql.restoredb(dump, 'example')
            self.assertNotIn('--exit-on-error', calls[-1][-1])
            self.assertNotIn('ON_ERROR_STOP=1', calls[-1][-1])

    def test_strict_postgresql_consumer_stops_on_sql_error(self):
        dump = os.path.join(self.tmp, 'strict-dump')
        os.mkdir(dump)
        with open(os.path.join(dump, 'manifest.txt'), 'w') as f:
            f.write('toc.dat\n')
        with open(os.path.join(dump, 'toc.dat'), 'w') as f:
            f.write('fixture')
        self.executable('pg_restore', 'cat >/dev/null; printf "bad SQL\n"')
        commands = []
        def fake_su(command):
            commands.append(command)
            if command.startswith('cd '):
                return 'cat >/dev/null; exit 11' if 'ON_ERROR_STOP=1' in command else 'cat >/dev/null'
            return 'true'
        with patch.object(pgsql, 'su', side_effect=fake_su):
            with self.assertRaises(executil.ExecError):
                pgsql.restoredb(dump, 'example', strict=True)
            self.assertIn('cd $HOME; psql -v ON_ERROR_STOP=1', commands)
            commands.clear()
            pgsql.restoredb(dump, 'example')
            self.assertIn('cd $HOME; psql', commands)

    def test_strict_postgresql_failure_propagates_and_legacy_skips(self):
        runner = restore.Restore.__new__(restore.Restore)
        runner.extras = AttrDict(myfs=os.path.join(self.tmp, 'missing-mysql'),
                                 pgfs=os.path.join(self.tmp, 'pgfs'))
        os.mkdir(runner.extras.pgfs)
        runner.rollback = None
        runner.simulate = False
        runner.limits = AttrDict(pgdb=[], mydb=[])
        with patch.object(pgsql, 'restore', side_effect=pgsql.Error('fixture failure')), \
             patch('sys.stdout', new_callable=io.StringIO):
            runner.database()
            with self.assertRaises(pgsql.Error):
                runner.database(strict_postgresql=True)

    def test_command_loading_uses_explicit_directory(self):
        commands = os.path.join(self.tmp, 'commands')
        os.mkdir(commands)
        with open(os.path.join(commands, 'cmd_example.py'), 'w') as f:
            f.write('origin = "known"\n')
        with open(os.path.join(self.tmp, 'cmd_example.py'), 'w') as f:
            f.write('origin = "wrong"\n')
        old_cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            self.assertEqual(cliwrapper._Commands([commands])['example'].origin, 'known')
        finally:
            os.chdir(old_cwd)

    def test_changes_roundtrip_undecodable_filesystem_name(self):
        path = '/fixture/' + os.fsdecode(b'bad-\x80')
        output = os.path.join(self.tmp, 'changes')
        Changes([Change.Deleted(path)]).tofile(output)
        self.assertEqual(Changes.fromfile(output)[0].path, path)

    def test_changes_use_legacy_octal_format(self):
        for mode, expected in [(0, '0'), (0o755, '0755'),
                               (0o104755, '0104755')]:
            change = Change.Stat('/fixture', 1, 2, mode)
            self.assertEqual(str(change), 's\t/fixture\t1\t2\t' + expected)
            self.assertEqual(Change.parse(str(change)).mode, mode)
            self.assertEqual(str(Changes.Action(os.chmod, '/fixture', mode)),
                             'chmod %s /fixture' % expected)

    def test_changes_preserve_nbsp_and_embedded_carriage_return(self):
        paths = ['/fixture/name\u00a0', '/fixture/carriage\rreturn']
        output = os.path.join(self.tmp, 'changes')
        Changes([Change.Deleted(path) for path in paths]).tofile(output)
        self.assertEqual([change.path for change in Changes.fromfile(output)], paths)


if __name__ == '__main__':
    unittest.main()
