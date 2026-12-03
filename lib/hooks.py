import os
import json
import fcntl
import re
import stat
import subprocess
from os.path import *

from pylib import executil
from registry import registry

from conf import Conf

class HookError(Exception):
    pass

def _hook_paths(path):
    if not isdir(path):
        return []
    return [join(path, name) for name in os.listdir(path)
            if not name.endswith(".sig") and isfile(join(path, name))
            and os.access(join(path, name), os.X_OK)]


def _verify_profile_hooks(paths, keyring):
    # An empty profile must not require GPG or a keyring.
    if not paths:
        return
    if not isfile(keyring) or not os.access(keyring, os.R_OK):
        raise HookError("Profile verification keyring is missing or unreadable: %s; "
                        "reinstall the tklbam package before retrying" % keyring)
    for fpath in paths:
        signature = fpath + ".sig"
        if not isfile(signature):
            raise HookError("Missing signature for profile hook %s; "
                            "restore the authentic backup profile before retrying" % fpath)
        try:
            # gpgv accepts only this packaged trust ring. Its home is also
            # explicit, so root's default keyring/configuration is irrelevant.
            process = subprocess.Popen(
                ["gpgv", "--homedir", dirname(keyring), "--keyring", keyring,
                 "--", signature, fpath],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _, error = process.communicate()
        except OSError as e:
            raise HookError("Cannot verify profile hook %s: %s; "
                            "reinstall tklbam and gpgv before retrying" % (fpath, e))
        if process.returncode:
            raise HookError("Signature verification failed for profile hook %s "
                            "with %s: %s; restore the authentic profile and packaged "
                            "verification keyring before retrying" %
                            (fpath, keyring, error.decode("utf-8", "replace").strip()))


def _run_hooks(paths, args):
    for fpath in paths:
        try:
            executil.system(fpath, *args)
        except executil.ExecError as e:
            raise HookError("`%s %s` non-zero exitcode (%d)" % \
                            (fpath, " ".join(args), e.exitcode))

class Hooks:
    """
    Backup hook invocation:

        pre hook
        create extras
        inspect hook
        run duplicity to create/update backup archives
        post hook

    Restore hook invocation:

        pre hook
        run duplicity to get extras + overlay
        inspect hook
        apply restore to system
        post hook

    """
    BASENAME = "hooks.d"
    LOCAL_HOOKS = os.environ.get("TKLBAM_HOOKS", join(Conf.DEFAULT_PATH, BASENAME))

    PROFILE_KEYRING = "/usr/share/tklbam/profile-keyring.gpg"

    def __init__(self, name):
        self.name = name

    def _run(self, state):

        profile_hooks = _hook_paths(join(registry.profile, self.BASENAME)) if registry.profile else []
        # Verify every profile hook before any local or profile hook has effects.
        _verify_profile_hooks(profile_hooks, self.PROFILE_KEYRING)
        _run_hooks(_hook_paths(self.LOCAL_HOOKS), (self.name, state))
        _run_hooks(profile_hooks, (self.name, state))

    def profile_capabilities(self):
        """Read authenticated optional profile capabilities."""
        if not registry.profile:
            return {}
        path = join(registry.profile, self.BASENAME, "capabilities.json")
        if not lexists(path) and not lexists(path + ".sig"):
            return {}
        if not isfile(path) or islink(path) or os.access(path, os.X_OK):
            raise HookError("Invalid profile capability file")
        _verify_profile_hooks([path], self.PROFILE_KEYRING)
        try:
            with open(path) as stream:
                data = json.load(stream)
        except (OSError, ValueError) as error:
            raise HookError("Invalid profile capabilities: %s" % error)
        supported = {"strict_postgresql", "failure_hook", "operation_lock", "protected_paths", "preflight_hook"}
        if not isinstance(data, dict) or not data or not set(data) <= supported:
            raise HookError("Unsupported profile capabilities")
        for key in ("strict_postgresql", "failure_hook", "preflight_hook"):
            if key in data and data[key] is not True:
                raise HookError("Unsupported profile capabilities")
        if "operation_lock" in data and (not isinstance(data["operation_lock"], str) or
                not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", data["operation_lock"]) or
                len(data["operation_lock"]) > 64):
            raise HookError("Unsupported profile operation lock")
        if "protected_paths" in data:
            paths = data["protected_paths"]
            if (not isinstance(paths, list) or not paths or len(paths) > 16 or
                    any(not isinstance(path, str) or not path.startswith('/') or path == '/' or
                        normpath(path) != path or '\x00' in path for path in paths) or
                    len(set(paths)) != len(paths)):
                raise HookError("Unsupported profile protected paths")
        return data

    def restore_capabilities(self):
        return self.profile_capabilities() if self.name == "restore" else {}

    OPERATION_LOCK_DIR = "/run/lock"

    def acquire_operation_lock(self, capabilities):
        name = capabilities.get("operation_lock")
        if not name:
            return None
        path = join(self.OPERATION_LOCK_DIR, "tklbam-profile-" + name + ".lock")
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                    raise HookError("Untrusted profile operation lock")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except:
                os.close(fd)
                raise
        except OSError as error:
            raise HookError("Cannot acquire profile operation lock: %s" % error)

    def strict_postgresql(self):
        return self.restore_capabilities().get("strict_postgresql", False)

    def failure(self):
        # New phase is restricted to the explicitly opted-in signed profile.
        paths = _hook_paths(join(registry.profile, self.BASENAME)) if registry.profile else []
        _verify_profile_hooks(paths, self.PROFILE_KEYRING)
        _run_hooks(paths, (self.name, "failure"))

    def preflight(self, extras_path):
        """Run authenticated profile validation before rollback allocation."""
        paths = _hook_paths(join(registry.profile, self.BASENAME)) if registry.profile else []
        _verify_profile_hooks(paths, self.PROFILE_KEYRING)
        cwd = os.getcwd()
        os.chdir(extras_path)
        try:
            _run_hooks(paths, (self.name, "preflight"))
        finally:
            os.chdir(cwd)

    def pre(self):
        self._run("pre")

    def post(self):
        self._run("post")

    def inspect(self, extras_path):
        orig_cwd = os.getcwd()

        os.chdir(extras_path)
        try:
            self._run("inspect")
        finally:
            os.chdir(orig_cwd)

backup = Hooks("backup")
restore = Hooks("restore")
