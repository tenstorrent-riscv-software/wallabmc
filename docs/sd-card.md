# The SD card writer

The BMC can write a raw image to the host's SD card while the host is
off. This page describes how to write an image, what the BMC does
meanwhile, the hexdump shell command, the HTTP endpoints, the boards
that have a slot and the tests.

- To write a card you only need the command in the README:
  [Writing an SD card](../README.md#writing-an-sd-card).
- To validate the SD card slot of a new Atlantis SLT board at
  bring-up, see [sd-slt.md](sd-slt.md).

## Writing an image

```
scripts/sd-write.py -k BMC os.img
```

[sd-write.py](../scripts/sd-write.py) sends the image to the BMC, waits
for the BMC to read the card back and compares the result with the
image. The host must be off. Everything on the card is overwritten.

| Part of the command | Meaning |
| --- | --- |
| `-k`, or `--insecure` | Reach the BMC insecurely: over http, which sends the password in the clear, or over https with its self-signed certificate accepted |
| `--cafile ca.pem` | Check the BMC's certificate against the CA certificate in `ca.pem` instead |
| `-p PASSWORD` | The BMC's admin password. Without it the tool takes `$WALLABMC_PASSWORD`, and asks for the password if that is not set |
| `--password-file FILE` | Read the password from `FILE` instead |
| `BMC` | The BMC's address. A BMC that serves no HTTPS is taken as http, which needs `-k` as the password then crosses the network in the clear |
| `os.img` | The raw image |
| `--pieces BYTES` | Send the image in requests of at most `BYTES` each, as a browser has to. One request is faster |

The tool prints the image's size and CRC-32, then, on a terminal, how
far the upload and the read-back are. Its last line is `ok, crc32 <crc>`
with the same CRC-32.

The BMC shell has the commands that need no image:

| Command | What it does |
| --- | --- |
| `sd status` | Shows progress and the last result |
| `sd probe` | Checks that a card answers, without writing to it |
| `sd hold [seconds]` | In the board validation build only ([board-test.md](board-test.md)): powers the slot and leaves the card alone, so that the board can be measured. It holds the slot for 60 s, or for the number of seconds given (600 at most) |
| `sd fill BYTES PATTERN [SEED]` | In the board validation build only: a write whose image the BMC makes itself, so that no image is sent. `PATTERN` is two hex digits for that byte throughout, `walking` for 11 22 44 88 over and over, or `random` or `named` with a decimal `SEED`; `named` is `random` with a header in its first sector that `scripts/bringup/test-sd.py --check-card` reads. It returns once the job writes; `sd status` follows it, with the CRC-32 at the end, as for an image. `test_data()` in `scripts/bringup/test-sd.py` makes the same bytes, which `scripts/bringup/run_test_data_selftest.py` checks |
| `sd abort` | Stops a job |
| `hexdump sd OFFSET [BYTES]` | Shows bytes of the card in hex: see [The hexdump command](#the-hexdump-command) |
| `hexdump write sd OFFSET COUNT DIGITS` | Writes up to 128 bytes to the card: see [The hexdump command](#the-hexdump-command) |

## What the BMC does during a write

- **It keeps the host off.** A write starts only while the host is
  off, and host power on is refused until the write is over.
- **It keeps the boot flash writer out.** The BMC lends host hardware
  to one job at a time. In an image that has both writers, a job of
  the boot flash writer is refused while the card writer has a job,
  and the other way round.
- **It powers the slot if the slot needs that.** A slot that has no
  power while the host is off lists the host rails that feed it. The
  BMC brings them up, with the host held in reset, for as long as it
  has the slot. Host power off is refused meanwhile, because it would
  cut the slot's power.
- **It writes sector 0 last.** Sector 0 is the MBR, or the protective
  MBR of a GPT image. The start of the image goes to the card with
  sector 0 zeroed, and sector 0 gets its content last, after the
  read-back. So a card that holds part of an image has zeros in
  sector 0, also when the write failed or was aborted during the
  read-back. A write that ends before the BMC has written anything,
  such as an upload that is cut in its first bytes, leaves the card
  as it was.
- **It reads the card back.** After the last byte the BMC reads the
  whole image back and compares its CRC-32 with that of the bytes it
  received. Then it writes sector 0 and reads that back as well.
- **It makes the sender wait for the card.** The web server has one
  thread. That thread hands each part of the image to the writer and
  waits while the card is busy, 5 s at most. It answers other requests
  between two parts.
- **It keeps buffers free for other connections.** The connection
  that brings an image gets a smaller TCP receive window than the
  BMC's other connections, so that an image that waits for the card
  does not use up the network buffers.

## When a write fails or stalls

A job that failed has `"result":"failed"` in `GET /sd`, and the reason
in `"error"`. `sd status` shows the same.

| `"error"` | What went wrong |
| --- | --- |
| `slot power failed` | A rail that the slot needs did not come up |
| `slot power not released` | At the end of the job the BMC could not take a host rail down, and a rail of the slot may still be up. Run `power off` in the BMC shell, or send the Redfish action `ComputerSystem.Reset` with the type `ForceOff`: either tries again to take the rails down. `power off` prints `power off failed` if it could not. Until a power off has worked the BMC refuses host power on and turns every job down as if the host were on. Then run the job again. This error takes the place of the job's own result, so the status does not show how the job itself ended: if a write had ended well, the card holds the whole image, sector 0 included |
| `no card` | Card detect says that the slot is empty |
| `card init failed` | No card answered |
| `unsupported sector size` | The card does not have sectors of 512 bytes |
| `image larger than card` | As it says |
| `read failed`, `write failed` | A transfer to or from the card failed |
| `verify mismatch` | The card read back differently from what was received |
| `upload ended early` | The sender's connection closed before the image was complete. The web server also closes a connection that sends nothing for 30 s (10 s in a build without the web UI). The BMC gives the same error after it gave an upload up because the card took no data for 5 s (answer 500), and after a request whose body was shorter than its `Content-Length` (answer 400) |
| `upload stalled` | No data for 60 s: the next piece of an image in pieces did not come |
| `aborted` | `sd abort` |
| `beyond the end of the card` | A `hexdump` command asked for bytes that the card does not have |
| `unstable read` | `hexdump write` read a sector twice before changing it, and the two reads differed. That sector was not written |
| `sector written, read back failed` | `hexdump write` wrote a sector and could not read it back to check it |
| `given up` | `hexdump write` had stopped waiting for the card, and its job then wrote nothing more |
| `slot mux held`, `slot mux not routed` | The BMC could not turn the slot's mux to itself: something else holds it, or setting its select lines failed |

`sd status` and `GET /sd` say that a job has stalled when it has not
moved for 15 s. The cause is a card that stopped answering. The SD
controller gives up after some minutes and the job then fails. If the
job is still stalled after that, only a reset of the BMC gives the
slot back: `bmc reboot` in its shell, the Redfish action
`Manager.Reset`, or the board's reset button.

## The hexdump command

`hexdump sd OFFSET [BYTES]` in the BMC shell shows bytes of the card in
hex: `BYTES` of them from byte `OFFSET` on, 256 at most, and 256 if
`BYTES` is not given. Both numbers are decimal, or hexadecimal with
`0x`. A number with a leading 0 is refused, so that none is read as
octal.

```
uart:~$ hexdump sd 0x1f0 16
sd: 16 bytes at 0x1f0
0x000001f0: 00 00 00 00 00 00 00 00  00 00 00 00 00 00 00 00 |........ ........|
```

Each line begins with the offset of its first byte.

- **A dump is a job of the writer**, as a probe is. The host must be
  off, host power on is refused meanwhile, and a slot that needs power
  gets it for the job. The command is turned down while another job
  has the slot, and with `host power operation in progress` while the
  boot flash writer has a job. After a dump `sd status` shows
  `last job: hexdump ok`, or why the job failed, and `sd abort` stops
  a dump as it stops any job.
- **A dump can start anywhere** and can run from one sector into the
  next. A sector is 512 bytes. A dump of bytes that the card does not
  have fails with `beyond the end of the card`: near the end of the
  card, give `BYTES`.
- **The command waits 30 s for the card.** If the card has not
  answered by then, the command prints `still running, see sd status`
  and returns. The job runs on, and `sd status` says whether it has
  stalled:
  [When a write fails or stalls](#when-a-write-fails-or-stalls) says
  what becomes of it.
- **Whoever can type in the BMC shell can read the host's card.** The
  shell of the web UI needs the admin login, the serial console needs
  none: see
  [Where the shell is available](https-certificates.md#where-the-shell-is-available).
  A build with `CONFIG_APP_HEXDUMP=n` has no `hexdump` command.
- **No board has run the command.** It has run on `qemu_cortex_m3`
  only, over a RAM disk.

`hexdump write sd OFFSET COUNT DIGITS` writes `COUNT` bytes to the card
from byte `OFFSET` on, 128 at most, reads them back and shows them.
`DIGITS` are the bytes, two hex digits each, in the order in which the
card stores them. They have no `0x`, and blanks between the bytes are
allowed:

```
uart:~$ hexdump write sd 0x1fe 2 55aa
sd: wrote 2 bytes at 0x1fe
0x000001fe: 55 aa                                            |U.               |
```

**The bytes go to the host's card at once, and the command does not
show what they replace.** Dump the place first. A line of that dump
undoes the change when it is typed back: `hexdump write sd`, the
line's offset without its colon, the number of its bytes, and the
bytes without the text between the bars. For the dump above:

```
uart:~$ hexdump write sd 0x000001f0 16 00 00 00 00 00 00 00 00  00 00 00 00 00 00 00 00
```

The count must be there. Without it the BMC takes the line's first
byte for the count, and writes the line if the two happen to agree.

- **A write is a job too**, with all that the list above says of a
  dump: whoever can type in the BMC shell can change the host's card.
  `sd abort` is acted on before a sector is written. A sector that is
  being written is finished and checked first, so `aborted` means that
  the last sector of the write was not written: of bytes in two
  sectors, the first may be.
- **Only the bytes given change, but whole sectors are written.** For
  each sector that has some of the bytes, the BMC reads the sector
  twice, changes it, writes it, reads it back and compares all of it.
  The rest of the sector goes back as it was read, so `unstable read`
  means that the two reads differed and that the sector was not
  written. `verify mismatch` means that the sector read back
  differently. For both the BMC's log names the sector. What a loss
  of power during the write leaves in that sector depends on the card.
- **Bytes in two sectors are written one sector after the other.** If
  the first sector fails, the second is left as it was. If the second
  fails, the first is written. `sector written, read back failed`
  means that a sector was written and could not be checked. After any
  failure, dump the place to see what the card holds.
- **A line must have as many bytes as `COUNT` says.** One with fewer
  or more is refused, and nothing is written. That catches a line that
  lost its end: the shell keeps 319 characters of a line and silently
  drops the rest, and a serial line can lose characters. A line of 319
  characters holds 128 bytes with a few blanks, or about 96 with a blank
  after every byte. A `COUNT` of 0 writes nothing. Nothing guards
  `OFFSET` in this way: a digit lost from it moves the write. The
  answer, `sd: wrote ... at 0x...`, names the offset that was written.
- **On the serial console, send one line at a time** and wait for the
  prompt. While a command runs the console keeps the next 320
  characters and drops what comes after them. So when several lines
  are sent at once, the start of one line can be joined to the end of
  a later one. The BMC writes such a line if its count and its bytes
  agree. The telnet shell drops nothing: there the sender is made to
  wait. No test has pasted lines into the shell of the web UI.
- **Sector 0 is written like any other.** An image write keeps sector
  0 zeroed until the image has read back, so that a card with part of
  an image has no partition table: see
  [What the BMC does during a write](#what-the-bmc-does-during-a-write).
  Bytes that `hexdump write` puts into sector 0 are there at once.
- **If the command gives up after 30 s, its job writes no further
  sector.** A sector that it was writing is finished and checked.
  `sd status` then shows how the job ended: `given up`, `hexdump ok`
  if that was its last sector, or what the card failed with.

## HTTP endpoints

Both endpoints need the admin login and are built with
`CONFIG_APP_SD_HTTP`.

**`GET /sd`** returns the state of the slot and of its last job:

| Field | What it holds |
| --- | --- |
| `"slot"` | The slot's name |
| `"state"` | `idle`, or what the job is doing: `starting`, `writing`, `verifying` (the read-back) or `holding` |
| `"stalled"` | `true` when the job has not moved for 15 s |
| `"host_off"` | `true` when the host is off |
| `"size"`, `"done"` | The size of the image in bytes, and how many of these bytes the BMC has written. During the read-back `"done"` counts the bytes that it has read back |
| `"card_size"` | The bytes of the card, once a job has initialised it |
| `"result"` | How the last job ended: `ok` or `failed`. `none` while a job runs, and after a boot of the BMC |
| `"error"` | The reason, when the result is `failed` |
| `"crc32"` | The CRC-32 of the image as the BMC received it. It is `00000000` until the BMC has the whole image |
| `"card_detect"` | `present` or `absent`, as the last job read it. Empty if the slot has no card-detect line or no job has read it |
| `"boot_signature"` | `true` when the last job was an `sd probe` that found 55 AA at the end of sector 0 |

**`POST /sd/write`** takes an image. The body is the raw image, or one
piece of it when the request has a `Content-Range: bytes
first-last/total` header. This is how the firmware upload takes its
image too.

- A request without the header, or with a range that starts at 0,
  starts a write. Any other request continues the write that is under
  way and must bring the bytes that come next.
- The slot stays taken between two pieces. A write that gets no data
  for 60 s fails.
- 204 means that the BMC has the bytes of this request. It is not the
  result of the write: after the last byte of the image the BMC
  finishes the write and reads the card back. Poll `GET /sd` until
  `"state"` is `idle`, then check that `"result"` is `ok` and that
  `"crc32"` is the image's.
- Any other answer means that the request failed. A 500, and a 400
  for a body that ended short, can come after part of the body was
  taken. Both end the write:

| Answer | Why |
| --- | --- |
| 401 | No login |
| 400, 411, 416 | A bad request, no `Content-Length`, a bad `Content-Range` |
| 409 | Not now: the host is not off, a host power operation is in progress, a job has the slot, the boot flash writer has a job, or the piece is not the next one. It is also the answer after a host power off that did not complete, and when the slot did not initialise. The web server gives the same answer while another client is inside a request to `/sd/write`: it lets one client at a time use the endpoint |
| 500 | The write has failed and `GET /sd` says why. This is also the answer when the card took no data for 5 s and the BMC gave the upload up |

Things a client should know:

- **Over HTTPS, send small TLS records.** The BMC takes no TLS record
  larger than 4 KiB (`CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN`).
  `sd-write.py` sends records of 3 KiB. curl and browsers send records
  of up to 16 KiB, so over HTTPS they must send the image in pieces
  that fit.
- **Stop sending when a refusal comes.** The BMC answers a request that
  it turns down as soon as it has the headers. The web server sends the
  end of that answer only when the request has ended. So when the
  status line comes, stop sending and close the connection, as
  `sd-write.py` does. curl does so with `-f`. Without `-f` curl waits
  for the end of the answer until the BMC drops the silent connection,
  30 s later (10 s in a build without the web UI).
- **One upload at a time.** While one client is inside a request to
  `/sd/write`, the web server answers every other client's request to
  `/sd/write` with a 409 of its own and closes that client's
  connection. A request that the BMC has turned down also counts, until
  its sender ends it or closes the connection, or the BMC drops the
  connection as silent. The BMC needs a moment to see a close: a client
  that tries again at once on a new connection can meet this 409. Over
  HTTP/2 a request whose stream the client resets counts as well, until
  that connection closes or sends its next request to `/sd/write`: to
  cancel an upload, close the connection. So another client's request
  can delay the next piece of a write in pieces, and a write that gets
  no data for 60 s fails. A write in one request can only be kept from
  starting: once it has begun, its client is inside the request until
  the last byte.
- **A slow sender keeps the slot.** A write has no time limit as long
  as its sender sends something. `sd abort` ends such a write.
- **No upgrade from HTTP/1.1 to HTTP/2.** The BMC closes a connection
  that sends an upload with `Upgrade: h2c`, which `curl --http2` does
  over plain HTTP. HTTP/1.1 works, and so does HTTP/2 from the start of
  a connection, which is what curl and browsers speak over HTTPS. An
  upload that asks for a protocol that the web server does not have
  gets the server's 426, and nothing of it is taken either.
- **A 204 comes with a chunked coding.** Over HTTP/1.1 Zephyr's web
  server gives every answer that the BMC makes at these endpoints a
  `Transfer-Encoding: chunked` header, a 204 too, which must not have
  one, and sends the empty chunk that ends a 204 a moment behind its
  headers. A client that ends a 204 at its headers and keeps the
  connection can take that chunk for the answer to its next request.
  curl does, with two pieces in one run over plain HTTP: on QEMU it
  failed in 5 of 65 such runs (2026-12-10). `sd-write.py` reads the
  chunk. HTTP/2, which curl and browsers speak over HTTPS, has no
  chunks. Zephyr's development branch has ended a 204 at its headers
  since November 2026, after the release 4.5 that the BMC is built on.
- **Check the CRC-32.** The BMC knows a piece only by its offset and by
  the size of the image. It cannot tell a piece of another image of the
  same size from the right one. `"crc32"` is the CRC-32 of the bytes
  that the BMC received: compare it with the CRC-32 of the image.

Over plain HTTP, when the BMC serves it, curl can send an image whole.
`-T` makes curl read the file as it sends it:

```
curl -f -u admin:$PW -H 'Content-Type: application/octet-stream' \
  -X POST -T os.img http://$BMC/sd/write        # prints nothing: 204
curl -u admin:$PW http://$BMC/sd                # "result":"ok" once "state":"idle"
```

## Boards, devicetree and Kconfig

A board describes its slot with a `wallabmc,sd-slot` devicetree node:
the disk and, where the board has them, the mux the slot is behind,
card detect and the host rails that feed the slot.
[The binding](../dts/bindings/wallabmc,sd-slot.yaml) has the
properties.

| Board | Its slot |
| --- | --- |
| Atlantis SLT | Slot S2, behind a mux and on a host rail: [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md#sd-card-slot) |
| Atlantis EVB | The same slot, described and kept disabled |
| Nucleo F7 builds | A card breakout on jumper wires: [nucleo_f7.md](../boards/nucleo_f7.md#sd-card-breakout) |
| `qemu_cortex_m3` | A RAM disk of four sectors: [qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#sd-card-writer) |

`CONFIG_APP_SD` builds the writer, and is on wherever such a node is
enabled.

- It needs a board where the BMC drives the host's power level. With
  a momentary power button (`CONFIG_APP_HOST_POWER_PULSE`) the BMC
  cannot keep the host off, and the option is not offered.
- `CONFIG_APP_SD_HTTP` builds the HTTP endpoints and needs the web
  server (`CONFIG_APP_HTTP` or `CONFIG_APP_HTTPS`). Without it the
  writer only has its shell commands.
- The writer's buffer, 4 KiB, is in the DTCM on the STM32F7 boards,
  to spare their main RAM.
- `CONFIG_APP_HEXDUMP` builds the `hexdump` shell command, and is on
  with the writer, or with the
  [boot flash writer](nor.md#the-hexdump-command). A line of `hexdump
  write` can be longer than the shell's own limit, so the option makes
  the shell's line buffer and the serial console's receive ring 320
  characters: 128 bytes of RAM more for each shell, 64 more for a
  shell over the web UI or telnet, and 256 for the ring. That is 576
  bytes on the Atlantis SLT.

## Testing the card writer

| Test | What it needs | What it covers | Does CI run it |
| --- | --- | --- | --- |
| [run_qemu_ci.py](../scripts/run_qemu_ci.py) | The `qemu_cortex_m3` build, which has the board validation build's commands | The jobs that need no card image, on a RAM disk: a probe, a hold, a dump, a write of two bytes, the slot's rail held up with the host in reset, and host power refused meanwhile | yes |
| [run_qemu_sd.py](../scripts/run_qemu_sd.py) | A `qemu_cortex_m3` build with the Redfish server and without the boot flash writer | The HTTP endpoints over plain HTTP: card images that are sent whole, in pieces, cut, aborted or turned down, HTTP/2, the shell's `sd` commands during an upload, and `sd-write.py` | no |
| [run_qemu_hexdump.py](../scripts/run_qemu_hexdump.py) | A `qemu_cortex_m3` build with the test disk of `sim/test-devices` | The `hexdump` command: dumps and writes at both ends of a card of 8 GiB, their limits and refusals, reads and writes that fail, a card that stalls, and two shells at once. The same for the boot flash | no |
| [test-sd.py](../scripts/bringup/test-sd.py) `--tty TTY BMC firmware` | A board with a card, and its console. **The card is overwritten** | What the writer does with requests, on hardware and with a real card: the tests of the set `firmware`, `interlock` on the test build alone, which `test-sd.py --list` names | no |
| [run_sd_selftest.py](../scripts/bringup/run_sd_selftest.py) | No board. pyserial, as the test itself | `test-sd.py` itself, against the simulated board [sd_sim.py](../scripts/bringup/sd_sim.py). It does not run `src/sd.c` | no |

To test a change to `src/sd.c` or `src/sd_http.c` without a board:

```
west build -p always -b qemu_cortex_m3
scripts/run_qemu_ci.py build/zephyr/zephyr.elf
```

That run needs `qemu-system-arm` and `telnet`, and this computer's
port 5023 free. Then make the build for `run_qemu_sd.py` and run that
test: [qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#sd-card-writer)
has both lines. That build has no TLS, so neither QEMU test sends a
card image over HTTPS. After a change to the `hexdump` command or to
the jobs behind it, make the build for `run_qemu_hexdump.py` as well
and run that test:
[qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#hexdump-command) has
its lines too.

With a board, run `scripts/bringup/test-sd.py -k --tty TTY BMC firmware`.
`BMC` is the BMC's address and `TTY` its serial console, where the
test types the shell's `sd` commands. [sd-slt.md](sd-slt.md) says what
the run needs and how to read its result, and
[sd-nucleo.md](sd-nucleo.md) describes the bench the tests were
written on: a NUCLEO-F756ZG with an SD card breakout that stands in
for the Atlantis SLT.

After a change to `scripts/bringup/test-sd.py` or to `sd_sim.py`, run
`scripts/bringup/run_sd_selftest.py`. It runs the test against
simulated boards, a healthy one and one or more for each fault, and
checks the verdicts, the explanations and what the simulated board was
left with. It takes about two minutes, and about four with `--slow`,
which adds, among others, the only case for the fault `busy`; its
`--help` says more. A pass says that the test reports what the
simulated board does. The simulated board was written from the same
reading of `src/sd.c` as the test and knows nothing of a real board's
wiring or timing, and no self-test can say that an explanation is
true. `scripts/bringup/board-test.py` drives the same simulated board
for its `sd` group: after a change to `sd_sim.py` or to that group, run
`scripts/bringup/run_board_selftest.py` as well.
