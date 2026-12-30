# Firmware signing keys

On boards that use MCUboot, the bootloader checks a signature on the
application before it starts it, and before it installs an image uploaded as
an [online firmware update](../README.md#online-firmware-updates).

The commands are run from the `wallabmc` directory of the workspace, as the
build commands in the board documentation are, with `nucleo_f767zi` as the
board.

## How signing works

- The signature is ECDSA P-256 over the SHA-256 digest of the image. The P550
  MCU build is the exception: its MCUboot doesn't check a signature, and
  nothing here applies to it.
- Ed25519 signatures are also supported, with
  `-DSB_CONFIG_BOOT_SIGNATURE_TYPE_ED25519=y` and a key generated with
  `-t ed25519`. They are quicker to check at boot, but MCUboot grows from
  about 24 KiB to 35 KiB, which doesn't fit the 32 KiB bootloader partition
  of the Nucleo F767ZI build.
- MCUboot is built with the public key inside it. It runs an application only
  if the application is signed with the matching private key. A bootloader
  that is already on a board keeps its key: only flashing MCUboot again
  changes it, and an online update doesn't do that.
- The key is named by `SB_CONFIG_BOOT_SIGNATURE_KEY_FILE`. The build takes
  the public key for MCUboot from that file, and signs the application with
  the private key in it, making `build/wallabmc/zephyr/zephyr.signed.hex`
  and `zephyr.signed.bin`.
- With no key named, the build makes one, in
  `build/Kconfig/mcuboot-generated-ecdsa-p256.pem`, and says so:

      MCUboot is using a signing key generated for this build directory.

  That key lasts as long as the build directory. `west build -p`, or removing
  `build`, makes a new one. The application from the new build then doesn't
  start under a bootloader from the old one, which reports `Image in the
  primary slot is not valid!` on the console, and a board in the field
  refuses the new build as an update.

So a board that is to take updates needs a key that outlives the build
directory.

## A key file outside the build directory

Make the key once. Anywhere outside the workspace's build directories will
do, for example:

    (umask 077 && mkdir -p ~/.config/wallabmc &&
     python3 ../bootloader/mcuboot/scripts/imgtool.py keygen -t ecdsa-p256 -k ~/.config/wallabmc/signing-key.pem)

The `umask` makes the directory and the key readable only by you from the
moment they are created.

To carry on with the key a build directory already has, because boards are
running its bootloader, copy that one out instead, before the next pristine
build removes it:

    install -d -m 700 ~/.config/wallabmc
    install -m 600 build/Kconfig/mcuboot-generated-ecdsa-p256.pem ~/.config/wallabmc/signing-key.pem

Then name the key in each build, by its full path:

    west build -p --sysbuild -b nucleo_f767zi -- -DSB_CONFIG_BOOT_SIGNATURE_KEY_FILE='"/home/you/.config/wallabmc/signing-key.pem"'

- The path has to be absolute. `~` isn't expanded, and MCUboot and the
  application look for a relative path in different places.
- Both sets of quotes are needed: the inner pair is part of the value.
- Changing the key of an existing build directory needs a pristine build
  (`-p`), and MCUboot flashed again along with the application.

To have every build in the workspace use the key without naming it each
time, put the option in the workspace's west configuration. Here there are
three levels of quotes:

    west config build.cmake-args -- "-DSB_CONFIG_BOOT_SIGNATURE_KEY_FILE='\"/home/you/.config/wallabmc/signing-key.pem\"'"

`west config -d build.cmake-args` removes it again.

### Checking which key was used

The build prints the "generated for this build directory" notice only when
it is using a generated key. To check an image against a key:

    python3 ../bootloader/mcuboot/scripts/imgtool.py verify -k ~/.config/wallabmc/signing-key.pem build/wallabmc/zephyr/zephyr.signed.bin

This prints `Image was correctly validated`, or `No signature found for the
given key`.

### Looking after the key file

- Anyone who can read the file can sign firmware that your boards will run
  and accept as an update. It isn't encrypted.
- Keep a copy somewhere else. If the key is lost, boards running its
  bootloader can no longer be updated online: each needs a new MCUboot
  flashed over USB (JTAG/SWD or the embedded ST-Link programmer on Nucleo).
- Builds in CI use a generated key, which is thrown away with the build
  directory, so their images suit only a board flashed in full from the same
  run.
