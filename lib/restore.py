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
import sys
import errno

import os
from os.path import *

import userdb
import pkgman

from changes import Changes
from pathmap import PathMap
from rollback import Rollback

from utils import AttrDict, fmt_title, apply_overlay

import backup
import conf
import mysql
import pgsql

import json
import re

from pylib.temp import TempFile

class Error(Exception):
    pass

def system(command):
    sys.stdout.flush()
    sys.stderr.flush()
    return os.system(command)

class Restore:
    Error = Error

    PACKAGES_BLACKLIST = ['linux-*', 'vmware-tools*']

    # Hub links belong to the destination installation, including when the
    # archive predates these protections. Backup encryption keys and profiles
    # retain their normal restore behavior.
    INSTANCE_PATHS = (
        '/var/lib/turnkey-mail',
        '/var/lib/turnkey-hub',
        '/var/lib/turnkey-onboarding',
        '/var/lib/inithooks/cache/HUB_ACCOUNT_EMAIL',
        '/var/lib/tklbam/sub_apikey',
        '/var/lib/tklbam/credentials',
        '/var/lib/tklbam/pending-profile',
        '/var/lib/hubdns',
        '/etc/machine-id',
        '/var/lib/dbus/machine-id',
        '/etc/turnkey-runtime',
        '/etc/turnkey-build.json',
        '/var/lib/turnkey-docker',
    )
    INSTANCE_FILE_DIRECTORY = '/etc/postfix'
    INSTANCE_FILE_PATTERN = r'^/etc/postfix/turnkey-mail-[0-9a-f]{16}\.(sasl(\.db)?|sender|headers)($|/)'
    DOCKER_RUNTIME_PATH = '/etc/turnkey-runtime'
    DOCKER_HOSTS_PATH = '/etc/hosts'
    MOUNTINFO_PATH = '/proc/self/mountinfo'
    NETWORK_PATHS = ('/etc/hosts', '/etc/hostname', '/etc/resolv.conf')

    def _docker_runtime(self):
        try:
            with open(self.DOCKER_RUNTIME_PATH) as stream:
                return stream.read().strip() == 'docker'
        except IOError as e:
            if e.errno == errno.ENOENT:
                return False
            raise

    def _runtime_network_paths(self):
        # A bind mount may have the same device number as its parent, so
        # os.path.ismount cannot identify all of these files.
        try:
            with open(self.MOUNTINFO_PATH, encoding="utf-8", errors="surrogateescape") as stream:
                mounted = set(re.sub(r'\\([0-7]{3})',
                                     lambda m: chr(int(m.group(1), 8)),
                                     line.split()[4]) for line in stream)
        except IOError as e:
            if e.errno != errno.ENOENT:
                raise
            mounted = set()

        protected = set()
        for path in self.NETWORK_PATHS:
            target = realpath(path)
            if path in mounted or target in mounted:
                protected.update((path, target))
        if self._docker_runtime():
            protected.add(self.DOCKER_HOSTS_PATH)
        return tuple(protected)

    @staticmethod
    def _ancestor_paths(paths):
        ancestors = set()
        for path in paths:
            ancestor = dirname(path)
            while ancestor not in ancestors:
                ancestors.add(ancestor)
                ancestor = dirname(ancestor)
        return ancestors

    def __init__(self, backup_extract_path, limits=[], rollback=True, simulate=False, protected_paths=(),
                 preserve_previous=False, native_postgresql=False):
        self.extras = backup.ExtrasPaths(backup_extract_path)
        if not isdir(self.extras.path):
            raise self.Error("illegal backup_extract_path: can't find '%s'" % self.extras.path)

        if simulate:
            rollback = False

        if exists(self.extras.backup_conf):
            with open(self.extras.backup_conf) as fob:
                self.conf = AttrDict(json.loads(fob.read()))
        else:
            self.conf = None

        if native_postgresql and (lexists(self.extras.pgfs) or
                                  not self.conf or self.conf.get("native_postgresql") is not True):
            raise self.Error("This profile requires a native PostgreSQL backup without generic PostgreSQL data")
        if not native_postgresql and self.conf and self.conf.get("native_postgresql"):
            raise self.Error("This backup requires a signed native PostgreSQL recovery profile")
        self.native_postgresql = native_postgresql

        self.profile_protected_paths = tuple(protected_paths)
        if lexists(join(Rollback.PATH, "participant")) or lexists(Rollback.PATH + ".previous"):
            self.profile_protected_paths += (Rollback.PATH, Rollback.PATH + ".previous", "/usr/share/tklbam/profile-keyring.gpg")
        self.simulate = simulate
        self.rollback = (Rollback.create(preserve_existing=True) if preserve_previous else Rollback.create()) if rollback else None
        self.limits = conf.Limits(limits)
        self.backup_extract_path = backup_extract_path

    def database(self, strict_postgresql=False):
        if not exists(self.extras.myfs) and not exists(self.extras.pgfs):
            return

        if self.rollback:
            if self.native_postgresql:
                self.rollback.save_database(skip_postgresql=True)
            else:
                self.rollback.save_database()

        if exists(self.extras.myfs):

            print(fmt_title("DATABASE - unserializing MySQL databases from " + self.extras.myfs))

            try:
                mysql.restore(self.extras.myfs, self.extras.etc.mysql,
                              limits=self.limits.mydb, callback=mysql.cb_print(), simulate=self.simulate)

            except mysql.Error as e:
                print("SKIPPING MYSQL DATABASE RESTORE: " + str(e))

        if exists(self.extras.pgfs):

            print("\n" + fmt_title("DATABASE - Unserializing PgSQL databases from " + self.extras.pgfs))

            if self.simulate:
                print("CAN'T SIMULATE PGSQL RESTORE, SKIPPING")
                return

            try:
                if strict_postgresql:
                    pgsql.restore(self.extras.pgfs, self.limits.pgdb, callback=pgsql.cb_print(), strict=True)
                else:
                    pgsql.restore(self.extras.pgfs, self.limits.pgdb, callback=pgsql.cb_print())

            except pgsql.Error as e:
                if strict_postgresql:
                    raise
                print("SKIPPING PGSQL DATABASE RESTORE: " + str(e))

    def packages(self):
        newpkgs_file = self.extras.newpkgs
        if not exists(newpkgs_file):
            return

        with open(newpkgs_file) as fob:
            packages = fob.read().strip()
        packages = [] if not packages else packages.split('\n')

        if not packages:
            return

        print(fmt_title("PACKAGES - %d new packages listed in %s" % (len(packages), newpkgs_file), '-'))

        already_installed = set(pkgman.installed()) & set(packages)
        if len(already_installed) == len(packages):
            print("ALL NEW PACKAGES ALREADY INSTALLED\n")
            return

        if already_installed:
            print("// New packages not already installed: %d" % (len(packages) - len(already_installed)))

        # apt-get update, otherwise installer may skip everything
        print("// Update list of available packages")
        print()
        print("# apt-get update")
        system("apt-get update")

        installer = pkgman.Installer(packages, self.PACKAGES_BLACKLIST)

        print()
        print("// Installing new packages")

        if installer.skipping:
            print("// Skipping uninstallable packages: " + " ".join(installer.skipping))

        print()

        if not installer.command:
            print("NO NEW PACKAGES TO INSTALL\n")
            return

        print("# " + installer.command)

        if not self.simulate:
            exitcode = installer()
            if exitcode != 0:
                print("# WARNING: non-zero exitcode (%d)" % exitcode)

        if self.rollback:
            self.rollback.save_new_packages(installer.installed)

        print()

    @staticmethod
    def _userdb_merge(old_etc, new_etc):
        old_passwd = join(old_etc, "passwd")
        new_passwd = join(new_etc, "passwd")

        old_group = join(old_etc, "group")
        new_group = join(new_etc, "group")

        def r(path):
            with open(path) as fob:
                return fob.read()

        return userdb.merge(r(old_passwd), r(old_group),
                            r(new_passwd), r(new_group))

    @staticmethod
    def _get_fsdelta_olist(fsdelta_olist_path, limits=[]):
        pathmap = PathMap(limits)
        with open(fsdelta_olist_path, "rb") as fob:
            return [
                os.fsdecode(fpath)
                for fpath in fob.read().splitlines()
                if os.fsdecode(fpath) in pathmap
            ]

    @staticmethod
    def _apply_overlay(src, dst, olist):
        tmp = TempFile("fsdelta-olist-")
        try:
            for fpath in olist:
                print(fpath.lstrip('/'), file=tmp)
            tmp.close()

            apply_overlay(src, dst, tmp.path)
        finally:
            # drop it here rather than waiting for TempFile.__del__, which is
            # not prompt under a non-refcounting GC (pypy)
            tmp.remove()

    def files(self):
        extras = self.extras
        if not exists(extras.fsdelta):
            return

        overlay = self.backup_extract_path
        simulate = self.simulate
        rollback = self.rollback
        limits = self.limits.fs

        print(fmt_title("FILES - restoring files, ownership and permissions", '-'))

        passwd, group, uidmap, gidmap = self._userdb_merge(extras.etc, "/etc")

        if uidmap or gidmap:
            print("MERGING USERS AND GROUPS:\n")

            for olduid in uidmap:
                print("  UID %d => %d" % (olduid, uidmap[olduid]))
            for oldgid in gidmap:
                print("  GID %d => %d" % (oldgid, gidmap[oldgid]))

            print()

        protected_paths = self.INSTANCE_PATHS + getattr(self, 'profile_protected_paths', ())
        instance_paths = PathMap(['-' + path for path in protected_paths])
        instance_file = re.compile(self.INSTANCE_FILE_PATTERN)
        # An ancestor move, replacement, chmod or recursive overlay can affect
        # identity even when the identity file itself is absent from fsdelta.
        instance_ancestors = self._ancestor_paths(protected_paths +
                                                  (self.INSTANCE_FILE_DIRECTORY,))
        instance_ancestors.add(self.INSTANCE_FILE_DIRECTORY)

        runtime_paths = set(self._runtime_network_paths()) | set(getattr(self, 'profile_protected_paths', ()))
        runtime_protected = runtime_paths | self._ancestor_paths(runtime_paths)
        runtime_prefixes = tuple(path + '/' for path in runtime_paths)
        runtime_basenames = set(basename(path) for path in runtime_protected)
        resolved_parents = {}

        def is_runtime_path(path):
            return path in runtime_protected or path.startswith(runtime_prefixes)

        def reaches_runtime_path(path, lexical):
            if is_runtime_path(lexical):
                return True
            # For example, /var/run points to /run on Debian. Resolve the
            # parent of candidate paths to protect files below that symlink.
            # Unrelated names do not require a filesystem lookup.
            parent, name = split(path.rstrip('/'))
            if name not in runtime_basenames and name not in ('.', '..'):
                return False
            if parent not in resolved_parents:
                resolved_parents[parent] = realpath(parent)
            resolved = normpath(join(resolved_parents[parent], name))
            return (is_runtime_path(resolved) or
                    (islink(resolved) and is_runtime_path(realpath(resolved))))

        def can_restore(path):
            path = '/' + path.lstrip('/')
            lexical = normpath(path)
            return (lexical not in instance_ancestors and lexical in instance_paths
                    and not instance_file.match(lexical)
                    and not (runtime_paths and reaches_runtime_path(path, lexical)))

        changes = Changes(change for change in Changes.fromfile(extras.fsdelta, limits)
                          if can_restore(change.path))
        deleted = list(changes.deleted())

        if rollback:
            rollback.save_files(changes, overlay)

        fsdelta_olist = [path for path in self._get_fsdelta_olist(extras.fsdelta_olist, limits)
                         if can_restore(path)]
        if fsdelta_olist:
            print("OVERLAY:\n")
            for fpath in fsdelta_olist:
                print("  " + fpath)

            if not simulate:
                self._apply_overlay(overlay, '/', fsdelta_olist)

            print()

        statfixes = list(changes.statfixes(uidmap, gidmap))

        if statfixes or deleted:
            print("POST-OVERLAY FIXES:\n")

        for action in statfixes:
            print("  " + str(action))
            if not simulate:
                action()

        for action in deleted:
            print("  " + str(action))

            # rollback moves deleted to 'originals'
            if not simulate and not rollback:
                action()

        if statfixes or deleted:
            print()

        def w(path, s):
            with open(path, "w") as fob:
                fob.write(str(s))

        if not simulate:
            w("/etc/passwd", passwd)
            w("/etc/group", group)
