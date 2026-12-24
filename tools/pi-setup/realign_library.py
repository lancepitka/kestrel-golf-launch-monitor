#!/usr/bin/env python3
"""Make a copy of an ARM64 library that loads on a kernel with 16 KB pages.

    realign_library.py liblog4cplus_gx.so fixed/liblog4cplus_gx.so

The Raspberry Pi 5's standard kernel uses 16 KB pages. liblog4cplus_gx.so in the Galaxy
SDK 2.4.2507 has two segments placed in the file for 4 KB pages, and the loader refuses
it ("ELF load command address/offset not page-aligned"), and with it the whole SDK.

Only places in the file change: each such segment is copied to the end of the file at a
suitable offset and the headers are pointed at the copy. Addresses, code and data stay
as they are. A library whose segments share a 16 KB page in memory cannot be mended this
way and is refused.
"""

import struct
import sys

KERNEL_PAGE = 0x4000
FILE_ALIGN = 0x10000
PT_LOAD = 1
PHDR = "<IIQQQQQQ"  # type, flags, offset, vaddr, paddr, filesz, memsz, align


def realign(data: bytes) -> tuple[bytes, int]:
    """(the library, how many segments were moved)."""
    out = bytearray(data)
    if out[:6] != b"\x7fELF\x02\x01":
        raise ValueError("not a 64-bit little-endian ELF file")
    phoff, shoff = struct.unpack_from("<QQ", out, 32)
    phsize, phnum, shsize, shnum = struct.unpack_from("<HHHH", out, 54)
    headers = [phoff + i * phsize for i in range(phnum)]
    loads = [at for at in headers if struct.unpack_from(PHDR, out, at)[0] == PT_LOAD]

    end = 0
    for at in loads:
        _, _, _, vaddr, _, _, memsz, _ = struct.unpack_from(PHDR, out, at)
        if vaddr // KERNEL_PAGE * KERNEL_PAGE < end:
            raise ValueError("two segments share a 16 KB page: this cannot be mended")
        end = -(-(vaddr + memsz) // KERNEL_PAGE) * KERNEL_PAGE

    moved = 0
    for at in loads:
        _, _, offset, vaddr, _, filesz, _, _ = struct.unpack_from(PHDR, out, at)
        if offset % KERNEL_PAGE == vaddr % KERNEL_PAGE:
            continue
        new = -(-len(out) // FILE_ALIGN) * FILE_ALIGN + vaddr % FILE_ALIGN
        segment = bytes(out[offset : offset + filesz])
        out += bytes(new - len(out)) + segment
        for other in headers:  # headers for a part of the segment follow it
            _, _, start, _, _, size, _, _ = struct.unpack_from(PHDR, out, other)
            if other != at and size and offset <= start < offset + filesz:
                struct.pack_into("<Q", out, other + 8, start - offset + new)
        struct.pack_into("<Q", out, at + 8, new)
        struct.pack_into("<Q", out, at + 48, FILE_ALIGN)
        for i in range(shnum):  # section headers, for debuggers and the like
            section = shoff + i * shsize
            address, start = struct.unpack_from("<QQ", out, section + 16)
            if address and offset <= start < offset + filesz:
                struct.pack_into("<Q", out, section + 24, start - offset + new)
        moved += 1
    return bytes(out), moved


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    with open(sys.argv[1], "rb") as source:
        data = source.read()
    try:
        fixed, moved = realign(data)
    except ValueError as exc:
        raise SystemExit(f"realign_library.py: {sys.argv[1]}: {exc}") from exc
    with open(sys.argv[2], "wb") as target:
        target.write(fixed)
    print(f"{sys.argv[2]}: {moved} segments moved")


if __name__ == "__main__":
    main()
