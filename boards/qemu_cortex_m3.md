## QEMU Cortex M3 Documentation

The Zephyr QEMU Cortex M3 board is very limited but usable
for basic testing. It is used by CI, so that can show some
hints for how to use the machine, see
[scripts/run_qemu_ci.py](../scripts/run_qemu_ci.py).

### Building

QEMU does not use sysbuild.

```
cd wallabmc
west build -p always -b qemu_cortex_m3
```

### SD card writer

The overlay gives the machine a RAM disk of four sectors as its SD card
slot, on a host rail of its own beside a host reset line, neither of
which drives anything, so that CI runs the writer's jobs that need no
image: the rail held up with the host in reset, the card probed, the
slot held and the host kept off meanwhile.
[The SD card writer](../docs/sd-card.md) describes the writer, and its
section [Testing the card writer](../docs/sd-card.md#testing-the-card-writer)
lists the tests.

An image comes over HTTP, and the CI image has no HTTP server.
[scripts/run_qemu_sd.py](../scripts/run_qemu_sd.py) writes the RAM disk
through the writer's HTTP endpoints, on an image built for it, which
fits the Redfish server into the machine's 64 KB of RAM:

```
west build -p always -b qemu_cortex_m3 -- -DCONFIG_REDFISH=y \
    -DCONFIG_APP_HTTPS=n -DCONFIG_PSA_CRYPTO=y \
    '-DCONFIG_DEFAULT_ADMIN_PASSWORD="testpw"' -DCONFIG_NET_MAX_CONTEXTS=10 \
    -DCONFIG_NET_BUF_RX_COUNT=20 -DCONFIG_NET_BUF_TX_COUNT=20 \
    -DCONFIG_SHELL_BACKEND_TELNET=n -DCONFIG_SHELL_TELNET_SUPPORT_COMMAND=n \
    -DCONFIG_MAIN_STACK_SIZE=3072
scripts/run_qemu_sd.py build/zephyr/zephyr.elf
```

The run needs `qemu-system-arm` and the host's port 8080 free, so one
run at a time. It tests HTTP/2 with frames of its own, and with curl
installed also as curl speaks it. `-v` prints the BMC's console at the
end.

That image has no TLS, for which the machine has no room: the upload
has not run over HTTPS here.

CI does not build that image or run that test.
