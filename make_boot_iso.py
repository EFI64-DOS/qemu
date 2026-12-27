"""Build a flat ISO9660 volume with BIOS and UEFI El Torito entries."""
from struct import pack, pack_into, unpack_from

BLOCK = 2048
CATALOG, LITTLE_PATH, BIG_PATH, ROOT, BIOS = range(19, 24)


def both(value, code):
    return pack("<" + code, value) + pack(">" + code, value)


def record(name, lba, size, directory=False):
    length = (33 + len(name) + 1) & ~1
    date = bytes((126, 1, 1, 0, 0, 0, 0))
    return (bytes((length, 0)) + both(lba, "I") + both(size, "I") + date +
            bytes((2 if directory else 0, 0, 0)) + both(1, "H") +
            bytes((len(name),)) + name).ljust(length, b"\0")


def catalog(efi_lba, bios_sectors, efi_sectors):
    # El Torito sector counts are in 512-byte units. LBAs are ISO blocks.
    def entry(lba, sectors):
        return pack("<BBHBBHI20x", 0x88, 0, 0, 0, 0, sectors, lba)

    validation = bytearray(32)
    validation[0] = 1  # x86
    validation[30:] = b"\x55\xaa"
    pack_into("<H", validation, 28, -sum(unpack_from("<16H", validation)) & 0xffff)
    final_section = pack("<BBH28x", 0x91, 0xef, 1)
    return (validation + entry(BIOS, bios_sectors) + final_section +
            entry(efi_lba, efi_sectors))


def build_iso(volume, reserved, files):
    # BIOS preloads the loader from its own entry and reads the same FAT
    # volume as the EFI firmware. The kernel mounts the outer ISO instead.
    bios_blocks = (reserved + 3) // 4
    efi = BIOS + bios_blocks
    bios = bytearray(volume[:bios_blocks * BLOCK])
    bios[432:440] = b"EFI64CD1"
    pack_into("<I", bios, 440, efi)
    image = bytearray(BIOS * BLOCK)
    image += bios
    image += volume

    root = bytearray(record(b"\0", ROOT, BLOCK, True) + record(b"\1", ROOT, BLOCK, True))
    for name, contents in sorted(files.items()):
        if contents is None:
            continue
        root += record(name.encode("ascii") + b";1", len(image) // BLOCK, len(contents))
        image += contents
        image += bytes(-len(image) % BLOCK)
    if len(root) > BLOCK:
        raise ValueError("ISO root directory exceeds one block")

    def put(block, offset, data):
        start = block * BLOCK + offset
        image[start:start + len(data)] = data

    # Primary volume descriptor, boot record and descriptor terminator.
    put(16, 0, b"\x01CD001\x01\0" + b"EFI64DOS".ljust(32) * 2)
    put(16, 80, both(len(image) // BLOCK, "I"))
    put(16, 120, both(1, "H") * 2 + both(BLOCK, "H") + both(10, "I"))
    put(16, 140, pack("<I", LITTLE_PATH))
    put(16, 148, pack(">I", BIG_PATH))
    put(16, 156, root[:34])
    put(16, 190, b" " * (813 - 190))
    put(16, 813, b"2026010100000000\0" * 2 + (b"0" * 16 + b"\0") * 2 + b"\x01")
    put(17, 0, b"\x00CD001\x01EL TORITO SPECIFICATION")
    put(17, 71, pack("<I", CATALOG))
    put(18, 0, b"\xffCD001\x01")
    put(CATALOG, 0, catalog(efi, bios_blocks * 4, len(volume) // 512))
    for block, order in ((LITTLE_PATH, "<"), (BIG_PATH, ">")):
        put(block, 0, pack(order + "BBIHxx", 1, 0, ROOT, 1))
    put(ROOT, 0, root)
    return image
