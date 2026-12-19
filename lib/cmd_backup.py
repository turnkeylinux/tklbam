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
Backup the current system

Arguments:
    <override> := -?( /path/to/include/or/exclude | mysql:database[/table] | pgsql:database[/table] )

    Default overrides read from $CONF_OVERRIDES

Options:
    --dump=path/to/extract/        Dump a raw backup extract to path
                                   Tip: tklbam-restore path/to/raw/extract/

    --raw-upload=PATH              Use Duplicity to upload raw path contents to --address

    --address=TARGET_URL           custom backup target URL
                                   default: S3 storage bucket automatically configured via Hub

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

    --resume                       Resume aborted backup session
    --disable-resume               Disable implicit --resume when rerunning an aborted backup

    --simulate                     Do a dry run simulation of the backup.

    --scheduled                    Request authorization for a Hub-managed daily backup

    -q --quiet                     Be less verbose (only print summary backup statistics)
    --logfile=PATH                 Path of file to log verbosely to
                                   default: $LOGFILE

    --debug                        Run $$SHELL before Duplicity

Configurable options:

    --volsize MB                   Size of backup volume in MBs
                                   default: $CONF_VOLSIZE

    --s3-parallel-uploads=N        Number of parallel volume chunk uploads
                                   default: $CONF_S3_PARALLEL_UPLOADS

    --full-backup FREQUENCY        Time frequency of full backup
                                   default: $CONF_FULL_BACKUP

                                   format := now | <int>[mhDWM]

                                     e.g.,
                                     now - always do a full backup

                                     60m - 60 minutes
                                     12h - 12 hours
                                     3D - three days
                                     2W - two weeks
                                     1M - one month

    --skip-files                   Don't backup filesystem
    --skip-database                Don't backup databases
    --skip-packages                Don't backup new packages

    --force-profile=PROFILE_ID     Force backup profile (e.g., "core")
                                   default: cat /etc/turnkey_version

Resolution order for configurable options:

  1) command line (highest precedence)
  2) configuration file ($CONF_PATH)
  3) built-in default (lowest precedence)

Exit status:
    12                             Hub backup plan record limit reached

Configuration file format ($CONF_PATH):

  <option-name> <value>

Examples:

    # Full system-level backup
    tklbam-backup

    # Same result as above but in two steps: first dump to a directory, then upload it
    tklbam-backup --dump=/tmp/mybackup
    tklbam-backup --raw-upload=/tmp/mybackup

    # Backup Duplicity archives to a custom address on the local filesystem
    tklbam-backup --address=file:///mnt/backups/mybackup
    tklbam-escrow this-keyfile-needed-to-restore-mybackup.escrow

    # Simulate a backup that excludes the mysql customers DB and the 'emails' table in the webapp DB
    # Tip: usually you'd want to configure excludes in /etc/tklbam/overrides
    tklbam-backup --simulate -- -/srv -mysql:customers -mysql:webapp/emails

    # Create separate backups with unique backup ids containing the previously excluded items
    # Tip: use tklbam-status after tklbam-backup to determine the Hub backup ID
    export TKLBAM_REGISTRY=/var/lib/tklbam.customers-and-webapp-emails
    tklbam-backup --skip-files --skip-packages -- mysql:customers mysql:webapp/emails

    export TKLBAM_REGISTRY=/var/lib/tklbam.raw-srv
    tklbam-backup --raw-upload=/srv

"""
import os
import json
import sys
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _init_sys_path

import os
from os.path import *

import sys
import getopt
import hashlib

import re
import signal
import time
import shutil
import tempfile

from string import Template

from pylib.pidlock import PidLock

import hub
import backup
import py2_duplicity as duplicity

import hooks
from registry import registry, update_profile, hub_backups
from conf import Conf

from version import detect_profile_id
from pylib.stdtrap import UnitedStdTrap

from utils import is_writeable, fmt_title, fmt_timestamp, path_global_or_local

import traceback

PATH_LOGFILE = path_global_or_local("/var/log/tklbam-backup", registry.path.backup_log)
PATH_PIDLOCK = path_global_or_local("/var/run/tklbam-backup.pid", registry.path.backup_pid)

def usage(e=None):
    from pydoc import pager

    output = ""

    if e:
        output = "error: " + str(e) + "\n"

    output = output + "Usage: %s [ -options ] [ override ... ]" % sys.argv[0] + "\n"
    tpl = Template(__doc__.strip())
    conf = Conf()
    output = output + tpl.substitute(CONF_PATH=conf.paths.conf,
                                    CONF_OVERRIDES=conf.paths.overrides,
                                    CONF_VOLSIZE=conf.volsize,
                                    CONF_FULL_BACKUP=conf.full_backup,
                                    CONF_S3_PARALLEL_UPLOADS=conf.s3_parallel_uploads,
                                    LOGFILE=PATH_LOGFILE)
    pager(output)
    sys.exit(1)

def warn(e):
    print("warning: " + str(e), file=sys.stderr)

def interrupt_backup(signum, frame):
    raise SystemExit(128 + signum)

def fatal(e):
    print("error: " + str(e), file=sys.stderr)
    sys.exit(1)

PLAN_LIMIT_EXIT = 12

def report_plan_limit(e):
    if e.name != "BackupRecord.PlanLimitExceeded":
        raise e
    print(("Your free Hub plan's backup is already in use. "
                          "Upgrade to back up more servers:\n"
                          "https://hub.turnkeylinux.org/billing/\n\n"
                          "After upgrading, run tklbam-backup again."), file=sys.stderr)
    sys.exit(PLAN_LIMIT_EXIT)

def create_backup_record(hb, key, profile_id, server_id):
    try:
        return hb.new_backup_record(key, profile_id, server_id)
    except hub.APIError as e:
        report_plan_limit(e)

def check_profile_eligibility(selected):
    selected = selected or (registry.profile.profile_id if registry.profile else detect_profile_id())
    try:
        selected = registry._resolve_profile_id(selected)
    except registry.InvalidProfilePath as e:
        fatal(e)
    if selected == registry.EMPTY_PROFILE or os.path.isdir(selected):
        return
    if registry.profile and registry.profile.profile_id == selected:
        return
    try:
        hub_backups().check_profile_eligibility(registry.hbr)
    except hub.APIError as e:
        if e.name == "BackupRecord.PlanLimitExceeded":
            report_plan_limit(e)
        fatal("Could not check backup profile eligibility: %s" % e)
    except hub.Error as e:
        fatal("Could not check backup profile eligibility: %s" % e)

def prepare_backup_profile(conf, command_profile=None, consume_pending=True):
    pending = registry.pending_profile
    selected = command_profile or pending or conf.force_profile
    check_profile_eligibility(selected)
    update_profile(selected)
    conf.force_profile = selected
    if consume_pending and pending and registry.pending_profile == pending:
        registry.pending_profile = None

from pylib.conffile import ConfFile

class ServerConf(ConfFile):
    CONF_FILE="/var/lib/hubclient/server.conf"

def get_server_id():
    try:
        return ServerConf()['serverid']
    except KeyError:
        return None

def manual_credentials(hb):
    try:
        credentials = hb.get_credentials()
    except hub.Error as e:
        # The legacy DevPay credential may remain usable when the Hub is down.
        cached = registry.credentials
        if isinstance(e, hub.NotSubscribed) or not cached or cached.type == 'iamrole':
            fatal(e)

        warn("using cached backup credentials: " + e.description)
        return cached
    registry.credentials = credentials
    return credentials

def main():
    try:
        opts, args = getopt.gnu_getopt(sys.argv[1:], 'qh',
                                       ['help',
                                        'dump=',
                                        'raw-upload=',
                                        'skip-files', 'skip-database', 'skip-packages',
                                        'debug',
                                        'resume', 'disable-resume',
                                        'logfile=',
                                        'simulate', 'quiet', 'scheduled',
                                        'force-profile=', 'secretfile=', 'address=',
                                        'volsize=', 's3-parallel-uploads=', 'full-backup='])
    except getopt.GetoptError as e:
        usage(e)

    options = set(opt for opt, val in opts)
    opt_scheduled = '--scheduled' in options
    if opt_scheduled and options.intersection(('--address', '--dump', '--simulate', '--resume')):
        fatal("--scheduled requires a Hub-managed backup without an explicit resume")

    raw_upload_path = None
    dump_path = None

    opt_verbose = True
    opt_simulate = False
    opt_debug = False
    opt_resume = None
    opt_disable_resume = False
    opt_logfile = PATH_LOGFILE
    opt_profile = None

    conf = Conf()
    conf.secretfile = registry.path.secret

    for opt, val in opts:
        if opt == '--dump':
            dump_path = val

            if exists(dump_path):
                if not isdir(dump_path):
                    fatal("--dump=%s is not a directory" % dump_path)

                if os.listdir(dump_path) != []:
                    fatal("--dump=%s is not an empty directory" % dump_path)

            else:
                os.makedirs(dump_path)

            opt_disable_resume = True

        elif opt == '--raw-upload':
            if not isdir(val):
                fatal("%s=%s is not a directory" % (opt, val))

            raw_upload_path = val

        elif opt == '--simulate':
            opt_simulate = True

        elif opt == '--resume':
            opt_resume = True

        elif opt == '--disable-resume':
            opt_disable_resume = True

        elif opt == '--force-profile':
            conf.force_profile = val
            opt_profile = val

        elif opt in ('-q', '--quiet'):
            opt_verbose = False

        elif opt == '--secretfile':
            if not exists(val):
                usage("secretfile %s does not exist" % repr(val))
            conf.secretfile = val

        elif opt == '--address':
            conf.address = val

        elif opt == '--volsize':
            conf.volsize = val

        elif opt == '--s3-parallel-uploads':
            conf.s3_parallel_uploads = val

        elif opt == '--full-backup':
            conf.full_backup = val

        elif opt == '--logfile':
            if not is_writeable(val):
                fatal("logfile '%s' is not writeable" % val)
            opt_logfile = val

        elif opt == '--debug':
            opt_debug = True

        elif opt == '--skip-files':
            conf.backup_skip_files = True

        elif opt == '--skip-database':
            conf.backup_skip_database = True

        elif opt == '--skip-packages':
            conf.backup_skip_packages = True

        elif opt in ('-h', '--help'):
            usage()

    if dump_path:
        for opt, val in opts:
            if opt[2:] in ('simulate', 'raw-upload', 'volsize', 's3-parallel-uploads', 'full-backup', 'address', 'resume', 'disable-resume', 'raw-upload'):
                fatal("%s incompatible with --dump=%s" % (opt, dump_path))

    conf.overrides += args

    if opt_resume:
        # explicit resume
        if opt_simulate:
            fatal("--resume and --simulate incompatible: you can only resume real backups")

        if opt_disable_resume:
            fatal("--resume and --disable-resume incompatible")

        if registry.backup_resume_conf is None:
            fatal("no previous backup session to resume from")

    if opt_simulate and registry.backup_resume_conf and not opt_disable_resume:
        fatal("--simulate will destroy your aborted backup session. To force use --disable-resume")


    lock = PidLock(PATH_PIDLOCK, nonblock=True)
    try:
        lock.lock()
    except lock.Locked:
        fatal("a previous backup is still in progress")

    if conf.s3_parallel_uploads > 1 and conf.s3_parallel_uploads > (conf.volsize / 5):
        warn("s3-parallel-uploads > volsize / 5 (minimum upload chunk is 5MB)")

    credentials = None
    record = None
    def check_schedule():
        if opt_scheduled:
            try:
                connection.verify_scheduled(registry, hb.subkey)
            except hub.Error as e:
                fatal(e)

    if opt_scheduled:
        import connection
        try:
            hb, credentials = connection.authorize_scheduled(registry)
            os.environ['TKLBAM_SCHEDULED_TOKEN_SHA256'] = hashlib.sha256(hb.subkey.encode("utf-8", "surrogateescape")).hexdigest()
        except hub.ScheduleDisabled:
            return
        except hub.Error as e:
            fatal(e)
    elif not opt_simulate and not conf.address and not dump_path and (not registry.sub_apikey or not registry.secret):
        import cmd_init
        arguments = sys.argv
        try:
            sys.argv = ["tklbam-init"]
            if conf.force_profile:
                sys.argv.append("--force-profile=" + conf.force_profile)
            cmd_init.main()
        finally:
            sys.argv = arguments

    if not raw_upload_path:
        try:
            if opt_resume:
                saved_profile = registry.backup_resume_conf.get('force_profile')
                check_profile_eligibility(saved_profile)
                update_profile(saved_profile)
            else:
                prepare_backup_profile(conf, opt_profile, consume_pending=not opt_simulate)
        except hub.Backups.NotInitialized as e:
            fatal("A backup profile is required. Connect to the Hub or use --force-profile=empty or a custom profile.")

    if not opt_simulate and not conf.address and not dump_path:
        if opt_scheduled:
            check_schedule()
        else:
            try:
                hb = hub_backups()
            except hub.Backups.NotInitialized as e:
                fatal(str(e) + "\n" +
                      "tip: you can still use tklbam-backup with --dump or --address")
            credentials = manual_credentials(hb)

        device_scoped = getattr(hb, "subkey", "").startswith("tklbam2.")
        saved_record = registry.hbr
        record = saved_record
        if saved_record:
            try:
                record = hb.get_backup_record(saved_record.backup_id)
            except hub.InvalidBackupError:
                record = None
            except hub.Error as e:
                # Device-scoped grants must confirm that the saved destination
                # belongs to the current account.
                if device_scoped:
                    fatal(e)
                warn("using cached backup record: " + str(e))
            else:
                check_schedule()
                old_id = getattr(saved_record, 'record_id', None)
                new_id = getattr(record, 'record_id', None)
                address_changed = record.address != saved_record.address
                # Older scoped records have only an account-local backup ID and
                # the saved storage address to establish their identity.
                if old_id is not None and new_id is not None:
                    same_record = str(old_id) == str(new_id)
                else:
                    same_record = not (device_scoped and address_changed)

                if not same_record:
                    record = None
                else:
                    registry.hbr = record
                    if address_changed:
                        resume = registry.backup_resume_conf
                        if resume and resume.address != record.address:
                            registry.backup_resume_conf = None

        if opt_resume:
            resume = registry.backup_resume_conf
            if not record or not resume or resume.address != record.address:
                fatal("The interrupted backup belongs to a different storage destination. Start a new backup.")

        if not record:
            record_args = (registry.key, detect_profile_id(), get_server_id())
            check_schedule()
            if saved_record:
                warn("The saved backup record is unavailable for this destination. Creating a new backup record.")
                registry.hbr = None
                registry.backup_resume_conf = None
            record = create_backup_record(hb, *record_args)
            check_schedule()
            registry.hbr = record

        conf.address = record.address

    if opt_resume:
        conf = registry.backup_resume_conf
    else:
        # implicit resume
        if not opt_simulate and not opt_disable_resume and registry.backup_resume_conf == conf:
            print("Implicit --resume: Detected a rerun of an aborted backup session")
            print("                   You can disable this with the --disable-resume option")
            print()
            time.sleep(5)

            opt_resume = True

    if not opt_simulate:
        registry.backup_resume_conf = conf

    target = None
    simulate_path = None
    if opt_simulate and not conf.address:
        simulate_path = tempfile.mkdtemp(prefix='tklbam-simulate-')
        target = duplicity.Target('file://' + simulate_path, None, '')
        print("Simulating a full backup with temporary local storage.")
    elif not dump_path:
        with open(conf.secretfile) as fob:
            secret = fob.readline().strip()
        target = duplicity.Target(conf.address, credentials, secret)

    with open(opt_logfile, "a") as log_fh:
        if not (opt_simulate or opt_debug or dump_path):

            print(file=log_fh)
            print("\n" + fmt_timestamp(), file=log_fh)

            log_fh.flush()

            trap = UnitedStdTrap(usepty=True, transparent=opt_verbose, tee=log_fh)

        else:
            trap = None

        def backup_inprogress(value):
            if record:
                try:
                    hb.set_backup_inprogress(record.backup_id, value)
                except hb.Error as e:
                    warn("could not mark the Hub backup %s: %s" % (
                        "in progress" if value else "idle", e))

        started = False
        archive_uploaded = False
        signal_handlers = {}
        profile_lock = None
        capabilities = {}
        hook_started = False
        try:
            if record:
                for signum in (signal.SIGTERM, signal.SIGHUP):
                    previous = signal.getsignal(signum)
                    if previous != signal.SIG_IGN:
                        signal_handlers[signum] = previous
                        signal.signal(signum, interrupt_backup)
            check_schedule()
            started = True
            backup_inprogress(True)

            def _print(s):
                if s == "\n":
                    print()
                else:
                    print("# " + str(s))

            if raw_upload_path:
                print(fmt_title("Executing Duplicity to backup %s to %s" % (raw_upload_path, target.address)))

                _print("export PASSPHRASE=$(cat %s)" % conf.secretfile)
                uploader = duplicity.Uploader(True,
                                              conf.volsize,
                                              conf.full_backup,
                                              conf.s3_parallel_uploads)
                check_schedule()
                uploader(raw_upload_path, target, force_cleanup=not opt_resume, dry_run=opt_simulate, debug=opt_debug,
                         log=_print)
                archive_uploaded = True

            else:
                capabilities = hooks.backup.profile_capabilities()
                profile_lock = hooks.backup.acquire_operation_lock(capabilities)
                if capabilities:
                    os.environ['TKLBAM_BACKUP_CAPABILITIES'] = json.dumps(capabilities)
                    os.environ['TKLBAM_BACKUP_CONTEXT'] = json.dumps({
                        'version': 1, 'skip_files': bool(conf.backup_skip_files),
                        'skip_database': bool(conf.backup_skip_database),
                        'skip_packages': bool(conf.backup_skip_packages),
                        'simulate': bool(opt_simulate), 'resume': bool(opt_resume),
                        'overrides': list(conf.overrides),
                    })
                hook_started = True
                hooks.backup.pre()
                extras_root = dump_path if dump_path else "/"
                if opt_simulate and registry.backup_resume_conf:
                    extras_root = tempfile.mkdtemp(prefix='tklbam-simulate-extract-')
                database_options = {}
                if capabilities.get("native_postgresql"):
                    database_options["native_postgresql"] = True
                b = backup.Backup(registry.profile,
                                  conf.overrides,
                                  conf.backup_skip_files, conf.backup_skip_packages, conf.backup_skip_database,
                                  opt_resume, True, extras_root,
                                  **database_options)

                hooks.backup.inspect(b.extras_paths.path)

                if dump_path:
                    b.dump(dump_path)
                else:
                    print("\n" + fmt_title("Executing Duplicity to backup system changes to encrypted, incremental archives"))
                    _print("export PASSPHRASE=$(cat %s)" % conf.secretfile)

                    uploader = duplicity.Uploader(True,
                                                  conf.volsize,
                                                  conf.full_backup,
                                                  conf.s3_parallel_uploads,
                                                  includes=[ b.extras_paths.path ],
                                                  include_filelist=b.extras_paths.fsdelta_olist
                                                                   if exists(b.extras_paths.fsdelta_olist)
                                                                   else None,
                                                  excludes=[ '**' ])

                    check_schedule()
                    uploader('/', target, force_cleanup=not b.resume, dry_run=opt_simulate, debug=opt_debug,
                             log=_print)
                    archive_uploaded = True

                hooks.backup.post()

                if opt_simulate:
                    print("Completed --simulate: Leaving %s intact so you can manually inspect it" % b.extras_paths.path)
                else:
                    if not dump_path:
                        shutil.rmtree(b.extras_paths.path)

        except:
            if hook_started and capabilities.get("failure_hook", False):
                try:
                    hooks.backup.failure()
                except Exception as error:
                    print("backup failure hook failed: %s" % error, file=sys.stderr)
            if trap:
                print(file=log_fh)
                traceback.print_exc(file=log_fh)

            raise

        finally:
            try:
                if started:
                    backup_inprogress(False)
                if archive_uploaded and record:
                    try:
                        hb.updated_backup(conf.address)
                    except hb.Error as e:
                        warn("archive uploaded, but the Hub could not refresh the backup: %s" % e)
            finally:
                for signum, previous in signal_handlers.items():
                    signal.signal(signum, previous)
                if profile_lock is not None:
                    os.close(profile_lock)
                if simulate_path:
                    shutil.rmtree(simulate_path)
                if trap:
                    sys.stdout.flush()
                    sys.stderr.flush()
                    trap.close()

    if not opt_verbose and trap:
        # print only the summary
        output = trap.std.read()
        m = re.search(r'(^---+\[ Backup Statistics \]---+.*)', output, re.M | re.S)
        if m:
            stats = m.group(1)
            print(stats.strip())

    check_schedule()
    if not opt_simulate:
        registry.backup_resume_conf = None

    if not opt_simulate:
        print("\nTIP: test your backups with a trial restore BEFORE something bad happens.")

if __name__=="__main__":
    main()
