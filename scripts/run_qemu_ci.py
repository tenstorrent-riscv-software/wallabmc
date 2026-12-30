#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0

import re
import subprocess
import sys
import threading
import time
import os

def getline(proc, procname, start_time, timeout_sec):
    if time.time() - start_time > timeout_sec:
        print("\n!!! [Test Runner] TIMEOUT: Test took too long !!!")
        raise RuntimeError(f"Timed out waiting for {procname} stdout line.")
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError(f"Broken pipe waiting for {procname} stdout line.")
    print(f"|{procname}|{line.rstrip()}") # Print to CI logs
    return line


def uart_cmd(proc, cmd, start_time, timeout_sec):
    """Type a command at the UART shell, return its output up to the next prompt."""
    proc.stdin.write(cmd + "\n")
    proc.stdin.flush()

    text = ""
    try:
        while True:
            if time.time() - start_time > timeout_sec:
                print("\n!!! [Test Runner] TIMEOUT: Test took too long !!!")
                raise RuntimeError(f"Timed out waiting for '{cmd}' to finish.")
            c = proc.stdout.read(1)
            if not c:
                raise RuntimeError(f"Broken pipe waiting for '{cmd}' to finish.")
            # No newline follows the prompt, and the shell colours it
            text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text + c)
            # Look for the command with its newline, because a log line may
            # hold the command's words
            echo = text.find(cmd + "\n")
            if echo >= 0 and text.endswith("uart:~$ "):
                return text[echo + len(cmd):]
    finally:
        # Print what came, also when the command fails: a fault shows here
        for line in text.splitlines():
            print(f"|BMC|{line.rstrip()}") # Print to CI logs


def expect(out, want):
    if want not in out:
        raise RuntimeError(f"Expected '{want}'")


def sd_status(proc, start_time, timeout_sec):
    """Return 'sd status' once the job is over."""
    # uart_cmd() fails once the whole test has taken too long
    while True:
        out = uart_cmd(proc, "sd status", start_time, timeout_sec)
        if ": idle" in out:
            return out
        time.sleep(0.2)


def nor_status(proc, start_time, timeout_sec):
    """Return 'nor status' once the job is over."""
    # uart_cmd() fails once the whole test has taken too long
    while True:
        out = uart_cmd(proc, "nor status", start_time, timeout_sec)
        if ": idle" in out:
            return out
        time.sleep(0.2)


# The three lines of the simulated boot flash's mux: the data register of
# the GPIO port that boards/qemu_cortex_m3.overlay puts them on
MUX_LINES = "devmem 0x400053fc"


def run_qemu_ci():
    # --- CONFIGURATION ---
    # Load from CI environment variables or use defaults for local testing
    timeout_sec = int(os.environ.get("TEST_TIMEOUT", "60"))

    # How long to wait after sending 'shutdown' before forcing a kill
    grace_period = 1.0

    # We assume 'west' is in the PATH (provided by the CI venv)
    #west_cmd = ["west", "build", "-t", "run"]
    qemu_cmd = f"qemu-system-arm -M lm3s6965evb -nographic -kernel {sys.argv[1]} -net nic,model=stellaris -net user,hostfwd=tcp::5023-:23".split()
    telnet_cmd = "telnet localhost 5023".split()

    qemu_proc = None
    telnet_proc = None
    watchdog = None

    print(f"--- [Test Runner] Starting Cycle ---")

    try:
        # Start QEMU
        print(f"--- [Test Runner] Device found. Launching QEMU... ---")
        qemu_proc = subprocess.Popen(
            qemu_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=0 # Unbuffered I/O
        )

        # A BMC that has stopped printing would block a read for ever
        def give_up():
            print("\n!!! [Test Runner] TIMEOUT: killing QEMU !!!")
            qemu_proc.kill()

        watchdog = threading.Timer(timeout_sec + 5, give_up)
        watchdog.start()

        start_time = time.time()
        shutdown_sent_time = None
        cmd_sent = False
        forced_success = False
        seen_prompt = False
        seen_dhcp = False

        # Wait for console prompt and DHCP lease
        while not seen_dhcp:
            line = getline(qemu_proc, "BMC", start_time, timeout_sec)
            if "Address: " in line:
                seen_dhcp = True
            if "uart:~$" in line:
                seen_prompt = True

        qemu_proc.stdin.write("\n")
        qemu_proc.stdin.flush()

        while not seen_prompt:
            line = getline(qemu_proc, "BMC", start_time, timeout_sec)
            if "uart:~$" in line:
                seen_prompt = True

        # Nothing has run yet
        out = uart_cmd(qemu_proc, "sd status", start_time, timeout_sec)
        expect(out, "last job: none")

        # The RAM disk that stands in for an SD card
        out = uart_cmd(qemu_proc, "sd probe", start_time, timeout_sec)
        expect(out, "card: 4 sectors")

        # A dump of the end of its first sector, which holds zeros
        out = uart_cmd(qemu_proc, "hexdump sd 0x1f0 16", start_time, timeout_sec)
        expect(out, "0x000001f0: 00 00 00 00 00 00 00 00  00 00 00 00 00 00 00 00 "
                    "|........ ........|")
        out = uart_cmd(qemu_proc, "sd status", start_time, timeout_sec)
        expect(out, "last job: hexdump ok")

        # A write of that sector's last two bytes, which the dump then
        # shows. A line that has fewer bytes than it announces is refused
        out = uart_cmd(qemu_proc, "hexdump write sd 0x1fe 2 55aa", start_time, timeout_sec)
        expect(out, "sd: wrote 2 bytes at 0x1fe")
        out = uart_cmd(qemu_proc, "hexdump write sd 0x1f0 3 1122", start_time, timeout_sec)
        expect(out, "bytes announced 3, given 2")
        out = uart_cmd(qemu_proc, "hexdump sd 0x1f0 16", start_time, timeout_sec)
        expect(out, "0x000001f0: 00 00 00 00 00 00 00 00  00 00 00 00 00 00 55 aa "
                    "|........ ......U.|")

        # A hold: the slot is powered and the card is left alone
        out = uart_cmd(qemu_proc, "sd hold 1", start_time, timeout_sec)
        expect(out, "ramdisk: held for 1 s")
        out = sd_status(qemu_proc, start_time, timeout_sec)
        expect(out, "last job: hold ok")

        # An abort in the last second of a hold counts too. Both lines go out
        # in one write, so the shell runs the abort as soon as the hold has
        # begun. If this machine was slow and needed half a second or more
        # for that, a hold that ended ok proves nothing: try again
        for attempt in range(5):
            began = time.time()
            qemu_proc.stdin.write("sd hold 1\nsd abort\n")
            uart_cmd(qemu_proc, "sd status", start_time, timeout_sec)
            in_time = time.time() - began < 0.5
            out = sd_status(qemu_proc, start_time, timeout_sec)
            if in_time or "last job: failed: aborted" in out:
                break
        expect(out, "last job: failed: aborted")

        out = uart_cmd(qemu_proc, "sd hold 30", start_time, timeout_sec)
        expect(out, "ramdisk: held for 30 s")

        # Host power on is refused while a job holds the slot
        out = uart_cmd(qemu_proc, "power on", start_time, timeout_sec)
        expect(out, "power on failed (err=-16)")

        # And so is a power off, which would cut the slot's rail
        out = uart_cmd(qemu_proc, "power off", start_time, timeout_sec)
        expect(out, "power off failed (err=-16)")

        # And so is a job of the boot flash writer: host power has one
        # borrower at a time
        out = uart_cmd(qemu_proc, "nor probe", start_time, timeout_sec)
        expect(out, "nor probe failed: host power operation in progress (err=-16)")

        # And so is a dump: the slot has one job at a time
        out = uart_cmd(qemu_proc, "hexdump sd 0", start_time, timeout_sec)
        expect(out, "hexdump sd failed: a job is already running")

        uart_cmd(qemu_proc, "sd abort", start_time, timeout_sec)
        out = sd_status(qemu_proc, start_time, timeout_sec)
        expect(out, "last job: failed: aborted")

        # Nothing has run yet: the probe that was refused is no job
        out = uart_cmd(qemu_proc, "nor status", start_time, timeout_sec)
        expect(out, "last job: none")

        # The flash's mux is on the host's route, and nobody routes it by hand
        out = uart_cmd(qemu_proc, "mux BootFlash BMC", start_time, timeout_sec)
        expect(out, "BootFlash is routed only by the BMC subsystem that holds it")
        out = uart_cmd(qemu_proc, "mux BootFlash", start_time, timeout_sec)
        expect(out, "of SoC BMC Off, not routed by hand")

        # The simulated flash that stands in for the host's boot flash
        out = uart_cmd(qemu_proc, "nor probe", start_time, timeout_sec)
        expect(out, "flash: no ID, 4 sectors")

        # A write across two of its sectors, which were blank, and a dump
        out = uart_cmd(qemu_proc, "hexdump write nor 0x1fe 4 a1b2c3d4", start_time, timeout_sec)
        expect(out, "nor: wrote 4 bytes at 0x1fe")
        out = uart_cmd(qemu_proc, "hexdump nor 0x1f8 16", start_time, timeout_sec)
        expect(out, "0x000001f8: ff ff ff ff ff ff a1 b2  c3 d4 ff ff ff ff ff ff "
                    "|........ ........|")
        out = uart_cmd(qemu_proc, "nor status", start_time, timeout_sec)
        expect(out, "last job: hexdump ok")

        # A hold: the mux is at the BMC and the flash is left alone
        out = uart_cmd(qemu_proc, "nor hold 1", start_time, timeout_sec)
        expect(out, "simflash: held for 1 s")
        out = nor_status(qemu_proc, start_time, timeout_sec)
        expect(out, "last job: hold ok")

        # An abort in the last second of a hold counts too, as for the SD
        # slot above
        for attempt in range(5):
            began = time.time()
            qemu_proc.stdin.write("nor hold 1\nnor abort\n")
            uart_cmd(qemu_proc, "nor status", start_time, timeout_sec)
            in_time = time.time() - began < 0.5
            out = nor_status(qemu_proc, start_time, timeout_sec)
            if in_time or "last job: failed: aborted" in out:
                break
        expect(out, "last job: failed: aborted")

        out = uart_cmd(qemu_proc, "nor hold 30", start_time, timeout_sec)
        expect(out, "simflash: held for 30 s")

        # The writer holds the mux on its route to the BMC meanwhile
        out = uart_cmd(qemu_proc, "mux BootFlash", start_time, timeout_sec)
        expect(out, "of SoC BMC Off, on BMC for simflash, not routed by hand")

        # The mux is at the BMC meanwhile: both selects high, enable low
        out = uart_cmd(qemu_proc, MUX_LINES, start_time, timeout_sec)
        expect(out, "Read value 0x6")

        # Host power on is refused while a job holds the flash
        out = uart_cmd(qemu_proc, "power on", start_time, timeout_sec)
        expect(out, "power on failed (err=-16)")

        # And so is a job of the SD card writer, a dump too
        out = uart_cmd(qemu_proc, "sd probe", start_time, timeout_sec)
        expect(out, "sd probe failed: host power operation in progress (err=-16)")
        out = uart_cmd(qemu_proc, "hexdump sd 0", start_time, timeout_sec)
        expect(out, "hexdump sd failed: host power operation in progress (err=-16)")

        # And a dump of the flash: it has one job at a time
        out = uart_cmd(qemu_proc, "hexdump nor 0", start_time, timeout_sec)
        expect(out, "hexdump nor failed: a job is already running")

        # A power off is not refused: a job of the flash writer holds no
        # host rail. Host power on stays locked out behind it
        out = uart_cmd(qemu_proc, "power off", start_time, timeout_sec)
        if "power off failed" in out:
            raise RuntimeError("Host power off refused during a flash job.")
        out = uart_cmd(qemu_proc, "power on", start_time, timeout_sec)
        expect(out, "power on failed (err=-16)")

        uart_cmd(qemu_proc, "nor abort", start_time, timeout_sec)
        out = nor_status(qemu_proc, start_time, timeout_sec)
        expect(out, "last job: failed: aborted")

        # A job that is over gives the flash back
        out = uart_cmd(qemu_proc, MUX_LINES, start_time, timeout_sec)
        expect(out, "Read value 0x0")
        out = uart_cmd(qemu_proc, "mux BootFlash", start_time, timeout_sec)
        expect(out, "of SoC BMC Off, not routed by hand")

        # A job that is over gives the host back
        out = uart_cmd(qemu_proc, "power on", start_time, timeout_sec)
        if "power on failed" in out:
            raise RuntimeError("Host power on refused after the SD job and the flash job.")
        out = uart_cmd(qemu_proc, "power state", start_time, timeout_sec)
        expect(out, "Host power state: on")

        # And the slot and the flash are the host's while it is on
        out = uart_cmd(qemu_proc, "sd probe", start_time, timeout_sec)
        expect(out, "host is not off")
        out = uart_cmd(qemu_proc, "nor probe", start_time, timeout_sec)
        expect(out, "host is not off")
        out = uart_cmd(qemu_proc, "hexdump sd 0", start_time, timeout_sec)
        expect(out, "hexdump sd failed: host is not off")
        out = uart_cmd(qemu_proc, "hexdump write sd 0 1 00", start_time, timeout_sec)
        expect(out, "hexdump write sd failed: host is not off")
        out = uart_cmd(qemu_proc, "hexdump nor 0", start_time, timeout_sec)
        expect(out, "hexdump nor failed: host is not off")

        # Network is up, run telnet
        print(f"--- [Test Runner] Network up. Connecting telnet... ---")
        telnet_proc = subprocess.Popen(
            telnet_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=0 # Unbuffered I/O
        )

        while True:
            line = getline(telnet_proc, "Telnet", start_time, timeout_sec)
            if "Escape character is" in line:
                break

        # remotely power off the BMC from telnet
        print("|Telnet|~$bmc poweroff") # Print to CI logs
        telnet_proc.stdin.write("bmc poweroff\n")
        telnet_proc.stdin.flush()

        while True:
            line = getline(qemu_proc, "BMC", start_time, timeout_sec)
            if "Poweroff BMC" in line:
                break

    except Exception as e:
        print(f"\n!!! [Test Runner] EXCEPTION: {e}")
        raise

    finally:
        if watchdog:
            watchdog.cancel()
        if qemu_proc and qemu_proc.poll() is None:
            print("--- [Test Runner] Cleaning up QEMU ---")
            qemu_proc.terminate()
            qemu_proc.wait()

if __name__ == "__main__":
    run_qemu_ci()
