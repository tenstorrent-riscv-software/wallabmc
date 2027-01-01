# The boot flash writer

The BMC can write an image to the host's boot flash while the host is
off. This page describes how to write an image, what the BMC does
meanwhile, the hexdump shell command, the HTTP endpoints, the boards
whose flash the BMC can reach and the tests.

- To write an image you only need the command in the README:
  [Writing the boot flash](../README.md#writing-the-boot-flash).
- To validate the boot flash path of a new Atlantis SLT board at
  bring-up, see [nor-slt.md](nor-slt.md).

## Writing an image

```
scripts/nor-write.py -k --offset N BMC fw.bin
```

[nor-write.py](../scripts/nor-write.py) sends the image to the BMC,
waits for the BMC to write the last sector and compares the result
with the image. The host must be off. The flash is overwritten from
byte `N` for the length of the image, and the rest of it is kept.

| Part of the command | Meaning |
| --- | --- |
| `-k`, or `--insecure` | Reach the BMC insecurely: over http, which sends the password in the clear, or over https with its self-signed certificate accepted |
| `--cafile ca.pem` | Check the BMC's certificate against the CA certificate in `ca.pem` instead |
| `-p PASSWORD` | The BMC's admin password. Without it the tool takes `$WALLABMC_PASSWORD`, and asks for the password if that is not set |
| `--password-file FILE` | Read the password from `FILE` instead |
| `--offset N` | Where in the flash the image goes, in bytes: a decimal number, or a hexadecimal one behind `0x`. Without it the image goes at the start of the flash |
| `BMC` | The BMC's address. A BMC that serves no HTTPS is taken as http, which needs `-k` as the password then crosses the network in the clear |
| `fw.bin` | The image |
| `--pieces BYTES` | Send the image in requests of at most `BYTES` each, as a browser has to. One request is faster |

The tool prints the image's size, its CRC-32 and its offset, then, on
a terminal, how far the upload is. Its last line is `ok, crc32 <crc>
(<n> sectors written, <m> unchanged)` with the same CRC-32, the
sectors that the BMC had to write and those that already held the
image's bytes. No request reads the flash: to check that it holds an
image, write the image again. Nothing is written then, and every
sector is counted as unchanged.

An image can go at any offset. Where it covers only part of a sector,
the rest of that sector is kept. The writer has no layout of the
flash built in: the offsets of the host's boot images come with its
boot firmware.
Each image is a write of its own, and nothing checks that two images
do not overlap.

The BMC shell has the commands that need no image:

| Command | What it does |
| --- | --- |
| `nor status` | Shows progress and the last result |
| `nor probe` | Checks that the flash answers and shows its ID and size, without writing to it |
| `nor hold [seconds]` | In the board validation build only ([board-test.md](board-test.md)): turns the mux to the BMC and leaves the flash alone, so that the board can be measured. It holds the flash for 60 s, or for the number of seconds given (600 at most) |
| `nor fill BYTES PATTERN [SEED]` | In the board validation build only: a write from the start of the flash whose image the BMC makes itself, so that no image is sent. `PATTERN` is two hex digits for that byte throughout, `walking` for 11 22 44 88 over and over, or `random` with a decimal `SEED`, which differs in every 256-byte page. It returns once the job writes; `nor status` follows it, with the CRC-32 and the sectors written and unchanged at the end, as for an image. `test_data()` in `scripts/bringup/test-sd.py` makes the same bytes, which `scripts/bringup/run_test_data_selftest.py` checks |
| `nor abort` | Stops a job |
| `hexdump nor OFFSET [BYTES]` | Shows bytes of the flash in hex: see [The hexdump command](#the-hexdump-command) |
| `hexdump write nor OFFSET COUNT DIGITS` | Writes up to 128 bytes to the flash: see [The hexdump command](#the-hexdump-command) |

## What the BMC does during a write

- **It keeps the host off.** A write starts only while the host is
  off, and host power on is refused until the write is over.
- **It keeps the SD card writer out.** The BMC lends host hardware to
  one job at a time. In an image that has both writers, a job of the
  [SD card writer](sd-card.md) is refused while the flash writer has
  a job, and the other way round.
- **It takes the flash.** A board whose flash is behind
  a mux names the mux and its route to the MCU. The BMC holds the mux
  on that route for as long as it has the flash, and the mux goes back
  to the host's route afterwards. The mux is open for the moment in
  which its select lines change. For as long as a job has the flash,
  the shell's `mux` command, Redfish, wallabmctl and the web UI show
  the mux on its route to the MCU with the flash's name as its holder,
  and none of them moves it: [Board muxes](../README.md#board-muxes)
  in the README. A job of the flash writer brings up no host rail, so
  host power off is not refused meanwhile.
- **It starts the flash driver.** While the mux is at the host, as it
  is when the BMC boots, the driver cannot reach the flash. So the
  first probe or write after a boot of the BMC starts the driver.
  Every probe and every write then reads the flash's JEDEC ID, where
  the driver has one to give, before anything is written, and holds
  the third byte of the ID against the size that the board's
  devicetree gives the flash. No size is taken from the flash itself.
  A hold only turns the mux.
- **It writes a sector at a time, as the image arrives.** A sector is
  what the flash erases at a time, 4 KiB on the boards. A sector that
  already holds its bytes is left alone. Any other sector is erased
  only if one of its bits has to go from 0 to 1. Then its pages of
  256 bytes that differ are programmed. Only the image's bytes
  change: where the first or the last sector of an image is the
  image's only in part, the rest of that sector keeps what it held.
  So a flash that holds part of an image has the sectors that were
  written and, behind them, what it held before: nothing marks it, as
  the zeroed sector 0 marks a card. A write that ends before the BMC
  has written anything, such as an upload that is cut in its first
  bytes, leaves the flash as it was.
- **It reads each sector back.** A sector that was written is read
  back and compared before the next one is begun: the flash driver
  reports neither a failed erase nor a flash that is write-protected.
  There is no read-back of the whole image at the end. After the last
  sector the BMC reads the flash's ID once more, because a flash that
  has stopped answering reads as all zeroes or all ones, and an image
  of such bytes would compare equal.
- **It finishes a sector that it has begun.** An abort, a sender that
  has gone and a sender that is silent are acted on between two
  sectors: stopped between its erase and its write, a sector would
  lose the bytes around the image's. No sector is begun once an abort
  has been asked for. An abort that comes once the last sector has
  begun changes nothing, and the write ends well.
- **It makes the sender wait for the flash.** The web server has one
  thread. That thread hands each part of the image to the writer and
  waits while the flash is busy, 5 s at most. It answers other
  requests between two parts.
- **It keeps buffers free for other connections.** The connection
  that brings an image gets a smaller TCP receive window than the
  BMC's other connections, so that an image that waits for the flash
  does not use up the network buffers.

## When a write fails or stalls

A job that failed has `"result":"failed"` in `GET /nor`, and the reason
in `"error"`. `nor status` shows the same, and for a write how far it
came.

| `"error"` | What went wrong |
| --- | --- |
| `flash mux held` | Another part of the BMC holds the mux that the flash is behind, so the job could not take the flash. `mux` in the BMC's shell names the holder. Nothing else in this firmware holds that mux, so this is a fault of the firmware, not of the board |
| `flash mux not routed` | The BMC could not put that mux on its route to the MCU, so the job did not reach the flash. The BMC's log has the reason: an error of the mux subsystem, logged with the job or when the BMC booted. `mux` in the BMC's shell then says `lines on no route`: the BMC does not know where the mux is. Reset the BMC before the host is powered on: on the Atlantis boards a reset puts the mux back at the SoC, and a power on tries the route once more where the mux's controller was ready at boot, and only warns in the log if the mux is still on no route |
| `no flash` | The flash driver could not start, or the flash's ID read as 00 or ff in its first byte: nothing answers. A write that reads such an ID after its last sector ends with this error too, and what it read back before is then not to be trusted |
| `unsupported flash` | The flash driver does not report sectors of `CONFIG_APP_NOR_SECTOR_SIZE` bytes, nor, for the SPI NOR driver, which erases 4 KiB whatever it reports, pages of a multiple of them, or the third byte of the ID is not the size of the flash as a power of two (`18` for 16 MiB). The BMC's log has what was held against what: the size and the sectors that the driver reported, the writer's sectors and, where the driver gave one, the ID |
| `image beyond the flash` | The image does not fit into the flash at its offset. Nothing was written |
| `read failed`, `erase failed`, `write failed` | The flash driver reported an error |
| `unstable read` | A byte around the image, in a sector that the image covers only in part, read as two different values. Nothing of that sector was erased or written |
| `verify mismatch` | A sector read back differently from what was written: write protection, or cells that do not take the data |
| `upload ended early` | The sender's connection closed before the image was complete. The web server also closes a connection that sends nothing for 30 s (10 s in a build without the web UI). The BMC gives the same error after it gave an upload up because the flash took no data for 5 s (answer 500), and after a request whose body was shorter than its `Content-Length` or that was sent before the answer to the one before it (answer 400) |
| `upload stalled` | No data for 60 s: the next piece of an image in pieces did not come |
| `aborted` | `nor abort` |
| `beyond the end of the flash` | A `hexdump` command asked for bytes that the flash does not have |
| `given up` | `hexdump write` had stopped waiting for the flash, and its job then began no further sector |

`nor status` and `GET /nor` say that a job has stalled when it has not
moved for 15 s. The cause is a flash that never reads as ready: the
flash driver of the Atlantis SLT waits for it without a time limit.
`nor abort` does not end such a job, because an abort is acted on
between two sectors. Only a reset of the BMC gives the flash back:
`bmc reboot` in its shell, the Redfish action `Manager.Reset`, or the
board's reset button. That is how the sources read: no run of the
firmware has had a flash that stops answering in the middle of a job.

A write that failed or was stopped leaves no mark in the flash. The
flash holds the image's first `"done"` bytes, as `GET /nor` counts
them, and behind them what it held before. Write the image again
before the host is powered on. A BMC that resets with auto power-on
enabled powers the host on, whatever the flash holds:
`config host auto_poweron disable` in its shell turns that off.

After `read failed`, `erase failed`, `write failed` or `verify
mismatch`, and after a reset of the BMC or a loss of power during a
write, the sector that was being written may hold neither its old
bytes nor the new ones, those around the image's included. After a
loss of power, write a file of zeroes of the image's size at the
image's offset first, then the image. A sector whose erase was cut
short may still read as blank, or as what it held, and the BMC erases
only where a 0 has to become a 1. Zeroes are programmed without an
erase, and the image then forces one.

## The hexdump command

`hexdump nor OFFSET [BYTES]` in the BMC shell shows bytes of the flash
in hex, and `hexdump write nor OFFSET COUNT DIGITS` writes up to 128
bytes to it, reads them back and shows them:

```
uart:~$ hexdump write nor 0x1fe 4 a1b2c3d4
nor: wrote 4 bytes at 0x1fe
0x000001fe: a1 b2 c3 d4                                      |....             |
uart:~$ hexdump nor 0x1f8 16
nor: 16 bytes at 0x1f8
0x000001f8: ff ff ff ff ff ff a1 b2  c3 d4 ff ff ff ff ff ff |........ ........|
```

Both work as `hexdump sd` and `hexdump write sd` do for the SD card.
[The hexdump command](sd-card.md#the-hexdump-command) of the card
writer has the numbers, the form of a line, what is refused, the 30 s
that a command waits, the limits of the serial console and who can
type the commands. **The bytes go to the host's boot flash at once.**
What differs for the flash:

- **A dump or a write is a job of the flash writer.** It takes the
  flash as a probe does: the mux is held on its route to the MCU, the
  flash driver is started if it was not, and the flash's ID is read
  where the driver has one. `nor status` then shows
  `last job: hexdump ok`, or why the job failed. `nor abort` stops a
  dump, and a write between two sectors.
- **A write goes through the writer's own sector code**, so
  [What the BMC does during a write](#what-the-bmc-does-during-a-write)
  holds for it. A sector that already holds the bytes is left alone.
  Any other sector is erased only if one of its bits has to go from 0
  to 1, then its pages that differ are programmed, and what was
  written is read back. Only the bytes given change.
- **A write that erases puts its sector at risk.** A sector is 4 KiB
  on the boards. From the erase until the sector is programmed again
  the BMC holds the only copy of the sector's other bytes. A reset of
  the BMC, a loss of power or a write that fails in that time leaves
  the sector blank, all of it or from one of its pages on, and typing
  the line again brings back the typed bytes only. So before such a
  write, have the image that the sector belongs to at hand:
  [When a write fails or stalls](#when-a-write-fails-or-stalls) says
  how to write it again. A write that only takes bits from 1 to 0
  erases nothing.
- **Bytes in two sectors are written one sector after the other**, as
  on the card: if the second sector fails, the first is written. After
  any failure, dump the place to see what the flash holds: `read
  failed` can also come from the read-back of a sector that is
  written, where the card has a text of its own.
- **While the SD card writer has a job, both commands are refused**
  with `host power operation in progress`, and so are the card's while
  the flash writer has a job: the BMC lends host hardware to one job
  at a time.
- **If a write gives up after 30 s, its job begins no further
  sector**, and it finishes a sector that it has begun. `nor status`
  then shows `given up`, `hexdump ok` if no sector was left to begin,
  or what the flash failed with. Unlike a job of the card writer, a
  job that stays stalled does not end by itself:
  [When a write fails or stalls](#when-a-write-fails-or-stalls) says
  what gives the flash back.
- **No board has run these commands.** They have run on
  `qemu_cortex_m3` only, over a simulated flash with sectors of 512
  bytes. The example above is from there.

## HTTP endpoints

Both endpoints need the admin login and are built with
`CONFIG_APP_NOR_HTTP`.

**`GET /nor`** returns the state of the flash and of its last job:

| Field | What it holds |
| --- | --- |
| `"flash"` | The flash's name |
| `"state"` | `idle`, or what the job is doing: `starting`, `writing` or `holding` |
| `"stalled"` | `true` when the job has not moved for 15 s |
| `"host_off"` | `true` when the host is off |
| `"size"`, `"offset"`, `"done"` | The size of the image in bytes, the byte of the flash at which the image starts, and how many of the image's bytes are in the sectors that are finished: written and read back, or found unchanged |
| `"flash_size"` | The bytes of the flash, once a probe, a write or a `hexdump` command has found a flash that the BMC can write. It is the size that the board's devicetree gives the flash, against which the BMC holds the third byte of the ID. 0 again after a hold, and after a job that found no such flash |
| `"result"` | How the last job ended: `ok` or `failed`. `none` while a job runs, and after a boot of the BMC |
| `"error"` | The reason, when the result is `failed` |
| `"crc32"` | The CRC-32 of the image as the BMC received it. It is `00000000` until the last sector of the image is finished |
| `"flash_id"` | The flash's JEDEC ID as the last probe, write or `hexdump` command read it, such as `c2 20 18`. Empty after a hold, and where the flash driver has no ID to give, as that of QEMU's simulated flash |
| `"sectors_written"`, `"sectors_unchanged"` | The sectors that the job had to write, and those that already held the image's bytes |

**`POST /nor/write[?offset=N]`** takes an image. The body is the image,
or one piece of it when the request has a `Content-Range: bytes
first-last/total` header. This is how the firmware upload takes its
image too. The image goes into the flash at byte `N`, or at byte 0
without the query. `N` is a decimal number with no leading zero, or a
hexadecimal one behind `0x`.

- A request without the header, or with a range that starts at 0,
  starts a write. Any other request continues the write that is under
  way and must bring the bytes that come next, with the same `N`.
- The flash stays taken between two pieces. A write that gets no data
  for 60 s fails.
- 204 means that the BMC has the bytes of this request. It is not the
  result of the write: after the last byte of the image the BMC
  finishes the last sector. Poll `GET /nor` until `"state"` is `idle`,
  then check that `"result"` is `ok` and that `"crc32"` is the
  image's.
- Any other answer means that the request failed. A 500, and a 400
  for a body that ended short or for a request that was sent before
  the answer to the one before it, can come after part of the body
  was taken. Both end the write:

| Answer | Why |
| --- | --- |
| 401 | No login |
| 400, 411, 416 | A bad request, a query that is not `offset=N` or a request that was sent before the answer to the one before it; no `Content-Length`; a bad `Content-Range` |
| 409 | Not now: the host is not off, a host power operation is in progress, a job has the flash, the SD card writer has a job, or the piece is not the next one of the write at this offset. It is also the answer after a host power off that did not complete, and when the writer did not initialise. The web server gives the same answer while another client is inside a request to `/nor/write`: it lets one client at a time use the endpoint |
| 500 | The write has failed and `GET /nor` says why. This is also the answer when the flash took no data for 5 s and the BMC gave the upload up |

Things a client should know:

- **Over HTTPS, send small TLS records.** The BMC takes no TLS record
  larger than 4 KiB (`CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN`).
  `nor-write.py` sends records of 3 KiB. curl and browsers send records
  of up to 16 KiB, so over HTTPS they must send the image in pieces
  that fit.
- **Stop sending when a refusal comes.** The BMC answers a request that
  it turns down as soon as it has the headers. The web server sends the
  end of that answer only when the request has ended. So when the
  status line comes, stop sending and close the connection, as
  `nor-write.py` does. curl does so with `-f`. Without `-f` curl waits
  for the end of the answer until the BMC drops the silent connection,
  30 s later (10 s in a build without the web UI).
- **One upload at a time.** While one client is inside a request to
  `/nor/write`, the web server answers every other client's request to
  `/nor/write` with a 409 of its own and closes that client's
  connection. A request that the BMC has turned down also counts, until
  its sender ends it or closes the connection, or the BMC drops the
  connection as silent. The BMC needs a moment to see a close: a client
  that tries again at once on a new connection can meet this 409. Over
  HTTP/2 a request whose stream the client resets counts as well, until
  that connection closes or sends its next request to `/nor/write`: to
  cancel an upload, close the connection. So another client's request
  can delay the next piece of a write in pieces, and a write that gets
  no data for 60 s fails. A write in one request can only be kept from
  starting: once it has begun, its client is inside the request until
  the last byte.
- **A slow sender keeps the flash.** A write has no time limit as long
  as its sender sends something. `nor abort` ends such a write.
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
  failed in 35 of 165 such runs (2026-12-10). In 60 of those runs the
  job's result was read as well, the 12 in which curl failed among
  them, and the BMC had taken both pieces and written the image in all
  60. `nor-write.py` reads the chunk. HTTP/2, which curl and browsers
  speak over HTTPS, has no chunks. Zephyr's development branch has
  ended a 204 at its headers since November 2026, after the release
  4.5 that the BMC is built on.
- **One request at a time on a connection.** Send a request only when
  the one before it on the same connection has its answer, as
  `nor-write.py` does. Over HTTP/1.1 the web server can take a request
  that comes sooner for more of the one before it: it runs the two
  URLs together and passes the second body on as the first one's. The
  BMC then answers 400, and the write ends as `upload ended early`.
- **Check the CRC-32.** The BMC knows a piece only by its place in the
  image, by the size of the image and by the image's offset in the
  flash. It cannot tell a piece of another image of the same size and
  offset from the right one. `"crc32"` is the CRC-32 of the bytes that
  the BMC received: compare it with the CRC-32 of the image.

Over plain HTTP, when the BMC serves it, curl can send an image whole.
`-T` makes curl read the file as it sends it:

```
curl -f -u admin:$PW -H 'Content-Type: application/octet-stream' \
  -X POST -T fw.bin "http://$BMC/nor/write?offset=$N"  # prints nothing: 204
curl -u admin:$PW http://$BMC/nor               # "result":"ok" once "state":"idle"
```

## Boards, devicetree and Kconfig

A board describes its boot flash with a `wallabmc,nor` devicetree
node: the flash and, where the board has one, the mux the flash is
behind.
[The binding](../dts/bindings/wallabmc,nor.yaml) has the properties.

| Board | Its flash |
| --- | --- |
| Atlantis SLT | U19, behind the mux U21: [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md#boot-flash) |
| Atlantis EVB | The same flash and mux. The flash is described and kept disabled: the two have no power while the host is off |
| A NUCLEO-F756ZG that runs the Atlantis SLT image | A flash module on jumper wires, and no mux: [nor-nucleo.md](nor-nucleo.md) |
| `qemu_cortex_m3` | A simulated flash of four sectors of 512 bytes: [qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#boot-flash-writer) |

`CONFIG_APP_NOR` builds the writer, and is on wherever such a node is
enabled.

- It needs a board where the BMC drives the host's power level. With
  a momentary power button (`CONFIG_APP_HOST_POWER_PULSE`) the BMC
  cannot keep the host off, and the option is not offered.
- A flash behind a mux needs the mux subsystem, `CONFIG_APP_MUXES`,
  which is on wherever a board has a mux. Without it the writer does
  not start.
- `CONFIG_APP_NOR_HTTP` builds the HTTP endpoints and needs the web
  server (`CONFIG_APP_HTTP` or `CONFIG_APP_HTTPS`). Without it the
  writer only has its shell commands.
- `CONFIG_APP_NOR_SECTOR_SIZE` is the size of a sector: 4096 bytes,
  unless a board sets another, as `qemu_cortex_m3` does.
- The writer's buffer, a sector and a page of 256 bytes, is in the
  DTCM on the STM32F7 boards, to spare their main RAM.
- `CONFIG_APP_HEXDUMP` builds the `hexdump` shell command, and is on
  with either writer:
  [sd-card.md](sd-card.md#boards-devicetree-and-kconfig) has what it
  costs.

### Flash parts

The Atlantis SLT carries a 16 MiB MX25L12833F, whose JEDEC ID is
`c2 20 18`. Another 16 MiB SPI NOR on the same pins is written the
same way if it has SFDP tables, if a sector of 4 KiB is the least that
it erases, and if the third byte of its ID is its size as a power of
two: `18` for 16 MiB. A part that gives its size another way is turned
down as `unsupported flash`.

On the SLT all transfers are single-line, at 8 MHz, and the BMC never
writes the flash's status register. A part larger than 16 MiB is not
supported: the flash driver switches such a part to 4-byte addresses
before the BMC turns it down, and the part stays that way until its
supply is cycled. Reboot the BMC after another part is fitted: the
flash driver keeps what it read of the first one.

## Known issues and open questions

No Atlantis board has run the writer: what follows is how the sources
read.

| Issue or open question | What is known |
| --- | --- |
| The flash driver waits for the flash without a time limit | [When a write fails or stalls](#when-a-write-fails-or-stalls) has what follows from that. On the Atlantis boards the MCU pulls the flash's data output down, so a flash that is not connected reads as ready, and as zeroes: a job then fails with `no flash`. A flash whose output is stuck high stalls a job |
| A QUADSPI controller that is left busy makes the flash driver give up for good | The driver fails its next command after some seconds, and every command after that: the job fails with `read failed` or `write failed`, and every later probe or write with `read failed`, until the BMC is reset. The known cause is a speculative read, by the Cortex-M7, of the controller's memory-mapped window: the QUADSPI then runs its last read command again, and nothing collects it. The node `quadspi_memory` of the STM32F7 devicetree makes the MPU refuse access to that window, and the Atlantis board files keep the node for that reason |
| A BMC that halts on a fatal error during a job | It keeps the mux at the MCU until it is reset. A reset gives the flash back: on the Atlantis boards gpio-hogs have the mux at the SoC from boot, in MCUboot too |
| Who can write the flash | Whoever has the BMC's admin login can replace the host's boot firmware while the host is off, and have host power on refused for as long as a job runs. `CONFIG_APP_NOR=n` removes the writer. Whoever can type in the BMC shell can change the flash 128 bytes at a time with `hexdump write nor`, and the serial console asks for no login. `CONFIG_APP_HEXDUMP=n` removes that command |
| The EVB is not served | Its flash and mux are on a rail that is up only while the host has power: the flash cannot be written with the host off, and the board keeps its node for the flash disabled |
| Whose flash is it? | The BMC owns the flash while the host is off. When the host is powered on, the host owns the flash. The plan for the BMC's own firmware update on Atlantis keeps its second image on a SPI NOR outside the MCU (`boards/nucleo_f767zi_atlantis.overlay` has that layout, switched off), and the only SPI NOR on the SLT is this one. So the flash is to be shared. The devicetree of the Atlantis boards marks a megabyte of it for that update, the partitions `image-1` and `image-scratch` from 0xee0000 to 0xfdffff. Neither where WallaBMC's part lies nor how large it is to be is settled, because the layout of the host's part is not. Nothing uses the megabyte yet, and nothing protects it: MCUboot has no driver for this flash, the host has the whole flash while it runs, and the writer takes an image for any offset, that megabyte included |
| The QUADSPI data lines IO2 and IO3 | They reach the flash's write-protect and reset pins through the mux. In the single-line transfers that the writer makes, the QUADSPI drives IO2 low and IO3 high: ST's reference manuals say so, and the two pins read so at the MCU of the stand-in on 2026-12-11, where nothing is wired to them. So a job has the flash's write-protect pin low. Whether the SLT's flash can be written like that has not been tried |
| The chip select before the first job | The QUADSPI drives the flash's chip select only once the flash driver has started, at the first probe or write after a boot. That job, or a hold before it, connects the flash to the MCU's pin earlier. On the Atlantis SLT the MCU pulls the pin up from boot for that reason. The board has pull-ups of its own as well, 4.7K to P3V3: R212 on the MCU's side of the mux and R139 on the flash's |
| The state that the SoC's firmware leaves the flash in | The flash keeps its supply while the host is off, and the BMC does not reset it. Left in a mode that single-line commands do not reach, such as QPI, it would not answer until the board's power is cycled |
| The nor thread's stack | It has 2 KiB (`CONFIG_APP_NOR_STACK_SIZE`). On the stand-in it had used 720 bytes after every test of the board test but `reboot`, on 2026-12-11, when the writer drove the mux lines itself. What it uses on an Atlantis board has not been measured |
| Sizes and times | On the Atlantis SLT image the writer takes 16.8 KiB of flash, 2.7 KiB of the main RAM and 4.25 KiB of the DTCM: two builds compared by their sections, on 2026-12-17. On the stand-in, on 2026-12-11, with the image coming over HTTPS, a sector of 4 KiB took 26 ms to program, 58 ms to erase and 70 ms to erase and program, and the BMC went on answering pings and `GET /nor`: [nor-nucleo.md](nor-nucleo.md#6-what-it-measured). How long a write takes on an Atlantis board and how much it slows the BMC's other work have not been measured |

An earlier form of the writer met the busy controller on the stand-in
on 2026-11-27, in an image without the node:
[nor-nucleo.md](nor-nucleo.md#6-what-it-measured) has that, and what
the writer took there on 2026-12-11.

## Testing the flash writer

| Test | What it needs | What it covers | Does CI run it |
| --- | --- | --- | --- |
| [run_qemu_ci.py](../scripts/run_qemu_ci.py) | The `qemu_cortex_m3` build, which has the board validation build's commands | The jobs that need no image, on a simulated flash: a probe, a write of four bytes and a dump, a hold, the mux held meanwhile, as its lines and the `mux` command show, host power on refused meanwhile, a job of either writer that keeps the other writer's jobs out | yes |
| [run_qemu_nor.py](../scripts/run_qemu_nor.py) | A `qemu_cortex_m3` build with the Redfish server and without the SD card writer | The HTTP endpoints over plain HTTP: images that are sent whole, in pieces, at an offset, cut, aborted or turned down, with the simulated flash read out of the machine's memory and compared with what was sent, HTTP/2, the shell's `nor` commands during an upload, and `nor-write.py` | no |
| [run_qemu_hexdump.py](../scripts/run_qemu_hexdump.py) | A `qemu_cortex_m3` build with the test flash of `sim/test-devices` | The `hexdump` command: dumps of the flash and writes to it, with and without an erase, their limits and refusals, reads and writes that fail, a flash that stalls, and two shells at once | no |
| [test-nor.py](../scripts/bringup/test-nor.py) `--tty TTY BMC firmware` | A board whose flash the BMC can reach, and its console. **The flash is overwritten** | What the writer does with requests, on hardware and with a real flash, over HTTPS: the tests of the set `firmware`, which `test-nor.py --list` names | no |
| [run_nor_selftest.py](../scripts/bringup/run_nor_selftest.py) | No board. pyserial, as the test itself | `test-nor.py` itself, against the simulated board [nor_sim.py](../scripts/bringup/nor_sim.py). It does not run `src/nor.c` | no |

To test a change to `src/nor.c` or `src/nor_http.c` without a board:

```
west build -p always -b qemu_cortex_m3
scripts/run_qemu_ci.py build/zephyr/zephyr.elf
```

That run needs `qemu-system-arm` and `telnet`, and this computer's
port 5023 free. Then make the build for `run_qemu_nor.py` and run that
test: [qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#boot-flash-writer)
has both lines. That build has no TLS, so neither QEMU test sends an
image over HTTPS. The simulated flash has no ID, always answers and
never fails, and its sectors are of 512 bytes. So these two tests do
not take the firmware through an ID and its size check, a sector of
4 KiB, a flash that does not answer, a failed transfer or a read-back
that differs. No test makes the firmware end a job with
`flash mux held` or `flash mux not routed` either: each was made to
happen by hand, on QEMU, on 2026-12-17. `run_qemu_hexdump.py` has a
test flash in front of the simulated one, which fails a read or a
write and answers late when the test asks for it. With writes of a few
bytes it takes the writer's sector code through a failed read, a
failed write, a write that fails after its erase, and a flash that
answers after 36 s:
[qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#hexdump-command) has
its build. The test flash has no ID either, keeps the sectors of 512
bytes and returns what the simulated flash holds. So no QEMU test
takes the firmware through an ID and its size check, a sector of
4 KiB or a read-back that differs.

With a board, run `scripts/bringup/test-nor.py -k --tty TTY BMC firmware`.
`BMC` is the BMC's address and `TTY` its serial console, where the
test types the shell's `nor` commands. [nor-slt.md](nor-slt.md) says
what the run needs and how to read its result, and
[nor-nucleo.md](nor-nucleo.md) describes the bench that stands in for
the Atlantis SLT: a NUCLEO-F756ZG with a flash module on jumper wires.

The writer has run on QEMU, on 2026-12-17: `run_qemu_ci.py` against
the build that CI tests, and `run_qemu_nor.py` against the build made
for it, over plain HTTP. Built as a Linux program (Zephyr's
`native_sim`), on a bed that is not in this repository, it took images
over HTTPS on the same day, from `nor-write.py` and from curl. On both
beds the flash is behind a board mux whose lines drive nothing. The
form before this one, which drove the mux lines itself where this one
holds the mux through the BMC's mux subsystem, wrote the flash module
of a NUCLEO-F756ZG that stands in for the Atlantis SLT on 2026-12-11,
with images over HTTPS. An earlier form, with the same per-sector
logic behind another interface, had written that module on 2026-11-27
and 2026-11-30. No Atlantis board has run any form of it, and no
board the present one.
The board test, `test-nor.py`, has run on that stand-in, against the
firmware on QEMU and against that Linux program:
[nor-slt.md](nor-slt.md#what-has-run-where) has the detail.

After a change to `scripts/bringup/test-nor.py` or to `nor_sim.py`, run
`scripts/bringup/run_nor_selftest.py`. It runs the test against
simulated boards, a healthy one and one or more for each fault, and
checks the verdicts, the explanations and what the simulated board was
left with. It takes about two minutes, and under three with `--slow`,
which adds, among others, the only case for the fault `busy`; its
`--help` says more. A pass says that the test reports what the
simulated board does. The simulated board was written from the
same reading of `src/nor.c` as the test and knows nothing of a real
board's wiring or timing, and no self-test can say that an explanation
is true. `scripts/bringup/board-test.py` drives the same simulated board
for its `nor` group: after a change to `nor_sim.py` or to that group,
run `scripts/bringup/run_board_selftest.py` as well.
