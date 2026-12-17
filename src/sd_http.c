/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * HTTP endpoints of the SD card writer (src/sd.c). Both need the admin
 * login. They are not Redfish.
 *
 * GET /sd
 *	200 and the state of the slot and of its last job, as JSON.
 *
 * POST /sd/write
 *	The body is a raw image, or one piece of it when the request has
 *	"Content-Range: bytes first-last/total". Pieces come in order, as
 *	for a firmware upload. A request without the header, or with
 *	first 0, starts a write. Any other continues the write that is
 *	under way.
 *
 *	204: the BMC has the bytes of this request. This is not the result
 *	of the write: after the last byte of the image the BMC finishes
 *	the write and reads the card back. Poll GET /sd until "state" is
 *	"idle", then check "result" and "crc32".
 *
 *	Any other answer: the request failed. The handler's 500, and its
 *	400 for a body that ended short, can come after part of the body
 *	was taken. Both end the write.
 *	401 no login.
 *	411 no Content-Length.
 *	416 a Content-Range that is malformed or does not fit its total.
 *	400 the length and the range disagree, the body is shorter than
 *	    its Content-Length, or a request without Content-Range lost
 *	    a header that the server did not keep.
 *	409 not now: the host is not off, a host power off did not
 *	    complete, a host power operation is in progress, a job has
 *	    the slot or another borrower has host hardware, the piece is
 *	    not the next one, or the slot did not initialise.
 *	500 the write has failed, or the card took no data for 5 s and
 *	    the write was cancelled. GET /sd says why once the job is over.
 *
 *	A write whose sender goes away fails when the connection closes,
 *	or after 60 s without data.
 *
 *	An answer other than 204 can come before the body has ended. The
 *	server ends that answer only when the request ends, so stop
 *	sending and close the connection. While one client is inside a
 *	request here, the server answers every other client a 409 of its
 *	own and closes that connection. A connection that asks to go on
 *	as HTTP/2 ("Upgrade: h2c") gets the server's 500. One that asks
 *	for a protocol that the server does not have gets the server's
 *	426. Both are closed, and nothing is taken from them. Over HTTPS
 *	no TLS record may be larger than
 *	CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN. docs/sd-card.md has the fields
 *	of GET /sd and the rest.
 */
#include <zephyr/kernel.h>
#include <zephyr/data/json.h>
#include <zephyr/logging/log.h>
#include <zephyr/net/socket.h>
#include <stdio.h>

#include "http.h"
#include "power.h"
#include "sd.h"

/* One log module with sd.c */
LOG_MODULE_DECLARE(wallabmc_sd, LOG_LEVEL_INF);

struct sd_json_status {
	const char *slot;
	const char *state;
	bool stalled;
	bool host_off;
	uint64_t size;
	uint64_t done;
	uint64_t card_size;
	const char *result;
	const char *error;
	const char *crc32;
	const char *card_detect;
	bool boot_signature;
};
static const struct json_obj_descr sd_status_descr[] = {
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, slot, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, state, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, stalled, JSON_TOK_TRUE),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, host_off, JSON_TOK_TRUE),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, size, JSON_TOK_UINT64),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, done, JSON_TOK_UINT64),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, card_size, JSON_TOK_UINT64),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, result, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, error, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, crc32, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, card_detect, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct sd_json_status, boot_signature, JSON_TOK_TRUE),
};

/* GET /sd */
static int sd_get_handler(struct http_resource_user_data *user_data)
{
	struct sd_status st;
	char crc32[9];

	sd_get_status(&st);
	snprintf(crc32, sizeof(crc32), "%08x", st.crc32);

	const struct sd_json_status status = {
		.slot = st.name,
		.state = st.state_name,
		.stalled = st.stalled,
		.host_off = host_power_state() == 0,
		.size = st.size,
		.done = st.done,
		.card_size = st.card_size,
		.result = st.result < 0 ? "failed" : st.result == 0 ? "ok" : "none",
		.error = st.result < 0 ? st.error : "",
		.crc32 = crc32,
		.card_detect = st.card_detect < 0 ? "" :
			       st.card_detect ? "present" : "absent",
		.boot_signature = st.boot_sig,
	};

	if (json_obj_encode(sd_status_descr, ARRAY_SIZE(sd_status_descr),
			    &status, user_data_json_append, user_data) < 0) {
		LOG_ERR("Failed to encode SD status");
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

HTTP_HANDLER(sd, "/sd",
	     true, /* require auth */
	     sd_get_handler, NULL, NULL);

/*
 * Limit the receive window of a connection that brings an image to a
 * third of the RX buffer pool, and to no less than one frame. With the
 * project's default window an image that waits for the card fills the
 * pool, and the Ethernet driver drops the frames of other connections.
 */
#define SD_RCVBUF	CLAMP(CONFIG_NET_BUF_RX_COUNT * CONFIG_NET_BUF_DATA_SIZE / 3,	\
			      1500, UINT16_MAX)

/*
 * Bytes still to come of the body of the request that is being served.
 * 0 once it has its answer, and while no request is served. The handler
 * keeps nothing else: the writer knows where a write stands.
 */
static uint64_t sd_left;

/*
 * Start a request: check its login and its headers, and tell the writer
 * which bytes it brings. Returns 0, or the HTTP status that turns the
 * request down. sd_left then stays 0.
 */
static int sd_request_begin(struct http_client_ctx *client,
			    const struct http_request_ctx *request_ctx,
			    struct http_response_ctx *response_ctx)
{
	uint64_t length, first = 0, last = 0, total = 0;
	int rcvbuf = SD_RCVBUF;
	int nodelay = 1;
	int ret;

	/*
	 * If the request before still waits for data, the server never
	 * passed on its end: its client has reset the HTTP/2 stream or
	 * ended it early with trailers, or bytes behind an HTTP/1.1 body
	 * were taken for another request. Cancel that write.
	 */
	if (sd_left > 0) {
		sd_write_cancel();
	}
	sd_left = 0;

	if (validate_auth(client) < 0) {
		set_unauth_response(client, response_ctx);
		return HTTP_401_UNAUTHORIZED;
	}

	length = get_content_length(client);
	if (length == 0) {
		LOG_ERR("SD write: no content-length");
		return HTTP_411_LENGTH_REQUIRED;
	}

	ret = get_content_range(client, &first, &last, &total);
	if (ret == -EINVAL) {
		LOG_ERR("SD write: bad content-range");
		return HTTP_416_RANGE_NOT_SATISFIABLE;
	}
	if (ret == -ENOENT) {
		/*
		 * Without a Content-Range the body is the whole image. The
		 * server drops a header that is too long for it and does not
		 * say which one, so turn down a request that lost a header:
		 * a piece without its range would be written as an image.
		 */
		if (request_ctx->headers_status == HTTP_HEADER_STATUS_DROPPED) {
			LOG_ERR("SD write: a header was dropped");
			return HTTP_400_BAD_REQUEST;
		}
		total = length;
	} else if (length != last - first + 1) {
		LOG_ERR("SD write: content-range doesn't match the content-length");
		return HTTP_400_BAD_REQUEST;
	}

	ret = sd_write_begin(total, first);
	if (ret < 0) {
		LOG_ERR("SD write: %llu bytes at %llu of %llu refused (err=%d)",
			length, first, total, ret);
		return HTTP_409_CONFLICT;
	}
	sd_left = length;

	/* An offloaded TCP stack does not use Zephyr's buffer pool */
	if (!IS_ENABLED(CONFIG_NET_SOCKETS_OFFLOAD)) {
		(void)zsock_setsockopt(client->fd, ZSOCK_SOL_SOCKET, ZSOCK_SO_RCVBUF,
				       &rcvbuf, sizeof(rcvbuf));
	}
	/*
	 * The server sends an answer in several parts. Without this option
	 * each part after the first waits for the client's delayed ACK,
	 * which costs 40 ms for every piece of an image.
	 */
	(void)zsock_setsockopt(client->fd, NET_IPPROTO_TCP, ZSOCK_TCP_NODELAY,
			       &nodelay, sizeof(nodelay));

	return 0;
}

/* The handler of POST /sd/write counts on this: see its point 4 */
BUILD_ASSERT(CONFIG_HTTP_SERVER_MAX_STREAMS == 1,
	     "POST /sd/write needs a connection to have one HTTP/2 stream");

/*
 * POST /sd/write. The handler works as the firmware upload's does: it
 * checks the headers on the first call of a request, passes the body on
 * as it comes, answers, and drops what still comes of a request that
 * has its answer. Four things about Zephyr's HTTP server shape it:
 *
 * 1. If an answer leaves final_chunk clear, the server ends the answer
 *    itself when the request ends. Over HTTP/2 that is the only way a
 *    request that ends with a DATA frame gets its call with
 *    HTTP_SERVER_TRANSACTION_COMPLETE, and another client the resource.
 *    So the handler never sets final_chunk. set_unauth_response() does
 *    set it, which does no harm: over HTTP/2 a call with headers is
 *    never the last one of its request.
 * 2. Over HTTP/2 the end of a request can come after its last byte, in
 *    a frame of its own, and the server does not hold a body to its
 *    Content-Length. So the handler counts the bytes of the request and
 *    answers with the last one that was announced. If a request with
 *    a body to come ends with its headers, the server sends a 200 of
 *    its own before the handler hears of the end.
 * 3. Every call with headers starts a request, and the login is checked
 *    before any of its body is taken. Over HTTP/2 a client can end a
 *    body with headers of its own (trailers), and the server passes
 *    them on like a request's. Without a login they get a 401, which
 *    the server drops when the request has its answer.
 * 4. The server lets one client at a time use the resource, and calls
 *    the handler for that client only. That needs a connection to have
 *    one HTTP/2 stream at a time, which the project's Kconfig sets. And
 *    the server does not keep to it on a connection that asked to go on
 *    from HTTP/1.1 as HTTP/2 ("Upgrade: h2c"). So the handler takes
 *    nothing from such a connection, and the error makes the server
 *    close it. HTTP/2 from the start of a connection is not affected.
 *    A request that asks for a protocol that the server does not have
 *    gets the server's 426 and is still passed on. The server would
 *    drop the handler's answer, so the handler takes nothing from it
 *    either.
 */
static int sd_write_handler(struct http_client_ctx *client,
			    enum http_transaction_status status,
			    const struct http_request_ctx *request_ctx,
			    struct http_response_ctx *response_ctx,
			    void *user_data)
{
	size_t len;
	int code;
	int ret;

	ARG_UNUSED(user_data);

	if (status == HTTP_SERVER_TRANSACTION_ABORTED ||
	    status == HTTP_SERVER_TRANSACTION_COMPLETE) {
		if (sd_left > 0) {
			/* The connection closed inside the body */
			sd_write_cancel();
		}
		sd_left = 0;
		return 0;
	}

	if (client->http2_upgrade || client->has_upgrade_header) {
		return -ENOTCONN;
	}

	if (request_ctx->headers_status != HTTP_HEADER_STATUS_NONE) {
		response_ctx->status = sd_request_begin(client, request_ctx, response_ctx);
	}

	if (sd_left == 0) {
		/* The request has its answer: drop what still comes of it */
		return 0;
	}

	/* sd_write_data() sleeps while the card is busy, for 5 s at most */
	len = MIN(request_ctx->data_len, sd_left);
	ret = sd_write_data(request_ctx->data, len);
	sd_left -= len;
	if (ret < 0) {
		code = HTTP_500_INTERNAL_SERVER_ERROR;
	} else if (sd_left == 0) {
		code = HTTP_204_NO_CONTENT;
	} else if (status == HTTP_SERVER_REQUEST_DATA_FINAL) {
		/* The body was shorter than its Content-Length */
		code = HTTP_400_BAD_REQUEST;
	} else {
		return 0;
	}

	if (code != HTTP_204_NO_CONTENT) {
		LOG_ERR("SD write: failed with %llu bytes of the request to come (err=%d)",
			sd_left, ret);
		/* This request brings the write no more data */
		sd_write_cancel();
		sd_left = 0;
	}
	response_ctx->status = code;

	return 0;
}

HTTP_HANDLER_RAW(sd_write, "/sd/write", BIT(HTTP_POST), NULL,
		 sd_write_handler);
