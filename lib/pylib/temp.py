"""
Safely create temporary file or directory which is automatically removed
when the object is dereferenced (by the same process that created it,
not a subprocess)
"""
import os
from os.path import *

import tempfile
import io
import shutil

class TempFile(io.TextIOWrapper):
    def __init__(self, prefix='tmp', suffix=''):
        fd, path = tempfile.mkstemp(suffix, prefix)
        self.path = path
        self.pid = os.getpid()
        io.TextIOWrapper.__init__(self, os.fdopen(fd, "wb"),
                                  encoding="utf-8", errors="surrogateescape")

    def remove(self):
        """Close and delete the temp file.

        Idempotent, so it is safe to call explicitly and then again from
        __del__. Callers should call it once they are done rather than relying
        on __del__, which is not prompt under a non-refcounting GC (pypy) and
        so left temp files lingering in /tmp.
        """
        # sanity check in case we use fork somewhere
        if getattr(self, "pid", None) != os.getpid():
            return

        try:
            self.close()
        except IOError:
            # the file is being discarded, so a flush failure can't matter
            pass

        if exists(self.path):
            os.remove(self.path)

    def __del__(self):
        self.remove()

class TempDir(str):
    def __new__(cls, prefix='tmp', suffix='', dir=None):
        path = tempfile.mkdtemp(suffix, prefix, dir)
        self = str.__new__(cls, path)

        self.pid = os.getpid()
        self.path = path
        return self

    def remove(self):
        if self.pid == os.getpid() and exists(self):
            shutil.rmtree(self)

    def __del__(self):
        if self.pid == os.getpid():
            self.remove()
