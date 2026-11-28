"""Use this installation's modules and Debian's system Python libraries."""
import os
import sys
import sysconfig

_here = os.path.dirname(os.path.realpath(__file__))
_stdlib = sysconfig.get_path('stdlib')
_version = '%d.%d' % sys.version_info[:2]
sys.path[:] = [
    _here,
    '/usr/lib/python%d%d.zip' % sys.version_info[:2],
    _stdlib,
    os.path.join(_stdlib, 'lib-dynload'),
    '/usr/local/lib/python%s/dist-packages' % _version,
    '/usr/lib/python3/dist-packages',
    '/usr/lib/python%s/dist-packages' % _version,
]
