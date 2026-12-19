#!/usr/bin/python3 -I
#
# Copyright (c) 2010-2013 Liraz Siri <liraz@turnkeylinux.org>
#
# This file is part of TKLBAM (TurnKey GNU/Linux BAckup and Migration).
#
# TKLBAM is open source software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License as
# published by the Free Software Foundation; either version 3 of
# the License, or (at your option) any later version.
#
"""
Restore a backup

Arguments:

    <hub-backup> := backup-id || unique label pattern || path/to/backup/extract

Options / General:

    --raw-download=PATH               Use Duplicity to download raw backup extract
                                      without performing a system restore

Options / Duplicity:

    --time=TIME                       Time to restore Duplicity backup archive from

      TIME := YYYY-MM-DD | YYYY-MM-DDThh:mm:ss | <int>[mhDWMY]

              2010-08-06 - 2010, August 6th, 00:00

              2010-08-07T14:00 - 2010, August 7th 14:00 UTC

              6m - 6 minutes
              5h - 5 hours
              4D - 4 days ago
              3W - 3 weeks ago
              2M - 2 months ago
              1Y - 1 year ago

    --keyfile=KEYFILE                 Path to tklbam-escrow created keyfile
                                      default: automatically retrieved from the Hub

    --address=TARGET_URL              custom backup target URL (needs --keyfile)
                                      default: S3 storage bucket automatically provided by Hub

      Supported storage backends and their URL formats:

          file:///some_dir
          rsync://user[:password]@other.host[:port]//absolute_path
          rsync://user[:password]@other.host[:port]/relative_path
          rsync://user[:password]@other.host[:port]::/module/some_dir
          s3://other.host/bucket_name[/prefix]
          s3+http://bucket_name[/prefix]
          ftp://user[:password]@other.host[:port]/some_dir
          ftps://user[:password]@other.host[:port]/some_dir
          hsi://user[:password]@other.host[:port]/some_dir
          imap://user[:password]@other.host[:port]/some_dir
          scp://user[:password]@other.host[:port]/some_dir
          ssh://user[:password]@other.host[:port]/some_dir
          tahoe://alias/directory
          webdav://user[:password]@other.host/some_dir
          webdavs://user[:password]@other.host/some_dir
          gdocs://user[:password]@other.host/some_dir

Options / System restore:

    --simulate                        Do a dry run simulation of the system restore

    --limits="LIMIT-1 .. LIMIT-N"     Restore filesystem or database limitations

      LIMIT := -?( /path/to/include/or/exclude | mysql:database[/table] | pgsql:database[/table] )

    --skip-files                      Don't restore filesystem
    --skip-database                   Don't restore databases
    --skip-packages                   Don't restore new packages

    --logfile=PATH                    Path to log file
                                      default: /var/log/tklbam-restore

    --no-rollback                     Disable rollback
    --silent                          Disable feedback


    --noninteractive                  Disable interactive user prompts
    --force                           Disable sanity checking

    --debug                           Run interactive shell before Duplicity and before system restore

Options / Configurable (see resolution order below):

    --restore-cache-size=SIZE         The maximum size of the download cache
                                      default: $CONF_RESTORE_CACHE_SIZE

    --restore-cache-dir=PATH          The path to the download cache directory
                                      default: $CONF_RESTORE_CACHE_DIR

Resolution order for configurable options:

  1) command line (highest precedence)
  2) configuration file ($CONF_PATH)
  3) built-in default (lowest precedence)

Configuration file format ($CONF_PATH):

  <option-name> <value>

Examples:

    # Restore Hub backup id 1
    tklbam-restore 1

    # Same result as above but in two steps: first download the extract, then apply it
    tklbam-restore 1 --raw-download=/tmp/mybackup
    tklbam-restore /tmp/mybackup

    # Restore backup created with tklbam-backup --raw-upload=/srv
    tklbam-restore 2 --raw-download=/srv

    # Restore from Duplicity archives at a custom backup address on the local filesystem
    tklbam-restore --address=file:///mnt/backups/mybackup --keyfile=mybackup.escrow

    # Simulate restoring Hub backup id 1 while excluding changes to the /root path,
    # mysql 'customers' DB, and the 'emails' table in the 'webapps' DB
    tklbam-restore 1 --simulate --limits="-/root -mysql:customers -mysql:webapp/emails"

    # Simulate restoring only the /root files in Hub backup id 1
    tklbam-restore 1 --simulate --skip-database --skip-packages --limits="/root"

"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _init_sys_path

import atexit
import os
import sys
import getopt
import json

from string import Template
import re
import shlex

from os.path import *
from restore import Restore
from rollback import Rollback
import py2_duplicity as duplicity

from pylib.stdtrap import UnitedStdTrap
from pylib.temp import TempDir
from pylib import executil

import hub
import keypacket
import passphrase
import hooks

from registry import registry, update_profile, hub_backups

from version import TurnKeyVersion
from utils import is_writeable, fmt_timestamp, fmt_title, path_global_or_local

from conf import Conf

import backup
import traceback

PATH_LOGFILE = path_global_or_local("/var/log/tklbam-restore", registry.path.restore_log)

class Error(Exception):
    pass

class ExitCode:
    OK = 0
    INCOMPATIBLE = 10
    BADPASSPHRASE = 11

def do_compatibility_check(backup_profile_id, interactive=True):
    # unless both backup and restore are TurnKey skip compatibility check
    try:
        backup_codename = TurnKeyVersion.from_string(backup_profile_id).codename
    except TurnKeyVersion.Error:
        return

    turnkey_version = TurnKeyVersion.from_system()
    if not turnkey_version:
        return

    local_codename = turnkey_version.codename

    if local_codename == backup_codename:
        return

    def fmt(s):
        return s.upper().replace("-", " ")

    backup_codename = fmt(backup_codename)
    local_codename = fmt(local_codename)

    print("WARNING: INCOMPATIBLE APPLIANCE BACKUP")
    print("======================================")
    print()
    print("Restoring a %s backup to a %s appliance may create complications." % (backup_codename, local_codename))
    print("For best results try restoring instead to a fresh %s installation." % backup_codename)

    if not interactive:
        sys.exit(ExitCode.INCOMPATIBLE)

    print()
    print("(Use --force to suppress this check)")
    print()

    while True:
        answer = input("Do you want to continue? [yes/no] ")
        if answer:
            break

    if answer.lower() not in ('y', 'yes'):
        fatal("You didn't answer 'yes'. Aborting!")

def get_backup_record(arg):
    hb = hub_backups()
    if re.match(r'^\d+$', arg):
        backup_id = arg

        try:
            return hb.get_backup_record(backup_id)
        except hub.InvalidBackupError as e:
            raise Error('invalid backup id (%s)' % backup_id)

    # treat our argument as a pattern
    matches = [ hbr for hbr in hb.list_backups()
                if hbr.size > 0 and re.search(arg, hbr.label, re.IGNORECASE) ]

    if not matches:
        raise Error("'%s' doesn't match any backup labels" % arg)

    if len(matches) > 1:
        raise Error("'%s' matches more than one backup label" % arg)

    return matches[0]

def decrypt_key(key, interactive=True):
    try:
        return keypacket.parse(key, "")
    except keypacket.Error:
        pass

    while True:
        try:
            if interactive:
                p = passphrase.get_passphrase(confirm=False)
            else:
                print("Passphrase: ")
                p = sys.stdin.readline().strip(' \t\n\r\v\f')

            return keypacket.parse(key, p)

        except keypacket.Error:
            if not interactive:
                print("Incorrect passphrase", file=sys.stderr)
                sys.exit(ExitCode.BADPASSPHRASE)

            print("Incorrect passphrase, try again", file=sys.stderr)

def warn(e):
    print("warning: " + str(e), file=sys.stderr)

def fatal(e):
    print("error: " + str(e), file=sys.stderr)
    sys.exit(1)

def usage(e=None):
    from pydoc import pager

    output = ""

    if e:
        output = "error: " + str(e) + "\n"

    output = output + "Usage: %s [ -options ] <hub-backup>" % sys.argv[0] + "\n"
    output = output + "Usage: %s [ -options ] --address=<address> --keyfile=path/to/key.escrow" % sys.argv[0] + "\n"

    tpl = Template(__doc__.strip())
    conf = Conf()
    pager(output + tpl.substitute(CONF_PATH=conf.paths.conf,
                                    CONF_RESTORE_CACHE_SIZE=conf.restore_cache_size,
                                    CONF_RESTORE_CACHE_DIR=conf.restore_cache_dir)
    )

    sys.exit(1)

def main():
    backup_extract_path = None
    raw_download_path = None

    opt_simulate = False
    opt_force = False
    opt_time = None
    opt_limits = []
    opt_key = None
    opt_address = None
    opt_logfile = PATH_LOGFILE

    skip_files = False
    skip_database = False
    skip_packages = False
    no_rollback = False
    silent = False
    interactive = True

    opt_debug = False

    try:
        opts, args = getopt.gnu_getopt(sys.argv[1:], 'h',
                                       ['raw-download=',
                                        'help',
                                        'simulate',
                                        'limits=', 'address=', 'keyfile=',
                                        'logfile=',
                                        'restore-cache-size=', 'restore-cache-dir=',
                                        'force',
                                        'time=',
                                        'silent',
                                        'noninteractive',
                                        'debug',
                                        'skip-files', 'skip-database', 'skip-packages',
                                        'no-rollback'])
    except getopt.GetoptError as e:
        usage(e)

    conf = Conf()

    for opt, val in opts:
        if opt in ('-h', '--help'):
            usage()

        elif opt == '--raw-download':
            raw_download_path = val
            if exists(raw_download_path):
                if not isdir(raw_download_path):
                    fatal("%s=%s is not a directory" % (opt, val))

            else:
                os.mkdir(raw_download_path)

        elif opt == '--simulate':
            opt_simulate = True
        elif opt == '--limits':
            opt_limits += shlex.split(val)
        elif opt == '--keyfile':
            if not isfile(val):
                fatal("keyfile %s does not exist or is not a file" % repr(val))

            with open(val) as fob:
                opt_key = fob.read()
            try:
                keypacket.fingerprint(opt_key)
            except keypacket.Error:
                fatal("'%s' is not a valid keyfile created with tklbam-escrow" % val)

        elif opt == '--address':
            opt_address = val
        elif opt == '--time':
            opt_time = val
        elif opt == '--skip-files':
            skip_files = True
        elif opt == '--skip-database':
            skip_database = True
        elif opt == '--skip-packages':
            skip_packages = True
        elif opt == '--no-rollback':
            no_rollback = True
        elif opt == '--silent':
            silent = True
        elif opt == '--force':
            opt_force = True
        elif opt == '--logfile':
            if not is_writeable(val):
                fatal("logfile '%s' is not writeable" % val)
            opt_logfile = val

        elif opt == '--noninteractive':
            interactive = False

        elif opt == '--restore-cache-size':
            conf.restore_cache_size = val

        elif opt == '--restore-cache-dir':
            conf.restore_cache_dir = val

        elif opt == '--debug':
            opt_debug = True

    os.environ['TKLBAM_RESTORE_SIMULATE'] = 'yes' if opt_simulate else 'no'

    for opt, val in opts:
        for skip_opt in ('files', 'packages', 'database'):
            if opt != '--skip-' + skip_opt:
                continue

            os.environ['TKLBAM_RESTORE_SKIP_' + skip_opt.upper()] = 'yes'

    if raw_download_path:
        if not opt_force and os.listdir(raw_download_path) != []:
            fatal("--raw-download=%s is not an empty directory, use --force if that is ok" % raw_download_path)

    restore_cache_size = conf.restore_cache_size
    restore_cache_dir = conf.restore_cache_dir

    hbr = None
    credentials = None

    if args:
        if len(args) != 1:
            usage("incorrect number of arguments")

        arg = args[0]

        if isdir(join(arg, backup.ExtrasPaths.PATH)):
            backup_extract_path = arg
        else:
            try:
                try:
                    hbr = get_backup_record(arg)
                except hub.Backups.NotInitialized as e:
                    print("error: " + str(e), file=sys.stderr)
                    print("tip: you can still use tklbam-restore with --address or a backup extract", file=sys.stderr)

                    sys.exit(1)

                credentials = hub.Backups(registry.sub_apikey).get_credentials()
            except Error as e:
                fatal(e)

    else:
        if not opt_address:
            usage()

    if backup_extract_path:
        for opt, val in opts:
            if opt[2:] in ('time', 'keyfile', 'address', 'restore-cache-size', 'restore-cache-dir'):
                fatal("%s is incompatible with restoring from path %s" % (opt, backup_extract_path))

    else:
        if opt_address:
            if hbr:
                fatal("a manual --address is incompatible with a <backup-id>")

            if not opt_key:
                fatal("a manual --address needs a tklbam-escrow created --keyfile")

        address = hbr.address if hbr else opt_address

        if hbr:
            if not opt_force and not raw_download_path:
                do_compatibility_check(hbr.profile_id, interactive)

            if opt_key and \
               keypacket.fingerprint(hbr.key) != keypacket.fingerprint(opt_key):

                fatal("invalid escrow key for the selected backup")

        key = opt_key if opt_key else hbr.key
        secret = decrypt_key(key, interactive)

        target = duplicity.Target(address, credentials, secret)
        downloader = duplicity.Downloader(opt_time, restore_cache_size, restore_cache_dir)

        def _print(s):
            print(s)

        def get_backup_extract():
            print(fmt_title("Executing Duplicity to download %s to %s " % (address, raw_download_path)))
            downloader(raw_download_path, target, log=_print if not silent else None, debug=opt_debug, force=opt_force)
            return raw_download_path

        if raw_download_path:
            get_backup_extract()
            return
        else:
            raw_download_path = TempDir(prefix="tklbam-")
            os.chmod(raw_download_path, 0o700)

            # This holds the *decrypted* backup extract, so it must not outlive
            # the process. TempDir only removes itself from __del__, which is
            # not prompt under a non-refcounting GC (pypy), so a failed restore
            # could leave the whole decrypted backup sitting in /tmp. Register
            # the removal explicitly so it runs on every exit path, including
            # fatal() -> sys.exit() and an unhandled exception. remove() checks
            # for existence first, so the __del__ fallback stays harmless.
            _extract_dir = raw_download_path
            _extract_pid = os.getpid()

            def _remove_extract():
                # mirrors TempDir.__del__: only the process that created the
                # dir may remove it, so a forked child can never delete it
                if os.getpid() == _extract_pid:
                    _extract_dir.remove()

            atexit.register(_remove_extract)

    update_profile(conf.force_profile, strict=False)

    with open(opt_logfile, "a") as log_fh:
        if not (opt_simulate or opt_debug):
            log_fh.write("\n\n" + fmt_timestamp() + "\n")

            log_fh.flush()

            trap = UnitedStdTrap(usepty=True, transparent=(False if silent else True), tee=log_fh)
        else:
            trap = None

        capabilities = {}
        profile_lock = None
        hook_started = False
        try:
            capabilities = hooks.restore.restore_capabilities()
            profile_lock = hooks.restore.acquire_operation_lock(capabilities)
            if capabilities:
                os.environ['TKLBAM_RESTORE_CAPABILITIES'] = json.dumps(capabilities)
                os.environ['TKLBAM_RESTORE_CONTEXT'] = json.dumps({
                    'version': 1, 'skip_files': skip_files, 'skip_database': skip_database,
                    'skip_packages': skip_packages, 'simulate': opt_simulate,
                    'no_rollback': no_rollback, 'limits': opt_limits,
                })
            strict_postgresql = capabilities.get("strict_postgresql", False)
            hook_started = True
            hooks.restore.pre()

            if not backup_extract_path:
                backup_extract_path = get_backup_extract()

            extras_paths = backup.ExtrasPaths(backup_extract_path)

            if not isdir(extras_paths.path):
                fatal("missing %s directory - this doesn't look like a system backup" % extras_paths.path)

            os.environ['TKLBAM_BACKUP_EXTRACT_PATH'] = backup_extract_path

            if not silent:
                print(fmt_title("Restoring system from backup extract at " + backup_extract_path))

            if capabilities.get('preflight_hook', False):
                hooks.restore.preflight(extras_paths.path)

            if no_rollback and not opt_simulate and (capabilities.get('rollback_participant') or
                    lexists(join(Rollback.PATH, 'participant')) or lexists(Rollback.PATH + '.previous')):
                raise ValueError('Participant recovery requires rollback protection')

            # An opted-in simulation must not replace the existing rollback state.
            restore_options = dict(limits=opt_limits,
                                   rollback=not (no_rollback or (opt_simulate and capabilities)),
                                   simulate=opt_simulate)
            protected = list(capabilities.get('protected_paths', ()))
            if capabilities.get('rollback_participant'):
                protected.extend((Rollback.PATH, Rollback.PATH + '.previous', hooks.Hooks.PROFILE_KEYRING))
                restore_options['preserve_previous'] = True
            if protected:
                restore_options['protected_paths'] = protected
            if capabilities.get('native_postgresql'):
                restore_options['native_postgresql'] = True
            restore = Restore(backup_extract_path, **restore_options)

            if capabilities.get('rollback_participant') and not opt_simulate:
                hooks.restore.register_participant(restore.rollback, capabilities)

            if restore.conf:
                os.environ['TKLBAM_RESTORE_PROFILE_ID'] = restore.conf.profile_id
            hooks.restore.inspect(restore.extras.path)

            if opt_debug:
                print("""\
      The --debug option has (again) dropped you into an interactive shell so that
      you can explore the state of the system just before restore. The current
      working directory contains the backup extract.

      To exit from the shell and continue the restore run "exit 0".
      To exit from the shell and abort the restore run "exit 1".
    """)
                os.chdir(backup_extract_path)
                executil.system(os.environ.get("SHELL", "/bin/bash"))
                os.chdir('/')

            if not skip_packages:
                restore.packages()

            if not skip_files:
                restore.files()

            if not skip_database:
                if strict_postgresql:
                    restore.database(strict_postgresql=True)
                else:
                    restore.database()

            print()
            hooks.restore.post()
            if restore.rollback:
                restore.rollback.commit_restore()

        except:
            if hook_started and capabilities.get("failure_hook", False):
                try:
                    hooks.restore.failure()
                except Exception as error:
                    print("restore failure hook failed: %s" % error, file=sys.stderr)
            if trap:
                log_fh.write("\n")
                traceback.print_exc(file=log_fh)

            raise

        finally:
            if profile_lock is not None:
                os.close(profile_lock)
            if trap:
                sys.stdout.flush()
                sys.stderr.flush()

                trap.close()

    if not silent:
        print("We're done. You may want to reboot now to reload all service configurations.")

if __name__=="__main__":
    main()
