#!/usr/bin/python3 -I
#
# Copyright (c) 2010-2012 Liraz Siri <liraz@turnkeylinux.org>
#
# This file is part of TKLBAM (TurnKey GNU/Linux BAckup and Migration).
#
# TKLBAM is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License as
# published by the Free Software Foundation; either version 3 of
# the License, or (at your option) any later version.
#
"""Merge passwd and group files and print uid and gid maps"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import _init_sys_path

import sys
import userdb

def usage(e=None):
    if e:
        print("error: " + str(e), file=sys.stderr)

    print("Syntax: %s old-passwd old-group new-passwd new-group merged-passwd merged-group" % sys.argv[0], file=sys.stderr)
    print(__doc__.strip(), file=sys.stderr)
    sys.exit(1)

def main():
    args = sys.argv[1:]
    if len(args) != 6:
        usage()

    old_passwd, old_group = args[:2]
    new_passwd, new_group = args[2:4]
    merged_passwd, merged_group = args[4:6]

    def r(path):
        with open(path) as fob:
            return fob.read()

    passwd, group, uidmap, gidmap = userdb.merge(r(old_passwd), r(old_group),
                                                 r(new_passwd), r(new_group))

    with open(merged_passwd, "w") as fob:
        fob.write(str(passwd) + "\n")
    with open(merged_group, "w") as fob:
        fob.write(str(group) + "\n")

    def fmt_map(m):
         return ":".join([ "%d,%d" % (key, val) for key,val in list(m.items()) ])

    print(fmt_map(uidmap))
    print(fmt_map(gidmap))

if __name__=="__main__":
    main()
