#!/bin/bash
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
#
# Check that websocket control frames sent to the host console websocket
# (/console/host) aren't written to the host, on a live device whose host
# console UART is looped back, so that what is written to the host comes
# back in the console log. On a Nucleo that's a wire from D1 (USART6 TX)
# to D0 (USART6 RX) on CN10.
#
# Only data frames should be console input. A ping's payload, or the
# status code in a close frame, must not reach the host: a close with
# status 1000 is 0x03 0xe8, and 0x03 is Ctrl-C.
#
# The test logs in to the host console websocket and sends a marker as
# console input, a ping with payload 0x03, a second marker, then a close
# with status 1000. Then it connects again and reads back the console log:
# nothing may come between the two markers, nor straight after the
# second.
#
# THIS WRITES TO THE HOST CONSOLE. Don't run it against a device with a
# real host attached to its host console.
#
# The frames are written with printf and sent with openssl s_client, over
# HTTPS only. The admin password is needed, set BMC_PASS if it isn't
# "admin".
#
# Exit status: 0 if the test passed, 1 if it failed, 2 if it couldn't be
# run, eg. the host console isn't looped back.
#
# Usage: test-websocket-loopback.sh [IP]
#   IP     Target device address (default: 192.168.1.110)

set -u

for tool in curl openssl od awk; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		echo "$tool not installed" >&2
		exit 2
	fi
done

usage() {
	cat <<'USAGE'
Usage: test-websocket-loopback.sh [IP]
  IP     Target device address (default: 192.168.1.110)

Needs the host console UART looped back. Set BMC_PASS for an admin
password other than "admin".
USAGE
}

IP=""
for arg in "$@"; do
	case "$arg" in
	-h|--help) usage; exit 0 ;;
	-*) echo "Unknown option: $arg" >&2; usage >&2; exit 2 ;;
	*) IP="$arg" ;;
	esac
done
IP="${IP:-192.168.1.110}"
BMC_PASS="${BMC_PASS:-admin}"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
# Writing to a connection the server has closed mustn't kill the script
trap '' PIPE

KEY="$(printf 'the sample nonce' | openssl base64)"

# A frame from the client, masked with a zero key, which leaves the payload
# as it is. $1 is the first byte (FIN and opcode) in hex, $2 the payload,
# which must be shorter than 126 bytes.
frame() {
	printf "\\x$1\\x$(printf %02x $(( ${#2} | 0x80 )))\\x00\\x00\\x00\\x00%s" "$2"
}

# Open the host console websocket and log in, run $1 to send more, then
# keep reading for $3 seconds. What the server sent is saved in $2.
#
# Nothing is sent after the upgrade request until the server has
# answered it: bytes that arrive with the request are read by the HTTP
# server, and lost, rather than being passed on to the websocket.
#
# With -no_ign_eof (-quiet would ignore it) openssl s_client closes the
# connection when its input ends, so $3 is how long the server has to
# send.
session() {
	local out i

	rm -f "$TMP/in"
	mkfifo "$TMP/in"
	timeout 20 openssl s_client -quiet -no_ign_eof -connect "$IP:443" \
		< "$TMP/in" > "$2" 2>/dev/null &
	exec {out}> "$TMP/in"

	printf 'GET /console/host HTTP/1.1\r\nHost: %s\r\n' "$IP" >&"$out"
	printf 'Connection: Upgrade\r\nUpgrade: websocket\r\n' >&"$out"
	printf 'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: %s\r\n\r\n' \
		"$KEY" >&"$out"

	# Wait for the blank line that ends the response headers
	for i in $(seq 100); do
		grep -qx $'\r' "$2" 2>/dev/null && break
		sleep 0.1
	done

	if head -n1 "$2" | grep -q '^HTTP/1.1 101'; then
		{
			frame 81 "Auth:admin_$BMC_PASS"
			sleep 0.5
			"$1"
		} >&"$out" 2>/dev/null
		sleep "$3"
	fi
	exec {out}>&-
	wait
}

# The console data in the server's data frames in $1, as hex bytes each
# followed by a space. The server doesn't mask its frames.
console_data() {
	od -An -v -tu1 "$1" | awk '
	{ for (i = 1; i <= NF; i++) b[n++] = $i }
	END {
		for (i = 3; i < n; i++)
			if (b[i-3] == 13 && b[i-2] == 10 && b[i-1] == 13 && b[i] == 10) {
				p = i + 1
				break
			}
		while (p && p + 1 < n) {
			op = b[p] % 16
			len = b[p+1] % 128
			p += 2
			if (len == 126) {
				len = b[p] * 256 + b[p+1]
				p += 2
			} else if (len == 127) {
				len = 0
				for (k = 0; k < 8; k++)
					len = len * 256 + b[p+k]
				p += 8
			}
			if (op <= 2)	# continuation, text or binary
				for (k = 0; k < len && p + k < n; k++)
					printf "%02x ", b[p+k]
			p += len
		}
	}'
}

hex() {
	printf '%s' "$1" | od -An -v -tx1 | tr -s ' \n' ' ' | sed 's/^ //'
}

echo ">>> Checking the admin password with Redfish"
code="$(curl -sk -o /dev/null -w '%{http_code}' -u "admin:$BMC_PASS" \
	"https://$IP/redfish/v1/Managers")"
if [ "$code" != 200 ]; then
	echo "Can't log in to https://$IP/redfish/v1/Managers (HTTP $code)," \
	     "is BMC_PASS right?" >&2
	exit 2
fi

MARKER1="loopback-$$-$RANDOM-1"
MARKER2="loopback-$$-$RANDOM-2"

send_frames() {
	frame 81 "$MARKER1"
	sleep 0.5
	printf '\x89\x81\x00\x00\x00\x00\x03'		# ping, payload 0x03
	sleep 0.5
	frame 81 "$MARKER2"
	sleep 0.5
	printf '\x88\x82\x00\x00\x00\x00\x03\xe8'	# close, status 1000
}

nothing() {
	:
}

echo ">>> Sending a marker, a ping with payload 0x03, a marker and a close" \
     "with status 1000 to wss://$IP/console/host"
session send_frames "$TMP/send.out" 1
if ! head -n1 "$TMP/send.out" | grep -q '^HTTP/1.1 101'; then
	echo "https://$IP/console/host didn't upgrade to a websocket:" \
	     "$(head -n1 "$TMP/send.out" | tr -d '\r')" >&2
	exit 2
fi

# Let the loopback bring it all back before reading the log
sleep 1
echo ">>> Reading back the host console log"
session nothing "$TMP/read.out" 3
data="$(console_data "$TMP/read.out")"

m1="$(hex "$MARKER1")"
m2="$(hex "$MARKER2")"
case "$data" in
*"$m1"*"$m2"*) ;;
*)
	echo "The markers sent as console input didn't come back, is the" \
	     "host console looped back?" >&2
	echo "Read $(( ${#data} / 3 )) bytes of console log." >&2
	exit 2
	;;
esac

between="${data#*"$m1"}"
between="${between%%"$m2"*}"
after="${data#*"$m2"}"

failed=0
if [ -z "$between" ]; then
	echo "PASS: a ping's payload isn't written to the host"
else
	echo "FAIL: a ping's payload is written to the host: $between" >&2
	failed=1
fi
if [ "${after:0:6}" != "03 e8 " ]; then
	echo "PASS: a close frame's status code isn't written to the host"
else
	echo "FAIL: a close frame's status code is written to the host: 03 e8" >&2
	failed=1
fi

echo
if [ "$failed" -ne 0 ]; then
	echo "Websocket control frames are written to the host console" >&2
	exit 1
fi
echo "All websocket loopback tests passed"
