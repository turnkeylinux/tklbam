#!/usr/bin/python3 -I
#
# Copyright (c) 2010-2012 Liraz Siri <liraz@turnkeylinux.org>
#
# This file is part of TKLBAM (TurnKey GNU/Linux BAckup and Migration).
#
# TKLBAM is open source software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License as
# published by the Free Software Foundation; either version 3 of
# the License, or (at your option) any later version.
#
"""
Print a helpful status message

Options:

    --short     The short version.
    --prepare   Check and prepare Hub backups. Print the readiness decision as JSON.
    --with-hub-status   With --prepare, include the Hub service status in the JSON result.

The preparation result uses exit code 13 when an existing account-wide
connection needs review. Existing credentials and backup history are preserved.

Exitcode:

    0           OK
    10          NO BACKUP
    11          NO APIKEY

"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _init_sys_path

import sys
import getopt
import json
from contextlib import contextmanager
from hashlib import sha256
import re
import subprocess

import connection
import hub

from registry import registry

class Status:
    OK = 0
    NO_BACKUP = 10
    NO_APIKEY = 11

    @classmethod
    def get(cls):

        if not registry.sub_apikey:
            return cls.NO_APIKEY

        elif not registry.hbr:
            return cls.NO_BACKUP

        else:
            return cls.OK

HUB_HELPER = "/usr/bin/turnkey-hub"
LEGACY_CONNECTION = 13


def helper(*args, identity=None, timeout=6):
    result = subprocess.run([HUB_HELPER, *args], input=json.dumps(identity), text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=True)
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError("Invalid Hub response")
    return value


def linked_device():
    value = helper("status", "--local", "--read-only", "--json", timeout=2)
    device = value.get("device_id")
    if (value.get("connection_status") != "linked" or not isinstance(device, str)
            or not re.fullmatch(r"[0-9a-f]{32}", device)):
        raise hub.Error("The server's current Hub connection is unavailable.")
    return device


def account_review(*, legacy=False):
    return {"status": "action_required", "plan": "unknown", "existing_backup": False,
            "issues": [{"code": "account_review",
                        "action_url": "/backups/" if legacy else "/account/connections/"}]}


def prepare(hub_status=None):
    """Keep retries safe without replacing an existing connection or destination."""
    from cmd_init import initialize_key

    unavailable = {"status": "unavailable", "plan": "unknown", "existing_backup": False, "issues": []}
    if os.geteuid() != 0:
        return unavailable, 0
    try:
        with connection.initialization_lock(registry):
            saved = registry.sub_apikey
            scoped = connection.BACKUP_TOKEN.fullmatch(saved) if saved else None
            if saved and not scoped:
                return account_review(legacy=True), LEGACY_CONNECTION
            device = linked_device()
            record = registry.hbr
            if scoped and scoped.group(1) != device:
                return account_review(), 0
            identity = {}
            if record:
                identity["backup_id"] = int(record.backup_id)
                if getattr(record, "record_id", None):
                    identity["record_id"] = int(record.record_id)
                else:
                    identity["address_digest"] = sha256(record.address.encode()).hexdigest()

            def verify(expected):
                same_link = False
                try:
                    same_link = linked_device() == device
                finally:
                    if not same_link and hub_status is not None:
                        hub_status.clear()
                if not same_link or registry.sub_apikey != expected:
                    raise hub.Error("The Hub connection changed during the readiness check.")

            @contextmanager
            def commit_guard(expected):
                # Pair/reset uses this lock. Hold it only during local writes,
                # after all remote authentication and storage requests finish.
                with connection.exclusive_lock(connection.HUB_LINK_LOCK):
                    verify(expected)
                    yield

            if hub_status is None:
                decision = helper("backup-readiness", identity=identity)
                verify(saved)
            else:
                combined = helper("connection-status", "--backup-readiness", "--json", identity=identity)
                verify(saved)
                snapshot = combined.get("hub_status")
                if not isinstance(snapshot, dict) or snapshot.get("device_id") != device:
                    return unavailable, 0
                state = snapshot.get("connection_status")
                if state != "disconnected" and (state != "linked" or not isinstance(snapshot.get("services"), dict)):
                    return unavailable, 0
                # This snapshot describes the verified link as of the status
                # request, even if subsequent local preparation fails.
                hub_status.update(snapshot)
                decision = combined.get("backup_readiness")
                if state != "linked" or not isinstance(decision, dict):
                    return unavailable, 0
            if decision.get("status") != "ready":
                return decision, 0
            if bool(record) != (decision.get("existing_backup") is True):
                return unavailable, 0
            token = connection.hub_token(interactive=False, timeout=6)
            if connection.BACKUP_TOKEN.fullmatch(token).group(1) != device or (saved and token != saved):
                return account_review(), 0
            verify(saved)
            initialize_key(quiet=True)
            validated = None
            if not saved or not registry.credentials:
                validated = connection.initialize(token=token, commit_guard=lambda: commit_guard(saved))
            connection.complete_daily_initialization(registry, validated, commit_guard=lambda: commit_guard(token))
            verify(token)
            return decision, 0
    except (hub.Error, OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return unavailable, 0


def usage(e=None):
    if e:
        print("error: " + str(e), file=sys.stderr)

    print("Usage: %s [ -options ]" % (sys.argv[0]), file=sys.stderr)
    print(__doc__.strip(), file=sys.stderr)

    sys.exit(1)

def main():
    try:
        opts, args = getopt.gnu_getopt(sys.argv[1:], "h",
                                       [ "short", "prepare", "with-hub-status", "help" ])
    except getopt.GetoptError as e:
        usage(e)

    opt_short = False
    opt_prepare = False
    opt_hub_status = False
    for opt, val in opts:
        if opt in ('-h', '--help'):
            usage()

        if opt == '--prepare':
            opt_prepare = True

        if opt == '--with-hub-status':
            opt_hub_status = True

        if opt == '--short':
            opt_short = True

    if opt_hub_status and not opt_prepare:
        usage("--with-hub-status requires --prepare")
    if opt_prepare:
        if opt_hub_status:
            snapshot = {}
            decision, status = prepare(snapshot)
            output = {"hub_status": snapshot, "backup_readiness": decision}
        else:
            output, status = prepare()
        print(json.dumps(output, sort_keys=True))
        sys.exit(status)

    status = Status.get()

    if status == Status.NO_APIKEY:
        print("TKLBAM (Backup and Migration):  NOT INITIALIZED")
        if not opt_short:
            print()
            print('  To set up backups, run sudo tklbam-init and follow the instructions.')
            print('  Connect an AWS account in the Hub to store your backups.')
            print('  For details see the man page or go to:')
            print()
            print('      https://www.turnkeylinux.org/tklbam')

    elif status == Status.NO_BACKUP:
        print("TKLBAM (Backup and Migration):  NO BACKUPS")
        if not opt_short:
            print()
            print('  To backup for the first time run the "tklbam-backup" command. For')
            print('  details see the man page or go to:')
            print()
            print('      https://www.turnkeylinux.org/tklbam')

    elif status == Status.OK:
        hbr = registry.hbr
        s = "TKLBAM:  Backup ID #%s" % hbr.backup_id
        if registry.hbr.updated:
            s += ", Updated %s" % hbr.updated.strftime("%a %Y-%m-%d %H:%M")

        print(s)

    sys.exit(status)

if __name__ == "__main__":
    main()
