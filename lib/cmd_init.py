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
Initialization (start here)

By default, this uses turnkey-hub to connect this server. The first backup downloads
an appropriate backup profile to calculate the list of system changes to back up.
On a TurnKey system the profile describes the installation state of
the appliance and contains a list of packages, filesystem paths to scan for
changes and an index of the contents of those paths which records timestamps,
ownership and permissions. On a non-TurnKey system the default backup profile
will not describe installation state, only a list of directories to backup.

Arguments:

    API-KEY                        Optional legacy account API key.

Options:

    --force                        Replace authorization using the Hub connection
                                   or an explicitly supplied legacy API key.

    --force-profile=PROFILE_ID     Select a profile for the next backup. E.g.:
                                   "core-18.1-bookworm"; or "turnkey-lamp-18.1-bookworm-amd64"

                                   Without --force-profile the profile_id is
                                   automatically detected - if it exists.

    --force-profile=empty          Select an empty profile for the next backup.
                                   Backup configurations will only be taken
                                   from /etc/tklbam.

    --force-profile=PATH           Path to a custom backup profile DIRECTORY
                                   (as created by "tklbam-internal
                                   create-profile"). An archive of a profile is
                                   not accepted - pass the directory itself.
                                   Details: tklbam-internal create-profile --help

    --solo                         Solo mode: disables link to Hub.
                                   Select an empty or custom profile before backing up.

                                   tklbam-backup will only work with --address or --dump options
                                   tklbam-restore will only work with --address or a backup extract

Examples:

    # initialize TKLBAM
    tklbam-init

    # initialize TKLBAM with the core profile
    tklbam-init --force-profile=core

    # initialize TKLBAM with a non-default registry path
    TKLBAM_REGISTRY=/var/lib/tklbam2 tklbam-init

    # initialize TKLBAM in solo mode with an empty profile
    tklbam-init --solo --force-profile=empty

"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _init_sys_path

import sys
import connection
import hub
import keypacket

import registry
from conf import Conf

import os
import base64
import binascii
import struct
import hashlib
import getopt

def is_valid_apikey(apikey):
    padded = "A" * (20 - len(apikey)) + apikey
    try:
        struct.unpack("!L8s", base64.b32decode(padded + "=" * 4))
    except (TypeError, ValueError, binascii.Error, struct.error):
        return False

    return True

def generate_secret():
    # effective is key size: 160-bits (SHA1)
    # base64 encoding to ensure cli safeness
    # urandom guarantees we won't block. Redundant randomness just in case.
    return base64.b64encode(hashlib.sha1(os.urandom(32)).digest()).decode("ascii").rstrip("=")

def fatal(e):
    print("error: " + str(e), file=sys.stderr)
    sys.exit(1)

def usage(e=None):
    from pydoc import pager

    output = ""
    if e:
        output = "error: " + str(e) + "\n"

    output = output + "Usage: %s [ API-KEY ]" % sys.argv[0] + "\n"
    pager(output + __doc__.strip())
    sys.exit(1)

def initialize_key(*, quiet=False):
    current = registry.registry
    secret = current.secret
    if secret and current.key:
        return
    if not secret:
        secret = generate_secret()
        current.secret = secret
    # Initialization may have stopped between saving the secret and its key.
    # Keep the original secret so a retry produces the same encryption key.
    current.key = keypacket.fmt(secret, "")
    if quiet:
        return
    print("""\
Generated backup encryption key:

    For extra security run "tklbam-passphrase" to cryptographically protect it
    with a passphrase, which will be needed later to restore. If you use lose
    the passphrase it will be impossible to restore your backup and you may
    suffer data loss. To safeguard against this you may want to create an
    escrow key with "tklbam-escrow".
""")

def main():
    try:
        opts, args = getopt.gnu_getopt(sys.argv[1:], "h", ["help", "solo", "force", "force-profile="])
    except getopt.GetoptError as e:
        usage(e)

    apikey = None
    force = False
    force_profile = False
    solo = False

    conf = Conf()

    for opt, val in opts:
        if opt in ('-h', '--help'):
            usage()

        elif opt == '--force':
            force = True

        elif opt == '--force-profile':
            force_profile = True
            conf.force_profile = val

        elif opt == "--solo":
            solo = True

    if args:
        if len(args) != 1:
            usage()

        apikey = args[0]

    if os.geteuid() != 0:
        command = "tklbam init" if sys.argv[0] == "init" else "tklbam-init"
        fatal("Initialization requires root. Run sudo %s with the same options." % command)

    try:
        with connection.initialization_lock(registry.registry):
            initialize(conf, apikey, force, force_profile, solo)
    except (hub.Error, OSError) as error:
        fatal(error)


def initialize(conf, apikey, force, force_profile, solo):
    selected_profile = None
    if force_profile:
        try:
            selected_profile = registry.registry._resolve_profile_id(conf.force_profile)
        except registry._Registry.InvalidProfilePath as e:
            fatal(e)
        if not selected_profile:
            fatal("--force-profile requires a profile ID or directory")
        if os.path.isdir(selected_profile):
            selected_profile = os.path.abspath(selected_profile)
        if solo and selected_profile != registry.registry.EMPTY_PROFILE and not os.path.isdir(selected_profile):
            fatal("--solo requires --force-profile=empty or a custom profile directory")
    elif solo and not registry.registry.profile:
        pending = registry.registry.pending_profile
        if not pending or (pending != registry.registry.EMPTY_PROFILE and not os.path.isdir(pending)):
            fatal("--solo requires --force-profile=empty or a custom profile directory")

    initialize_key()

    if solo:
        connection.deactivate_daily(registry.registry)
        if registry.registry.sub_apikey:
            print("Broken TKLBAM link to your Hub account (--solo mode)")
            registry.registry.sub_apikey = None
            registry.registry.credentials = None
        if force_profile:
            registry.registry.pending_profile = selected_profile
        print("TKLBAM initialized in solo mode.")
        return
    else:
        if force or not registry.registry.sub_apikey:
            if apikey and not is_valid_apikey(apikey):
                fatal("Invalid legacy API key.")
            try:
                validated_token = connection.initialize(apikey, fetch_profile=False)
                if force_profile:
                    registry.registry.pending_profile = selected_profile
                if apikey:
                    connection.deactivate_daily(registry.registry)
                elif validated_token:
                    connection.complete_daily_initialization(registry.registry, validated_token)
            except Exception as e:
                fatal(e)
            print("Linked TKLBAM to your Hub account.")
            return
        elif not force_profile:
            if not apikey:
                try:
                    connection.complete_daily_initialization(registry.registry)
                except (hub.Error, OSError) as e:
                    fatal(e)
            print("TKLBAM is already initialized. Use --force to replace its connection.")
            return

    registry.registry.pending_profile = selected_profile
    print("The selected profile will be used for the next backup.")

    if not solo and not apikey:
        try:
            connection.complete_daily_initialization(registry.registry)
        except (hub.Error, OSError) as e:
            fatal(e)

if __name__=="__main__":
    main()
