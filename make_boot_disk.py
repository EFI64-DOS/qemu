"""Create a new dual-firmware disk image without mounting or editing the ESP."""
import argparse
import plistlib
from pathlib import Path
from struct import pack, pack_into

SECTOR = 512
START = 2048
SIZE = 65536
FAT = 128
# The BIOS reads 48 sectors after the boot sector (see legacy/bios.asm).
# Reserve the same space inside the volume for partition-relative USB boot.
RESERVED = 49
ROOT = RESERVED + 2 * FAT
DATA = ROOT + 32
CLUSTER = 1024


def entry(name, attr, cluster, size=0):
    # A fixed, valid FAT timestamp (2026-01-01).
    return pack("<11sB10xHHHI", name, attr, 0, 0x5c21, cluster, size)


def directory_name(name):
    """Return VFAT records and an 8.3 name for this small fixed tree."""
    stem, dot, ext = name.partition(".")
    if (0 < len(stem) <= 8 and len(ext) <= 3 and
            all(c.isalnum() or c in "_-" for c in stem + ext)):
        return b"", (stem.ljust(8) + ext.ljust(3)).upper().encode()

    # Only blcfg.plist and one user-selected path can require aliases.
    short = b"BLCFG~1 PLI" if name == "blcfg.plist" else b"LOADER~1BIN"
    checksum = 0
    for b in short:
        checksum = (((checksum & 1) << 7) + (checksum >> 1) + b) & 255
    records = bytearray()
    for pos in reversed(range(0, len(name), 13)):
        seq = pos // 13 + 1
        if not records:
            seq |= 0x40
        part = (name[pos:pos+13] + "\0")[:13].ljust(13, "\uffff").encode("utf-16le")
        records += pack("<B10sBBB12sH4s", seq, part[:10], 15, 0, checksum,
                        part[10:22], 0, part[22:])
    return records, short


def validate_text(text, limit):
    if (not isinstance(text, str) or not 0 < len(text) <= limit or
            any(not 32 <= ord(c) <= 126 or c in "<>&" for c in text)):
        raise ValueError(f"Expected 1 to {limit} printable ASCII characters without < > &")


def validate_path(path):
    validate_text(path, 255)
    if (not path.startswith("/") or any(c in '\\:*?"|' for c in path) or
            any(not part or part.endswith((" ", ".")) for part in path[1:].split("/"))):
        raise ValueError("Expected an absolute FAT path")


def boot_tree(efi, kernel, config):
    settings = plistlib.loads(config)
    if not isinstance(settings, dict) or not {"KernelPath"} <= set(settings) <= {"KernelPath", "Entries"}:
        raise ValueError("Expected KernelPath and optional Entries")
    path = settings["KernelPath"]
    validate_path(path)
    if "Entries" in settings:
        entries = settings["Entries"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 8:
            raise ValueError("Entries must contain 1 to 8 menu items")
        for item in entries:
            if (not isinstance(item, dict) or "Title" not in item or
                    set(item) - {"Title", "Commands", "KernelPath"}):
                raise ValueError("Expected Title and optional Commands and KernelPath")
            validate_text(item["Title"], 63)
            if "KernelPath" in item:
                validate_path(item["KernelPath"])
            if "Commands" in item:
                lines = item["Commands"]
                if not isinstance(lines, list) or not 1 <= len(lines) <= 4:
                    raise ValueError("Commands must contain 1 to 4 shell commands")
                for line in lines:
                    validate_text(line, 127)
    xml = plistlib.dumps(settings)
    if len(xml) > 4096:
        raise ValueError("Serialized blcfg.plist exceeds 4096 bytes")
    root = {"EFI": {"BOOT": {"BOOTX64.EFI": efi}}, "blcfg.plist": xml}
    folder = root
    parts = path[1:].split("/")
    for i, name in enumerate(parts):
        key = next((k for k in folder if k.upper() == name.upper()), name)
        if i == len(parts)-1:
            if key in folder:
                raise ValueError("Kernel path conflicts with a boot file or directory")
            folder[key] = kernel
        else:
            folder = folder.setdefault(key, {})
            if not isinstance(folder, dict):
                raise ValueError("Kernel path traverses a file")
    return root


def build(loader, efi, kernel, config, hello=None, sketch=None, autoexec=None, iso=False):
    if (len(loader) > RESERVED * SECTOR or loader[432:440] != b"EFI64BL1" or
            loader[510:516] != b"\x55\xaaE64S" or any(loader[3:90])):
        raise ValueError("Invalid BIOS loader")
    # The EFI El Torito catalog has a 16-bit sector count.
    size = 32768 if iso else SIZE
    disk = bytearray((START + size) * SECTOR)
    disk[:len(loader)] = loader
    pack_into("<B3sB3sII", disk, 446, 0x80, b"\x20\x21\0", 0xef,
              b"\xfe\xff\xff", START, size)
    volume = memoryview(disk)[START * SECTOR:]
    # USB firmware may start the active partition directly. Use the same
    # jump and first-stage code as the MBR, without its partition table.
    volume[:432] = loader[:432]
    volume[432:440] = b"EFI64VB1"
    volume[SECTOR:len(loader)] = loader[SECTOR:]
    pack_into("<3s8sHBHBHHBHHHII3BI11s8s", volume, 0,
              loader[:3], b"EFI64DOS", SECTOR, 2, RESERVED, 2, 512,
              size if iso else 0, 0xf8, FAT, 63, 255, 0 if iso else START,
              0 if iso else size, 0x80, 0, 0x29,
              0x45464936, b"EFI64-DOS  ", b"FAT16   ")
    volume[510:512] = b"\x55\xaa"
    fat = bytearray(FAT * SECTOR)
    pack_into("<HH", fat, 0, 0xfff8, 0xffff)
    free = 2

    def store(contents):
        nonlocal free
        first = free
        free += (len(contents) + CLUSTER - 1) // CLUSTER
        if not contents or free - 2 > (size - DATA) // 2:
            raise ValueError("Empty file or boot partition full")
        for cluster in range(first, free):
            pack_into("<H", fat, cluster * 2, cluster + 1 if cluster + 1 < free else 0xffff)
        start = DATA * SECTOR + (first - 2) * CLUSTER
        volume[start:start + len(contents)] = contents
        return first

    def directory(children, parent=0, is_root=False):
        cluster = 0 if is_root else store(bytes(CLUSTER))
        entries = bytearray()
        if not is_root:
            entries += entry(b".          ", 16, cluster)
            entries += entry(b"..         ", 16, parent)
        aliases = set()
        for name, contents in children.items():
            records, short = directory_name(name)
            if short in aliases:
                raise ValueError("Duplicate FAT alias")
            aliases.add(short)
            entries += records
            if isinstance(contents, dict):
                entries += entry(short, 16, directory(contents, cluster))
            else:
                entries += entry(short, 0x20, store(contents), len(contents))
        if len(entries) > CLUSTER:
            raise ValueError("Directory too large")
        start = ROOT * SECTOR if is_root else DATA * SECTOR + (cluster - 2) * CLUSTER
        volume[start:start + len(entries)] = entries
        return cluster

    root = boot_tree(efi, kernel, config)
    files = {"HELLO.EXE": hello, "SKETCH.EXE": sketch, "AUTOEXEC.BAT": autoexec}
    for program, contents in files.items():
        if contents is None or iso:
            continue
        if any(name.upper() == program for name in root):
            raise ValueError(f"Kernel path conflicts with {program}")
        root[program] = contents
    directory(root, is_root=True)
    for sector in (RESERVED, RESERVED + FAT):
        volume[sector * SECTOR:(sector + FAT) * SECTOR] = fat
    if iso:
        from make_boot_iso import build_iso
        return build_iso(volume, RESERVED, files)
    return disk


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("loader", "efi", "kernel", "config", "output"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--hello", type=Path)
    parser.add_argument("--sketch", type=Path)
    parser.add_argument("--autoexec", type=Path)
    parser.add_argument("--iso", action="store_true")
    args = parser.parse_args()
    image = build(*(p.read_bytes() for p in (args.loader, args.efi, args.kernel, args.config)),
                  hello=args.hello.read_bytes() if args.hello else None,
                  sketch=args.sketch.read_bytes() if args.sketch else None,
                  autoexec=(args.autoexec.read_bytes() or None) if args.autoexec else None,
                  iso=args.iso)
    args.output.write_bytes(image)
