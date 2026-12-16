# Software bill of materials

WallaBMC firmware images contain code from Zephyr and its modules as well as
WallaBMC itself, see [NOTICE](../NOTICE). Which code is included depends on the
board and configuration. To list exactly which files are in a particular build,
with their licenses and copyright notices, generate an SPDX software bill of
materials (SBOM) with `west spdx`.

## Generating it

The build has to be configured with `CONFIG_BUILD_OUTPUT_META`, which makes it
request the CMake file API reply `west spdx` reads. It doesn't change the
image. For a sysbuild board, enable it for both images:

```
west build --sysbuild -b nucleo_f767zi -- \
    -DCONFIG_BUILD_OUTPUT_META=y -Dmcuboot_CONFIG_BUILD_OUTPUT_META=y
west spdx -d build/wallabmc
west spdx -d build/mcuboot
```

For a board built without sysbuild, add `-- -DCONFIG_BUILD_OUTPUT_META=y` to
the build and run `west spdx -d build`.

`west spdx` finds licenses with the `reuse` Python package. Install the version
from Zephyr's `scripts/requirements.txt`. With other versions it may fail to
read them, and report the license of many files, including all of Zephyr's, as
`NONE` without failing.

## What it contains

The documents are written to `spdx/` in each build directory, in SPDX 2.3
tag-value format (`--spdx-version 3.0` gives JSON-LD instead):

| File | Contents |
|---|---|
| `app.spdx` | WallaBMC source files compiled into the image |
| `zephyr.spdx` | Source files compiled from Zephyr and each module, eg. hal_stm32, mbedtls, tf-psa-crypto, mcuboot |
| `build.spdx` | Build outputs, eg. libraries and `zephyr.elf`, and the source files each was built from |
| `modules-deps.spdx` | Every west project in the manifest, built or not, with its version, git revision, package URL and CPE |

Each source file is listed with its hashes, the license identifiers found in it
and its copyright notices.

## Limitations

- It lists the files that were compiled, even if the linker then discarded
  all their code.
- Licenses are only found where a file declares them in SPDX or REUSE form.
  Files with only a license text in their header, eg. TinyCrypt in MCUboot,
  are listed as `NONE`, but their copyright notices are still recorded.
- The C library, picolibc, comes prebuilt in the Zephyr SDK and isn't covered.
  Its license is in the SDK under `gnu/<toolchain>/share/licenses/picolibc/`.
- It describes `zephyr.elf`, not the binaries derived from it such as
  `zephyr.signed.bin`.

## In CI

On `main`, CI generates the SBOM for each sysbuild board, for both the wallabmc
and mcuboot images, and uploads it as the `wallabmc-sbom-<board>` artefact
alongside the firmware.

The namespace of each document identifies the build it describes, eg.

```
https://github.com/tenstorrent-riscv-software/wallabmc/sbom/<commit>/<run>-<attempt>/<board>/<image>/zephyr
```

where `<run>` and `<attempt>` identify the GitHub Actions workflow run.
