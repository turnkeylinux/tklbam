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
from io import StringIO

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

def usage(e=None):
    if e:
        print("error: " + str(e), file=sys.stderr)

    print("Usage: %s [ -options ]" % (sys.argv[0]), file=sys.stderr)
    print(__doc__.strip(), file=sys.stderr)

    sys.exit(1)

def main():
    try:
        opts, args = getopt.gnu_getopt(sys.argv[1:], "h",
                                       [ "short", "help" ])
    except getopt.GetoptError as e:
        usage(e)

    opt_short = False
    for opt, val in opts:
        if opt in ('-h', '--help'):
            usage()

        if opt == '--short':
            opt_short = True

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
