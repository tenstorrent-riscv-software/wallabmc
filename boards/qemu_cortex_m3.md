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
slot. It also gives the slot a host rail and the host a reset line.
Neither line drives anything. With them CI runs the writer's jobs that
need no card image, a probe and a hold. In each job the rail is held up
with the host in reset, and host power on is refused.
[The SD card writer](../docs/sd-card.md) describes the writer, and its
section [Testing the card writer](../docs/sd-card.md#testing-the-card-writer)
lists the tests.

A card image comes over HTTP, and the build that CI tests has no HTTP
server. [scripts/run_qemu_sd.py](../scripts/run_qemu_sd.py) writes the
RAM disk through the writer's HTTP endpoints. It needs a build of its
own, which fits the Redfish server into the machine's 64 KB of RAM:

```
west build -p always -b qemu_cortex_m3 -- -DCONFIG_REDFISH=y \
    -DCONFIG_APP_HTTPS=n -DCONFIG_PSA_CRYPTO=y \
    -DCONFIG_HTTP_SERVER_MAX_CLIENTS=4 \
    '-DCONFIG_DEFAULT_ADMIN_PASSWORD="testpw"' -DCONFIG_NET_MAX_CONTEXTS=10 \
    -DCONFIG_NET_BUF_RX_COUNT=20 -DCONFIG_NET_BUF_TX_COUNT=20 \
    -DCONFIG_SHELL_BACKEND_TELNET=n -DCONFIG_SHELL_TELNET_SUPPORT_COMMAND=n \
    -DCONFIG_MAIN_STACK_SIZE=3072 -DCONFIG_NET_LOG=y \
    -DCONFIG_NET_HTTP_SERVER_LOG_LEVEL_WRN=y
scripts/run_qemu_sd.py build/zephyr/zephyr.elf
```

`CONFIG_HTTP_SERVER_MAX_CLIENTS=4` gives the web server a client slot
for each client that a service accepts at a time (`N_HTTP_CLIENTS` in
`Kconfig`). `Kconfig` sets it only for a build with the web UI, and
with fewer slots Zephyr stops the build.

The last two options build the web server's warnings in: the test looks
for one of them. The run needs `qemu-system-arm` and port 8080 of this
computer free, so only one run at a time is possible. It tests HTTP/2
with frames that it makes itself and, if curl is installed, with curl.
`-v` prints the BMC's console at the end.

That build has no TLS, because the machine has no room for it. So this
test does not send a card image over HTTPS.

CI does not make that build or run that test.
