# EFI64-DOS Boot image tools

The [disk builder](make_boot_disk.py) packages a FAT16 boot disk. The [ISO builder](make_boot_iso.py) adds BIOS and UEFI El Torito entries. Local guest files in `esp/`, firmware, and generated images are excluded from this repository.

## Workspace build

This repository is part of the [EFI64-DOS organization](https://github.com/EFI64-DOS). Follow the [workspace clone instructions](https://github.com/EFI64-DOS/system#clone-the-workspace) and [build prerequisites](https://github.com/EFI64-DOS/system#build). Keep `qemu/` alongside `system/` and run the following commands from their parent directory.

```sh
cmake -S system -B cmake-build-debug -G Ninja \
  -DCMAKE_TOOLCHAIN_FILE="$PWD/system/x86_64-efi-toolchain.cmake"
cmake --build cmake-build-debug --target bootdisk bootiso -j4
```

## License

Original EFI64-DOS contributions use [GPL-2.0-only](LICENSE).
