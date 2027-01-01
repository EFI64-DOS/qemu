"""Create a new dual-firmware disk image without mounting or editing the ESP."""
import argparse
import os
import re
import subprocess
import tempfile
import plistlib
from pathlib import Path
from struct import pack, pack_into

SECTOR = 512
START = 2048
SIZE = 32768
FAT = 128
# The BIOS reads 48 sectors after the boot sector (see legacy/bios.asm).
# Reserve the same space inside the volume for partition-relative USB boot.
RESERVED = 49
ROOT = RESERVED + 2 * FAT
DATA = ROOT + 32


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
            any(not part or len(part) > 55 or part.endswith((" ", ".")) for part in path[1:].split("/"))):
        raise ValueError("Expected an absolute EFS path")


def boot_tree(efi, config, direct=False, quiet=False):
    settings = plistlib.loads(config)
    if not isinstance(settings, dict) or not {"KernelPath"} <= set(settings) <= {"KernelPath", "Entries"}:
        raise ValueError("Expected KernelPath and optional Entries")
    if direct:
        settings["Entries"] = [{"Title": "EFI64-DOS"}]
        if quiet:
            settings["Entries"][0]["Commands"] = ["quiet"]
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
    return root, path


def userland_paths():
    root = Path(__file__).resolve().parents[1]
    commands = ["sh", "bash", "awk", "type"]
    for catalog in ("gnu/coreutils/commands.txt", "system/utils/tools/commands.txt"):
        commands.extend((root / catalog).read_text().splitlines())
    if len(set(commands)) != len(commands) or not all(re.fullmatch("[a-z0-9]+", cmd) for cmd in commands):
        raise ValueError("Invalid userland command list")
    return [f"/bin/{cmd}.exe" for cmd in commands]


def init_paths(tree):
    return [line.strip().strip('",') for line in (tree / "include/files.inc").read_text().splitlines() if line.strip()]


def installation_list(paths, manifest, init_tree):
    """Resolve the media profile against the exact EFS names being packaged."""
    validate_text(paths[0], 253)
    lines = [paths[0]]
    seen = {paths[0].upper(), "/INSTALL.LST"}
    # Keep this explicit and before Userland. Older online updaters expand
    # Userland using their own executable list and need the library first.
    for path in ("/usr/lib64/libcommands1.dynll", "/usr/lib64/libz.dynll", "/usr/lib64/libpax1.dynll",
                 "/bin/tar.exe", "/bin/pax.exe", "/bin/cpio.exe"):
        if path not in paths:
            raise ValueError(f"Missing system dependency {path}")
        lines.append("! " + path)
        seen.add(path.upper())
    lines.extend(["! Userland", "! runit", "! /usr/bin/SETUP.EXE"])
    for required in userland_paths() + init_paths(init_tree) + ["/usr/bin/SETUP.EXE"]:
        if required not in paths:
            raise ValueError(f"Missing system program {required}")
        seen.add(required.upper())
    if "/bin/TCC.EXE" in paths:
        for dep in ("/usr/share/SDK-LICENSE.txt", "/usr/include/zlib.h",
                    "/usr/include/zconf.h", "/usr/lib/pkgconfig/zlib.pc"):
            if dep not in paths:
                raise ValueError(f"Missing SDK dependency {dep}")
            seen.add(dep.upper())
    if "/bin/OPENSSL.EXE" in paths:
        for lib in ("/usr/lib64/libssl.dynll", "/usr/lib64/libcrypto.dynll"):
            if lib not in paths:
                raise ValueError(f"Missing OpenSSL dependency {lib}")
            seen.add(lib.upper())
    if manifest is None:
        profile = ["+ " + p for p in paths[1:] if p.upper() not in seen]
    else:
        profile = manifest.read_text(encoding="ascii").splitlines()
    for line in profile:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        optional = line.startswith("?")
        if optional:
            line = line[1:]
        if line[:2] not in ("+ ", "- ", "! ", "@ "):
            raise ValueError(f"Expected +, -, @ or ! before installer path: {line}")
        path = line[2:]
        # Accept root-level app names in older local media profiles.
        if path.upper().endswith(".EXE") and path.count("/") == 1 and path.startswith("/"):
            path = "/bin" + path
            line = line[:2] + path
        validate_path(path)
        if path.upper() in seen:
            raise ValueError(f"Duplicate installation path {path}")
        seen.add(path.upper())
        if line.startswith("@ "):
            if path in paths or optional:
                raise ValueError(f"Remote entry must be absent from the medium: {path}")
        elif path not in paths:
            if optional:
                continue
            raise ValueError(f"Missing installer input {path}")
        lines.append(line)
    result = ("\n".join(lines) + "\n").encode("ascii")
    if len(lines) > 96 or len(result) > 4096 or any(len(line) > 255 for line in lines):
        raise ValueError("Installation list exceeds installer limits")
    return result


def kernel_volume(tool, path, kernel, blocks, files, manifest, init_tree, extra_tree, iso, direct=False, aliases_enabled=False):
    with tempfile.TemporaryDirectory() as tmp:
        image = Path(tmp) / "kernel.efs"
        source = Path(tmp) / "kernel"
        source.write_bytes(kernel)
        # The El Torito boot volume is read-only and limited to 65535 sectors.
        inodes = 32768 if extra_tree and blocks >= 131072 else 8192 if extra_tree else 1024 if blocks >= 131072 else 512 if iso or blocks >= 16384 else 256
        subprocess.run([tool, "mkfs-compact" if iso else "mkfs", image,
                        str(blocks), str(inodes)], check=True)
        directories = ["/tmp", "/usr", "/usr/bin", "/usr/include", "/usr/lib", "/usr/lib64", "/usr/local", "/usr/local/include",
                       "/usr/local/lib", "/usr/local/lib64", "/bin"]
        directories.extend(["/usr/lib/pkgconfig", "/usr/include/pkgconf", "/usr/include/pkgconf/libpkgconf"])
        directories.extend(["/etc","/etc/ssl","/etc/ssl/certs","/etc/runit","/etc/service","/etc/service/tty1"])
        if "bin/SYSTEMD.EXE" in files:
            directories.extend(["/etc/systemd", "/etc/systemd/system", "/etc/systemd/network"])
        if any(name.startswith("usr/share/") for name in files):
            directories.append("/usr/share")
        for folder in ("usr/include/fuse3", "usr/share/fuse3"):
            if any(name.startswith(folder + "/") for name in files):
                directories.append("/" + folder)
        if "usr/bin/rustc.exe" in files:
            directories.extend(["/usr/lib/rustlib", "/usr/lib/rustlib/x86_64-unknown-efi64dos",
                                "/usr/lib/rustlib/x86_64-unknown-efi64dos/lib"])
        for directory in directories:
            subprocess.run([tool, "mkdir", image, directory], check=True)
        for name in ("include", "lib", "lib64"):
            subprocess.run([tool, "symlink", image, "usr/" + name, "/" + name], check=True)
        directory = ""
        for part in path[1:].split("/")[:-1]:
            directory += "/" + part
            if directory not in directories:
                subprocess.run([tool, "mkdir", image, directory], check=True)
        subprocess.run([tool, "put", image, source, path], check=True)
        # Only writable development images may enroll a first root password.
        # The marker is never in INSTALL.LST or copied to installed systems.
        if not iso:
            source.write_bytes(b"developer console\n")
            subprocess.run([tool, "put", image, source, "/etc/dev-enroll"], check=True)
        paths = [path]
        aliases = {}
        for name, contents in files.items():
            if contents is None:
                continue
            if name.upper() in {p[1:].upper() for p in paths} or name.upper() == "INSTALL.LST":
                raise ValueError(f"Duplicate system file {name}")
            validate_path("/" + name)
            # Immutable installation media can share identical command images.
            if (iso or aliases_enabled) and name.startswith("bin/") and name.lower().endswith(".exe"):
                if contents in aliases:
                    subprocess.run([tool, "link", image, aliases[contents], "/" + name], check=True)
                    paths.append("/" + name)
                    continue
                aliases[contents] = "/" + name
            source.write_bytes(contents)
            action = "put-exec" if contents.startswith(b"\x7fELF") else "put"
            if name == "etc/sudoers":
                action = "put-0440"
            subprocess.run([tool, action, image, source, "/" + name], check=True)
            paths.append("/" + name)
        if not direct:
            source.write_bytes(installation_list(paths, manifest, init_tree))
            subprocess.run([tool, "put", image, source, "/INSTALL.LST"], check=True)
        # Development tools are outside the install manifest.
        if extra_tree:
            existing = {d.lower() for d in directories + paths}
            existing.update(("/lib", "/lib64", "/include", "/etc/dev-enroll", "/install.lst"))
            trees = extra_tree if isinstance(extra_tree, list) else [extra_tree]
            for tree in trees:
                if not tree.is_dir():
                    raise ValueError(f"Missing guest filesystem tree {tree}")
            for extra_tree, entry in ((t, p) for t in trees for p in sorted(t.rglob("*"))):
                dest = "/" + entry.relative_to(extra_tree).as_posix()
                if entry.is_symlink() and not entry.resolve().is_relative_to(extra_tree.resolve()):
                    raise ValueError(f"Guest symlink escapes local tree: {entry}")
                validate_path(dest)
                if entry.is_dir():
                    if dest.lower() not in existing:
                        subprocess.run([tool, "mkdir", image, dest], check=True)
                elif dest == "/usr/lib/ld-musl-x86_64.so.1" and files.get(dest[1:]) == entry.read_bytes():
                    continue
                elif dest.lower() in existing:
                    raise ValueError(f"Duplicate development file {dest}")
                else:
                    with entry.open("rb") as payload:
                        elf = payload.read(4) == b"\x7fELF"
                    action = "put-exec" if elf and entry.stat().st_mode & 0o111 else "put"
                    subprocess.run([tool, action, image, entry, dest], check=True)
                existing.add(dest.lower())
        # The loaders pass this volume identifier to the kernel to select C:.
        with image.open("r+b") as f:
            f.seek(64)
            f.write(pack("<I", int.from_bytes(os.urandom(4), "little") or 1))
        return image.read_bytes()


def build(loader, efi, kernel, config, hello=None, sketch=None, iso=False, efsctl="efsctl", apps=None, manifest=None, usr_bin=None, *, shell, setup, init_tree, native_rust=None, extra_tree=None, source_mib=None, compact_esp=False, quiet=False, image_aliases=False, systemd_default=False):
    if (len(loader) > RESERVED * SECTOR or loader[432:440] != b"EFI64BL1" or
            loader[510:516] != b"\x55\xaaE64S" or any(loader[3:90])):
        raise ValueError("Invalid BIOS loader")
    # The EFI El Torito catalog has a 16-bit sector count.
    # Keep at least 4085 FAT16 data clusters. Give the remaining sectors to
    # EFS so the development ISO can include both providers and bundled apps.
    sectors_per_cluster = 1 if iso or compact_esp else 2
    cluster_size = SECTOR * sectors_per_cluster
    size = 5120 if iso else 6144 if compact_esp else SIZE
    disk = bytearray((START + size) * SECTOR)
    disk[:len(loader)] = loader
    pack_into("<B3sB3sII", disk, 446, 0x80, b"\x20\x21\0", 0xef,
              b"\xfe\xff\xff", START, size)
    # CC1 alone exceeds the usual 64 MiB developer EFS partition.
    # Leave room for user files and new packages on writable test images.
    blocks = (0xffff - size) // 8 if iso else 16384
    if extra_tree:
        if iso:
            raise ValueError("Extra guest files require a developer disk")
        blocks = 32768
    if not iso and any(app.name.upper() == "CC1.EXE" for app in apps or []):
        blocks = 65536 if extra_tree else 40960
    if native_rust:
        if iso:
            raise ValueError("The native compiler requires a developer disk")
        blocks = 131072
    if source_mib is not None:
        if iso or setup or manifest or not 8 <= source_mib <= 2048:
            raise ValueError("Source images require 8..2048 MiB EFS and no Setup or ISO")
        blocks = source_mib * 256
    elif not setup:
        raise ValueError("Installer media need --setup")
    pack_into("<B3sB3sII", disk, 462, 0, bytes(3), 0xea, bytes(3), START+size, blocks*8)
    volume = memoryview(disk)[START * SECTOR:]
    pack_into("<4sII", volume, 446, b"EFS1", size, blocks)
    # USB firmware may start the active partition directly. Use the same
    # jump and first-stage code as the MBR, without its partition table.
    volume[:432] = loader[:432]
    volume[432:440] = b"EFI64VB1"
    volume[SECTOR:len(loader)] = loader[SECTOR:]
    pack_into("<3s8sHBHBHHBHHHII3BI11s8s", volume, 0,
              loader[:3], b"EFI64DOS", SECTOR, sectors_per_cluster, RESERVED, 2, 512,
              size, 0xf8, FAT, 63, 255, 0 if iso else START,
              0, 0x80, 0, 0x29,
              0x45464936, b"EFI64-DOS  ", b"FAT16   ")
    volume[510:512] = b"\x55\xaa"
    fat = bytearray(FAT * SECTOR)
    pack_into("<HH", fat, 0, 0xfff8, 0xffff)
    free = 2

    def store(contents):
        nonlocal free
        first = free
        free += (len(contents) + cluster_size - 1) // cluster_size
        if not contents or free - 2 > (size - DATA) // sectors_per_cluster:
            raise ValueError("Empty file or boot partition full")
        for cluster in range(first, free):
            pack_into("<H", fat, cluster * 2, cluster + 1 if cluster + 1 < free else 0xffff)
        start = DATA * SECTOR + (first - 2) * cluster_size
        volume[start:start + len(contents)] = contents
        return first

    def directory(children, parent=0, is_root=False):
        cluster = 0 if is_root else store(bytes(cluster_size))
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
        if len(entries) > cluster_size:
            raise ValueError("Directory too large")
        start = ROOT * SECTOR if is_root else DATA * SECTOR + (cluster - 2) * cluster_size
        volume[start:start + len(entries)] = entries
        return cluster

    root, path = boot_tree(efi, config, source_mib is not None, quiet)
    files = {"bin/HELLO.EXE": hello, "bin/SKETCH.EXE": sketch}
    files["bin/sh.exe"] = files["bin/bash.exe"] = shell.read_bytes()
    for item in init_paths(init_tree):
        if item.startswith("/etc/"):
            files[item[1:]] = (init_tree / item[1:]).read_bytes()
    if systemd_default:
        files["etc/init.conf"] = b"systemd\n"
    if setup:
        files["usr/bin/SETUP.EXE"] = setup.read_bytes()
    for app in apps or []:
        name = "bin/" + app.name if app.suffix.lower() == ".exe" else app.name
        if app.name == "login.defs":
            name = "etc/login.defs"
        elif app.name == "ld-musl-x86_64.so.1":
            name = "usr/lib/" + app.name
        elif app.name in ("SHADOW-LICENSE.txt", "PROCPS-LICENSE.txt"):
            name = "usr/share/" + app.name
        elif app.suffix == ".pc":
            name = "usr/lib/pkgconfig/" + app.name
        elif app.suffix == ".h" and app.parent.name == "libpkgconf":
            name = "usr/include/pkgconf/libpkgconf/" + app.name
        elif app.name in ("LGPL2.txt", "GPL2.txt") and "libfuse" in app.parts:
            name = "usr/share/fuse3/" + app.name
        elif app.suffix == ".h" and "libfuse" in app.parts:
            name = "usr/include/fuse3/" + app.name
        elif app.suffix == ".h":
            name = "usr/include/" + app.name
        elif app.suffix in (".a", ".dynll", ".so"):
            name = "usr/lib64/" + app.name
        if app.name in (usr_bin or ()) or app.name in ("git.exe", "git-remote-http.exe", "git-remote-https.exe", "pkgconf.exe", "pkg-config.exe"):
            name = "usr/bin/" + app.name
        if app.name == "ca-certificates.crt":
            name = "etc/ssl/certs/" + app.name
        if app.suffix.lower() == ".kd":
            name = "usr/lib/" + app.name
        if app.name in ("Chicago95.icn", "SDK-LICENSE.txt", "NASM-LICENSE.txt", "RUST-LICENSE.txt", "GIT-LICENSE.txt", "EPKG-LICENSE.txt"):
            name = "usr/share/" + app.name
        if files.get(name) is not None:
            raise ValueError(f"Duplicate application {app.name}")
        files[name] = app.read_bytes()
    if source_mib is not None and "bin/SUDO.EXE" in files:
        files["etc/sudoers"] = (b"Defaults pwfeedback\nDefaults lecture = once\n"
                                b"root ALL=(ALL:ALL) ALL\n%admin ALL=(ALL:ALL) ALL\n")
    if native_rust:
        for name in ("rustc.exe", "cargo.exe", "efi64dos-rust-link.exe"):
            files["usr/bin/" + name] = (native_rust / "usr/bin" / name).read_bytes()
        libs = native_rust / "usr/lib/rustlib/x86_64-unknown-efi64dos"
        for lib in sorted(libs.rglob("*")):
            if lib.is_file() and lib.suffix in (".obj", ".a", ".rlib", ".rmeta", ".json"):
                files[lib.relative_to(native_rust).as_posix()] = lib.read_bytes()
    if "bin/gawk.exe" in files:
        files["bin/awk.exe"] = files["bin/gawk.exe"]
    for bindir in ("bin/", "usr/bin/"):
        if bindir+"cat.exe" in files:
            files[bindir+"type.exe"] = files[bindir+"cat.exe"]
    if source_mib is not None:
        # Check a lower bound before invoking the per-file EFS writer.
        required = (len(kernel) + 4095) // 4096
        seen = set()
        for name, data in files.items():
            if data is None:
                continue
            if image_aliases and name.startswith("bin/") and name.lower().endswith(".exe"):
                if data in seen:
                    continue
                seen.add(data)
            required += (len(data) + 4095) // 4096
        if required >= blocks:
            raise SystemExit(f"Payload needs {required / 256:.1f} MiB before EFS metadata. "
                             "Increase CONFIG_EFS_MIB in menuconfig.")
    efs = kernel_volume(efsctl, path, kernel, blocks, files, manifest, init_tree, extra_tree, iso, source_mib is not None, image_aliases)
    directory(root, is_root=True)
    for sector in (RESERVED, RESERVED + FAT):
        volume[sector * SECTOR:(sector + FAT) * SECTOR] = fat
    if iso:
        from make_boot_iso import build_iso
        return build_iso(bytes(volume) + efs, RESERVED, {})
    return disk + efs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("loader", "efi", "kernel", "config", "output"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--setup", type=Path)
    parser.add_argument("--source-mib", type=int)
    for option in ("compact-esp", "quiet", "image-aliases", "systemd-default"):
        parser.add_argument("--"+option, action="store_true")
    parser.add_argument("--shell", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--usr-bin", action="append")
    parser.add_argument("--app", type=Path, action="append")
    parser.add_argument("--extra-tree", type=Path, action="append")
    parser.add_argument("--native-rust", type=Path)
    parser.add_argument("--hello", type=Path)
    parser.add_argument("--sketch", type=Path)
    parser.add_argument("--init-tree", type=Path, required=True)
    parser.add_argument("--iso", action="store_true")
    parser.add_argument("--efsctl", default="efsctl")
    args = parser.parse_args()
    image = build(*(p.read_bytes() for p in (args.loader, args.efi, args.kernel, args.config)),
                  hello=args.hello.read_bytes() if args.hello else None,
                  sketch=args.sketch.read_bytes() if args.sketch else None,
                  init_tree=args.init_tree, native_rust=args.native_rust, extra_tree=args.extra_tree, source_mib=args.source_mib,
                  quiet=args.quiet, compact_esp=args.compact_esp, image_aliases=args.image_aliases, systemd_default=args.systemd_default,
                  iso=args.iso, efsctl=args.efsctl, usr_bin=args.usr_bin, apps=args.app, manifest=args.manifest, shell=args.shell, setup=args.setup)
    with tempfile.NamedTemporaryFile(dir=args.output.parent, delete=False) as output:
        try:
            output.write(image)
            output.close()
            os.replace(output.name, args.output)
        finally:
            Path(output.name).unlink(missing_ok=True)
