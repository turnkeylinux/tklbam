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
"""
Install list of new packages that are available in apt-cache.

Options:
    -i --input=PATH         Read a list of packages from a file (- for stdin)
    -v --verbose            Turn on verbosity
    -s --simulate           Don't execute apt-get
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import _init_sys_path

import os
import re
import sys
import getopt

from pkgman import Installer

def usage(e=None):
    if e:
        print("error: " + str(e), file=sys.stderr)

    print("Syntax: %s [ -options ] [ package-name ... ]" % sys.argv[0], file=sys.stderr)
    print(__doc__.strip(), file=sys.stderr)
    sys.exit(1)

def parse_input(inputfile):

    def read_packages(fob):
        packages = []
        for line in fob.readlines():
            line = re.sub(r'#.*', '', line).strip()
            if not line:
                continue

            packages.append(line)
        return packages

    if inputfile == '-':
        return read_packages(sys.stdin)
    else:
        with open(inputfile) as fob:
            return read_packages(fob)

def main():
    try:
        opts, args = getopt.gnu_getopt(sys.argv[1:], 'i:svh',
                                       ['input=', 'simulate', 'verbose'])
    except getopt.GetoptError as e:
        usage(e)

    opt_input = None
    opt_simulate = False
    opt_verbose = False

    for opt, val in opts:
        if opt in ('-i', '--input'):
            opt_input=val

        elif opt in ('-s', '--simulate'):
            opt_simulate = True

        elif opt in ('-v', '--verbose'):
            opt_verbose = True
        else:
            usage()

    if opt_simulate:
        opt_verbose = True

    if not args and not opt_input:
        usage()

    packages = args
    if opt_input:
        packages += parse_input(opt_input)

    installer = Installer(packages)

    if opt_verbose:
        if installer.skipping:
            print("# SKIPPING: " + " ".join(installer.skipping))

        if installer.command:
            print(installer.command)

    if not opt_simulate:
        errno, output = installer(interactive=False)
        if opt_verbose:
            print(output)
        os.exit(errno)

if __name__=="__main__":
    main()
