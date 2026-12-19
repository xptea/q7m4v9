"""Check the Windows distribution's private C export without loading the DLL."""

import mmap
from pathlib import Path
import struct
import sys


def has_export(image, name):
    def word(offset):
        return struct.unpack_from("<I", image, offset)[0]

    pe = word(0x3C)
    if image[pe:pe + 6] != b"PE\0\0\x64\x86":
        raise ValueError("Expected a Windows AMD64 DLL")
    count = struct.unpack_from("<H", image, pe + 6)[0]
    optional = pe + 24
    sections = optional + struct.unpack_from("<H", image, pe + 20)[0]

    def offset(rva):
        for i in range(count):
            va, size, start = struct.unpack_from("<III", image, sections + 40 * i + 12)
            if va <= rva < va + size:
                return start + rva - va
        raise ValueError("Invalid RVA in export table")

    directory = offset(word(optional + 112))  # PE32+ export directory
    names = offset(word(directory + 32))
    for i in range(word(directory + 24)):
        pos = offset(word(names + 4 * i))
        if image[pos:pos + len(name) + 1] == name + b"\0":
            return True
    return False


if __name__ == "__main__":
    with Path(sys.argv[1]).open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as dll:
        if not has_export(dll, b"void_cef_extension_action_v1"):
            sys.exit("Missing Void extension action export")
    print("Verified void_cef_extension_action_v1")
