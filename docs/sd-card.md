# The SD card writer

The BMC can write a raw image to the host's SD card while the host is
off. This page is the reference for that: how to write an image, what
the BMC does meanwhile, the HTTP endpoints, the boards that have a
slot and the tests.

- To write a card you only need the command in the README:
  [Writing an SD card](../README.md#writing-an-sd-card).
- To validate the SD card slot of a new Atlantis SLT board at
  bring-up, see [sd-slt.md](sd-slt.md).

Contents:

- [Writing an image](#writing-an-image)
- [What the BMC does during a write](#what-the-bmc-does-during-a-write)
- [When a write fails or stalls](#when-a-write-fails-or-stalls)
- [HTTP endpoints](#http-endpoints)
- [Boards, devicetree and Kconfig](#boards-devicetree-and-kconfig)
- [Testing the card writer](#testing-the-card-writer)

## Writing an image

```
scripts/sd-write.py --insecure --password-file pw.txt BMC os.img
```

[sd-write.py](../scripts/sd-write.py) sends the image to the BMC and
checks the result against the image. The host must be off. Everything
on the card is overwritten.

| Part of the command | Meaning |
| --- | --- |
| `--insecure`, or `-k` | Accept the BMC's self-signed certificate |
| `--cafile ca.pem` | In place of `--insecure`: check the BMC's certificate against the CA certificate in `ca.pem` |
| `--password-file pw.txt` | A file that holds the BMC's admin password. Without it the tool asks for the password |
| `BMC` | The BMC's name or address, for example `wallabmc.local.net`. A BMC without `CONFIG_APP_HTTPS` is given with `http://` in front |
| `os.img` | The raw image |
| `--no-verify` | Do not read the card back afterwards |
| `--pieces BYTES` | Send the image in requests of at most `BYTES` each, as a browser has to: see "In pieces" below. One request is faster |

The tool prints the image's size and CRC-32, then how far the upload
and the read-back are. Its last line is `ok, crc32 <crc>`, with the
same CRC-32, once the BMC has written the card and read it back.

The image is the body of a `POST` to `/sd/write`, and the BMC writes
it to the card as it arrives. It comes as a firmware image comes to
the UpdateService: in one request, or in pieces.
[bmc_upload.py](../scripts/bmc_upload.py) is what sd-write.py and
[fw-upload.py](../scripts/fw-upload.py) both send with.

**Over HTTPS, use sd-write.py.** The image has to reach the BMC in TLS
records of at most 4 KiB (`CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN`), as for
a firmware update. sd-write.py sends it in records of 3 KiB. curl and
browsers send records of up to 16 KiB, so the BMC does not take a
request of more than 4 KiB from them. Their small requests, such as a
`GET /sd`, are fine.

**Over plain HTTP**, when the BMC serves it, curl works too. Here the
BMC's address is in `$BMC` and the admin password in `$PW`. `-T` makes
curl send the file as it reads it, where `--data-binary` would read
all of a large image into memory first:

```
curl -u admin:$PW -H 'Content-Type: application/octet-stream' \
  -X POST -T os.img http://$BMC/sd/write        # 202 and the status
curl -u admin:$PW http://$BMC/sd                # "result":"ok" once "state":"idle"
```

**In pieces.** Each piece is a `POST` with a `Content-Range`, which
says where the piece belongs: `bytes first-last/total`. The pieces
come in order.

- A request without the header, or with a range that starts at 0,
  starts a write. Any other must be the next piece of the write that
  is under way, and is answered 409 if it is not.
- The BMC answers 204 to a piece, and to the last one as to an image
  that came whole.
- The slot stays taken between two pieces. A write that gets no piece
  for 60 s ends as `upload stalled`.
- A new image gives up one in pieces that is under way.

`sd-write.py --pieces 3072` sends an image that way. That is for a
client that cannot bound its TLS records, which the tool can: one
request is faster.

The BMC answers 400 when it could not keep one of the headers it
reads, since that may have been a `Content-Range`. A BMC that serves
HTTPS reads the `Host` too, and cannot keep one of more than 47
characters: where the BMC's name is that long, give its address.

In the BMC shell, and only there: no request starts or stops a job
that brings no image.

| Command | What it does |
| --- | --- |
| `sd status` | Shows progress and the last result |
| `sd probe` | Checks that a card answers, without writing to it |
| `sd hold [seconds]` | Takes the slot and leaves the card alone, for a meter on the board: a minute unless told otherwise |
| `sd abort` | Stops a job |

## What the BMC does during a write

- **It keeps the host off.** The host must be off, and host power on
  is refused until the write is over.
- **It powers the slot, where the slot needs that.** A slot that has
  no power while the host is off lists the host rails that feed it.
  The BMC brings them up, with the host held in reset, for as long as
  it has the slot. A power off is refused meanwhile, because it would
  take the rails away. A write takes as long as its sender does, and
  the rails stay up for all of it, between two pieces as well.
- **It writes sector 0 last.** Sector 0 is zeroed with the first data
  and gets its content last. So a write that fails part-way leaves the
  card without a partition table. A read-back that fails or is aborted
  zeroes sector 0 again.
- **It answers, then reads the card back.** The answer comes when the
  card has the whole image: 202. The BMC then reads the card back and
  compares the CRC-32 of what it reads with the CRC-32 of what it
  received. `GET /sd` says how that ends. `/sd/write?verify=0`, which
  is `sd-write.py --no-verify`, skips the read-back, and the answer is
  200. If the card is still busy with the end of the image 5 s after
  the last of it arrived, the answer is 202 in either case, and
  `GET /sd` says how the write ended.
- **It serves other requests in between.** The web server has one
  thread, and it waits for the card with every part of the image that
  it hands to the writer. Other requests are answered in between. A
  card that takes no data holds them up for 5 s. After that the upload
  is given up.
- **It keeps buffers free for other connections.** The connection that
  brings an image gets a smaller TCP receive window than the BMC's
  other connections, a third of its receive buffers, so that an image
  that waits for the card does not take the buffers that other
  connections need. An upload therefore starts with one retransmission.

## When a write fails or stalls

A job that failed has `"result":"failed"` in `GET /sd`, and the reason
in `"error"`. `sd status` shows the same.

| What happens | What the BMC does |
| --- | --- |
| The sender goes away | Ends the write: `upload ended early` |
| The sender sends nothing for as long as the web server keeps a silent connection, which is 30 s where the web interface is built in | The same |
| No piece of an image in pieces comes for 60 s | Ends the write: `upload stalled` |
| The card takes no data for 5 s | Gives the upload up and answers 503 |
| The card stops answering | `sd status` says that the job has stalled |

A stalled job that waits for data from the card ends by itself. The SD
controller gives up, minutes later, and the job fails as a card init,
a write or a read.

A job that is still stalled after that waits for a card that went away
after a transfer. Only a reset of the BMC gives the slot back then:
`bmc reboot` in its shell, the Redfish action `Manager.Reset`, or the
board's reset button. Where auto power-on is enabled, the BMC powers
the host on after the reset.

In one rare case such a card stops the whole BMC and not only the job:
when it stops answering in a read that ended before the BMC got to
wait for it. The BMC then answers nothing, with the slot's rail up,
until its reset button is pressed. That is how `src/sd.c` and the SD
driver read. Nothing has shown it.

The reasons that `"error"` can give:

| `"error"` | What went wrong |
| --- | --- |
| `slot power failed` | A rail that the slot needs did not come up |
| `no card` | Card detect says that the slot is empty |
| `card init failed` | No card answered, or its first data did not come |
| `unsupported sector size` | The card does not have sectors of 512 bytes |
| `image larger than card` | As it says. The upload is answered 413 |
| `read failed`, `write failed` | A transfer to or from the card failed |
| `verify mismatch` | The card read back differently from what was received |
| `upload ended early` | The sender went away, or the web server closed a connection that had gone silent |
| `upload stalled` | The writer got no data for 60 s: the next piece of an image in pieces did not come |
| `aborted` | `sd abort` |

## HTTP endpoints

The two endpoints are part of the Redfish server (`CONFIG_REDFISH`).
They need the admin login and answer 401 without it.

| Request | What it does | Answers |
| --- | --- | --- |
| `GET /sd` | The status of the slot and of its last job, as JSON. It is what `sd status` shows | 200 |
| `POST /sd/write` | Writes its body to the card: an image, or one piece of an image. `?verify=0` on the request that starts a write skips the read-back | The table below |

Every answer to `POST /sd/write` has the status of the slot as its
body, but for a 204, a 401 and the web server's own answers, below.

The status that `GET /sd` gives:

| Field | What it holds |
| --- | --- |
| `"slot"` | The slot's name |
| `"state"` | `idle`, or what the job is doing: `starting`, `writing`, `verifying` (the read-back) or `holding` |
| `"stalled"` | `true` when the job has not moved for 15 s |
| `"host_off"` | `true` when the host is off |
| `"size"`, `"done"` | The bytes of the image, and how many of them are written or, during the read-back, read back |
| `"card_size"` | The bytes of the card, once a job has initialised it |
| `"result"` | How the last job ended: `ok` or `failed`. `none` while a job runs, and after a boot of the BMC |
| `"error"` | The reason, where the result is `failed` |
| `"crc32"` | The CRC-32 of the image as the BMC received it |
| `"card_detect"` | `present` or `absent`, as the last job read it. Empty where the slot has no card-detect line. Also empty until a job has read the line: after a boot of the BMC, at the start of every job, and after a job that ended with `slot power failed` |
| `"boot_signature"` | `true` when the last `sd probe` found 55 AA at the end of sector 0 |

The answers of `POST /sd/write`:

| Answer | When |
| --- | --- |
| 202 | The card has the whole image, and the BMC reads it back. The body has the CRC-32 of the image as the BMC received it. Or the card was still busy with the end of the image after 5 s: the body then says `"state":"writing"` and has no CRC-32 yet, and `GET /sd` says how the write ends |
| 200 | With `?verify=0`: the card has the image, and the job is over |
| 204 | The BMC has the piece, and the next one is expected |
| 400 | A query other than `verify=0` or `verify=1`; a `Content-Range` of another length than the body; a header that the BMC could not keep, such as a `Host` of more than 47 characters where it serves HTTPS; a body that is not as long as its `Content-Length` says |
| 401 | No login |
| 409 | A job is already running, the host is not off, or a host power off did not complete: in the last case the status shows the host off and the slot idle, and `power off` again, with the BMC's log, says more. Or the piece is not the next one of the write that is under way, or no write is. Without a body: the web server's own 409, for a request that comes while another one brings its body |
| 411 | No `Content-Length` |
| 413 | The image is larger than the card |
| 416 | A `Content-Range` that is not `bytes first-last/total`, or whose range does not fit its total |
| 500 | The job failed. The reason is in `"error"`. Without a body: the web server's own 500, for some forms of a `Content-Range` that it cannot read |
| 503 | A host power operation is in progress, the slot failed to start, or the card took no data for 5 s |

Four things for somebody who writes a client:

- **An image that is turned down is answered before its body has been
  read.** The web server cannot end an answer before the request has
  ended, so the BMC closes the connection behind such an answer. curl
  prints the answer and then reports a transfer that was cut short.
- **Wait a second or two before trying again.** The BMC keeps such a
  closed connection for about 1.5 s, and it has few connections to
  spare. A client that tries again several times at once can find its
  connection reset.
- **One upload at a time.** While a request brings its body, the web
  server turns a second one away by itself, with a 409 that has no
  body. Between two pieces nothing does: a request that starts a write
  then gives up the image that is under way.
- **Over HTTP/2, end the body with its last frame.** The web server
  does not look at an empty frame that only ends the stream until
  something follows it on the connection. The answer still comes, but
  the request stays open until then, and a second upload is turned
  away meanwhile.

## Boards, devicetree and Kconfig

A board describes its slot with a `wallabmc,sd-slot` devicetree node:
the disk and, where the board has them, the mux lines, card detect and
the host rails that feed the slot.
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
- The HTTP endpoints need `CONFIG_REDFISH`. A build without it has
  only the `sd` shell command.
- On the Atlantis SLT image the writer takes about 14 KiB of RAM and
  20 KiB of flash.
- The chunk buffer, 8 KiB, is in the DTCM on the STM32F7 boards and not
  in their main RAM, where the Atlantis SLT image has no room for it.

## Testing the card writer

| Test | What it needs | What it covers | Does CI run it |
| --- | --- | --- | --- |
| [run_qemu_ci.py](../scripts/run_qemu_ci.py) | The `qemu_cortex_m3` image | The jobs that need no image, on a RAM disk: the slot's rail held up with the host in reset, a probe, a hold, and host power on and off refused meanwhile | yes |
| [run_qemu_sd.py](../scripts/run_qemu_sd.py) | A `qemu_cortex_m3` image with the Redfish server | The HTTP endpoints, over plain HTTP: images that are whole, in pieces, cut, aborted or turned down, HTTP/2 with frames of its own and with curl, the shell's `sd` commands beside an upload, and `sd-write.py` | no |
| [test-sd.py](../scripts/bringup/test-sd.py) `--tty TTY BMC firmware` | A board with a card, and its console. **The card is overwritten** | What the writer does with requests, on hardware and with a real card, over HTTPS: the tests of the set `firmware`, which `test-sd.py --list` names | no |
| [run_sd_selftest.py](../scripts/bringup/run_sd_selftest.py) | No board. pyserial, as the test itself | `test-sd.py` itself, against the simulated board [sd_sim.py](../scripts/bringup/sd_sim.py). It does not run `src/sd.c` | no |

To test a change to `src/sd.c` or to its handler in `src/redfish.c`
without a board:

```
west build -p always -b qemu_cortex_m3
scripts/run_qemu_ci.py build/zephyr/zephyr.elf
```

That run needs `qemu-system-arm` and `telnet`, and this computer's
port 5023 free. Then build the image for `run_qemu_sd.py` and run it:
[qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#sd-card-writer) has
both lines. Only this second test sends an image through
`POST /sd/write`, because the image that CI builds has no HTTP server.
Its image has no TLS, so neither QEMU test sends an image over HTTPS.

With a board, run `scripts/bringup/test-sd.py --tty TTY BMC firmware`.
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
left with. It takes under two minutes, and about four with `--slow`,
which adds, among others, the only case for the fault `busy`; its
`--help` says more. A pass says that the test reports what the
simulated board does. The simulated board was written from the same
reading of `src/sd.c` as the test and knows nothing of a real board's
wiring or timing, and no self-test can say that an explanation is
true.
