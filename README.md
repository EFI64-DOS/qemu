# EFI64-DOS Boot image tools

The [disk builder](make_boot_disk.py) packages a FAT16 ESP and a separate EFS1 system partition. The generated MBR uses type `0xEA` for EFS, beginning at LBA 34816. The disk and ISO targets build the host `efsctl` tool from the sibling [efs](https://github.com/EFI64-DOS/efs) checkout. When running the Python builder directly, supply `--shell /path/to/sh.exe --setup /path/to/SETUP.EXE` and either pass `--efsctl /path/to/efsctl` or put efsctl on PATH. Pass the executables in `gnu/coreutils/commands.txt` and `system/utils/tools/commands.txt` with repeated `--app` options. The builder installs Bash under sh.exe and bash.exe, Awk under gawk.exe and awk.exe and the maintenance program at `/usr/bin/SETUP.EXE`. The [ISO builder](make_boot_iso.py) adds BIOS and UEFI El Torito entries. Local guest files in `esp/`, firmware, and generated images are excluded from this repository.

## Workspace build

This repository is part of the [EFI64-DOS organization](https://github.com/EFI64-DOS). Follow the [workspace clone instructions](https://github.com/EFI64-DOS/system#clone-the-workspace) and [build prerequisites](https://github.com/EFI64-DOS/system#build). Keep `qemu/` alongside `system/` and run the following commands from their parent directory.

```sh
cmake -S system -B cmake-build-debug -G Ninja \
  -DCMAKE_TOOLCHAIN_FILE="$PWD/system/x86_64-efi-toolchain.cmake"
cmake --build cmake-build-debug --target bootdisk bootiso -j4
```

## Check EFS in QEMU

Boot a copy of `efi64dos.img` without snapshot mode. Select the DOS prompt. Verify that `dir C:\` lists `KERNEL.EXE` and that `ls /bin` lists the bundled programs. Run `copy C:\etc\runit\1 C:\CHECK.TXT`, restart the same disk, then run `type C:\CHECK.TXT`. The ESP should contain only `EFI/BOOT/BOOTX64.EFI` and `blcfg.plist`. Stop the VM before using [efsfuse](https://github.com/EFI64-DOS/efs#mount-an-image-with-fuse).

The ISO exposes its embedded EFS volume as read-only `C:`. See the [installer guide](https://github.com/EFI64-DOS/system#install-efi64-dos) for a QEMU installation on a second disk.

## License

Original EFI64-DOS contributions use [GPL-2.0-only OR GPL-3.0-or-later](LICENSE).
