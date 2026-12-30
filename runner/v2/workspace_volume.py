"""Read the macOS volume UUID from the same open directory used for fstat."""
import ctypes
import struct
import sys
from uuid import UUID


def _reader():
    if sys.platform == 'darwin':
        read = getattr(ctypes.CDLL(None), 'fgetattrlist', None)
        if read:
            read.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong)
            read.restype = ctypes.c_int
            return read


_READ = _reader()
# sys/attr.h: struct attrlist, ATTR_BIT_MAP_COUNT, ATTR_VOL_INFO | ATTR_VOL_UUID.
_ATTRS = struct.pack('=HH5I', 5, 0, 0, 0x80000000 | 0x00040000, 0, 0, 0)
_RESULT = struct.Struct('=I16s')


def volume_uuid(fd):
    if _READ is None:
        return None
    result = ctypes.create_string_buffer(_RESULT.size)
    if _READ(fd, _ATTRS, result, len(result), 0) != 0:
        return None
    length, raw = _RESULT.unpack(result.raw)
    if length != _RESULT.size or not any(raw):
        return None
    return str(UUID(bytes=raw))
