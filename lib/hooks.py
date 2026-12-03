import os
import json
import fcntl
import re
import stat
import hashlib
import shutil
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

def verify_participant(directory, keyring):
    """Authenticate fixed transaction-owned paths before executing anything."""
    for name in ('capabilities.json', 'capabilities.json.sig', 'hook', 'hook.sig'):
        path = join(directory, name)
        if not isfile(path) or islink(path):
            raise HookError("Invalid retained rollback participant")
    capability = join(directory, 'capabilities.json')
    hook = join(directory, 'hook')
    _verify_profile_hooks([capability, hook], keyring)
    try:
        with open(capability) as stream:
            data = json.load(stream)
        participant = data['rollback_participant']
        digest = participant['sha256']
        name = participant['name']
        lock = data['operation_lock']
        if (not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}', name) or
                not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest) or
                not isinstance(lock, str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', lock) or len(lock) > 64):
            raise ValueError('invalid identity')
        with open(hook, 'rb') as stream:
            if hashlib.sha256(stream.read()).hexdigest() != digest:
                raise ValueError('digest mismatch')
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise HookError("Invalid retained rollback participant: %s" % error)
    return data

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
        supported = {"strict_postgresql", "native_postgresql", "failure_hook", "operation_lock",
                     "protected_paths", "preflight_hook", "rollback_participant"}
        if not isinstance(data, dict) or not data or not set(data) <= supported:
            raise HookError("Unsupported profile capabilities")
        for key in ("strict_postgresql", "native_postgresql", "failure_hook", "preflight_hook"):
            if key in data and data[key] is not True:
                raise HookError("Unsupported profile capabilities")
        if "rollback_participant" in data:
            participant = data["rollback_participant"]
            if (not isinstance(participant, dict) or set(participant) != {"name", "sha256"} or
                    not isinstance(participant["name"], str) or
                    not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", participant["name"]) or
                    not isinstance(participant["sha256"], str) or
                    not re.fullmatch(r"[0-9a-f]{64}", participant["sha256"]) or
                    not data.get("operation_lock") or not data.get("preflight_hook")):
                raise HookError("Invalid rollback participant")
        if data.get("native_postgresql") and (not data.get("rollback_participant") or
                                              data.get("strict_postgresql")):
            raise HookError("Native PostgreSQL requires a rollback participant and owns PostgreSQL restore")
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

    def register_participant(self, rollback, capabilities):
        """Retain only the signed installed profile's declared participant."""
        participant = capabilities["rollback_participant"]
        source = join(registry.profile, self.BASENAME)
        source_hook = join(source, participant["name"])
        if not isfile(source_hook) or islink(source_hook) or not os.access(source_hook, os.X_OK):
            raise HookError("Invalid installed rollback participant")
        _verify_profile_hooks([source_hook], self.PROFILE_KEYRING)
        with open(source_hook, 'rb') as stream:
            if hashlib.sha256(stream.read()).hexdigest() != participant['sha256']:
                raise HookError("Rollback participant digest mismatch")
        target = join(str(rollback.paths), 'participant')
        os.mkdir(target, 0o700)
        for src, dst in ((join(source, 'capabilities.json'), 'capabilities.json'),
                         (join(source, 'capabilities.json.sig'), 'capabilities.json.sig'),
                         (source_hook, 'hook'), (source_hook + '.sig', 'hook.sig')):
            dest = join(target, dst)
            shutil.copyfile(src, dest)
            with open(dest, 'rb') as retained:
                os.fsync(retained.fileno())
        os.chmod(join(target, 'hook'), 0o700)
        fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        fd = os.open(str(rollback.paths), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        verify_participant(target, self.PROFILE_KEYRING)
        os.environ['TKLBAM_ROLLBACK_DIR'] = target
        _run_hooks([join(target, 'hook')], (self.name, 'prepare'))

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
