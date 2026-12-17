/*
 * SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 *
 * HTTP endpoints of the boot flash writer (src/nor.c). Both need the
 * admin login. They are not Redfish.
 *
 * GET /nor
 *	200 and the state of the flash and of its last job, as JSON.
 *
 * POST /nor/write[?offset=N]
 *	The body is an image, or one piece of it when the request has
 *	"Content-Range: bytes first-last/total". The image goes into the
 *	flash at byte N, 0 without the query: a decimal number with no
 *	leading zero, or a hexadecimal one behind 0x. Pieces come in
 *	order, as for a firmware upload, each with the same N. A request
 *	without the header, or with first 0, starts a write. Any other
 *	continues the write that is under way.
 *
 *	204: the BMC has the bytes of this request. This is not the result
 *	of the write: after the last byte of the image the BMC finishes
 *	the write. Poll GET /nor until "state" is "idle", then check
 *	"result" and "crc32".
 *
 *	Any other answer: the request failed. The handler's 500, and its
 *	400 for a body that ended short, can come after part of the body
 *	was taken. Both end the write.
 *	401 no login.
 *	411 no Content-Length.
 *	416 a Content-Range that is malformed or does not fit its total.
 *	400 a query that is not "offset=N", the length and the range
 *	    disagree, the body is shorter than its Content-Length, a
 *	    request without Content-Range lost a header that the server
 *	    did not keep, or the request was sent on a connection that
 *	    still waited for the answer to the one before.
 *	409 not now: the host is not off, a host power off did not
 *	    complete, a host power operation is in progress, a job has
 *	    the flash or another borrower has host hardware, the piece is
 *	    not the next one of the write at N, or the writer did not
 *	    initialise.
 *	500 the write has failed, or the flash took no data for 5 s and
 *	    the write was cancelled. GET /nor says why once the job is
 *	    over.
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
 *	CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN. docs/nor.md has the fields of
 *	GET /nor and the rest.
 */
#include <zephyr/kernel.h>
#include <zephyr/data/json.h>
#include <zephyr/logging/log.h>
#include <zephyr/net/socket.h>
#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "http.h"
#include "power.h"
#include "nor.h"

/* One log module with nor.c */
LOG_MODULE_DECLARE(wallabmc_nor, LOG_LEVEL_INF);

struct nor_json_status {
	const char *flash;
	const char *state;
	bool stalled;
	bool host_off;
	uint64_t size;
	uint64_t offset;
	uint64_t done;
	uint64_t flash_size;
	const char *result;
	const char *error;
	const char *crc32;
	const char *flash_id;
	uint64_t sectors_written;
	uint64_t sectors_unchanged;
};
static const struct json_obj_descr nor_status_descr[] = {
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, flash, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, state, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, stalled, JSON_TOK_TRUE),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, host_off, JSON_TOK_TRUE),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, size, JSON_TOK_UINT64),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, offset, JSON_TOK_UINT64),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, done, JSON_TOK_UINT64),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, flash_size, JSON_TOK_UINT64),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, result, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, error, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, crc32, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, flash_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, sectors_written, JSON_TOK_UINT64),
	JSON_OBJ_DESCR_PRIM(struct nor_json_status, sectors_unchanged, JSON_TOK_UINT64),
};

/* GET /nor */
static int nor_get_handler(struct http_resource_user_data *user_data)
{
	struct nor_status st;
	char crc32[9];
	char id[9] = "";

	nor_get_status(&st);
	snprintf(crc32, sizeof(crc32), "%08x", st.crc32);
	if (st.have_id) {
		snprintf(id, sizeof(id), "%02x %02x %02x", st.id[0], st.id[1], st.id[2]);
	}

	const struct nor_json_status status = {
		.flash = st.name,
		.state = st.state_name,
		.stalled = st.stalled,
		.host_off = host_power_state() == 0,
		.size = st.size,
		.offset = st.offset,
		.done = st.done,
		.flash_size = st.flash_size,
		.result = st.result < 0 ? "failed" : st.result == 0 ? "ok" : "none",
		.error = st.result < 0 ? st.error : "",
		.crc32 = crc32,
		.flash_id = id,
		.sectors_written = st.written,
		.sectors_unchanged = st.unchanged,
	};

	if (json_obj_encode(nor_status_descr, ARRAY_SIZE(nor_status_descr),
			    &status, user_data_json_append, user_data) < 0) {
		LOG_ERR("Failed to encode NOR status");
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

HTTP_HANDLER(nor, "/nor",
	     true, /* require auth */
	     nor_get_handler, NULL, NULL);

/*
 * Limit the receive window of a connection that brings an image to a
 * third of the RX buffer pool, and to no less than one frame. With the
 * project's default window an image that waits for the flash fills the
 * pool, and the Ethernet driver drops the frames of other connections.
 */
#define NOR_RCVBUF	CLAMP(CONFIG_NET_BUF_RX_COUNT * CONFIG_NET_BUF_DATA_SIZE / 3,	\
			      1500, UINT16_MAX)

/*
 * Bytes still to come of the body of the request that is being served.
 * 0 once it has its answer, and while no request is served. The handler
 * keeps nothing else: the writer knows where a write stands.
 */
static uint64_t nor_left;

/*
 * Read the N of the query "?offset=N" into *offset, 0 without a query.
 * N is a decimal number with no leading zero, or a hexadecimal one
 * behind 0x. Returns false for any other query.
 */
static bool nor_query_offset(const char *query, uint64_t *offset)
{
	const char *num;
	char *end;

	*offset = 0;
	if (query == NULL) {
		return true;
	}
	if (strncmp(query, "?offset=", strlen("?offset=")) != 0) {
		return false;
	}

	/*
	 * strtoull() would also take a sign, 010 as octal and 0X for 0x.
	 * A number too large for it is still larger than any flash.
	 */
	num = query + strlen("?offset=");
	if (!isdigit((unsigned char)num[0]) ||
	    (num[0] == '0' && num[1] != '\0' && num[1] != 'x')) {
		return false;
	}
	*offset = strtoull(num, &end, 0);

	return *end == '\0';
}

/*
 * Start a request: check its login and its headers, and tell the writer
 * which bytes it brings. Returns 0, or the HTTP status that turns the
 * request down. nor_left then stays 0.
 */
static int nor_request_begin(struct http_client_ctx *client,
			     const struct http_request_ctx *request_ctx,
			     struct http_response_ctx *response_ctx)
{
	uint64_t length, offset, first = 0, last = 0, total = 0;
	int rcvbuf = NOR_RCVBUF;
	int nodelay = 1;
	int ret;

	/*
	 * If the request before still waits for data, the server never
	 * passed on its end: its client has reset the HTTP/2 stream or
	 * ended it early with trailers, or bytes behind an HTTP/1.1 body
	 * were taken for another request. Cancel that write.
	 */
	if (nor_left > 0) {
		nor_write_cancel();
	}
	nor_left = 0;

	if (validate_auth(client) < 0) {
		set_unauth_response(client, response_ctx);
		return HTTP_401_UNAUTHORIZED;
	}

	if (!nor_query_offset(strchr(client->url_buffer, '?'), &offset)) {
		LOG_ERR("NOR write: bad query");
		return HTTP_400_BAD_REQUEST;
	}

	length = get_content_length(client);
	if (length == 0) {
		LOG_ERR("NOR write: no content-length");
		return HTTP_411_LENGTH_REQUIRED;
	}

	ret = get_content_range(client, &first, &last, &total);
	if (ret == -EINVAL) {
		LOG_ERR("NOR write: bad content-range");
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
			LOG_ERR("NOR write: a header was dropped");
			return HTTP_400_BAD_REQUEST;
		}
		total = length;
	} else if (length != last - first + 1) {
		LOG_ERR("NOR write: content-range doesn't match the content-length");
		return HTTP_400_BAD_REQUEST;
	}

	ret = nor_write_begin(total, first, offset);
	if (ret < 0) {
		LOG_ERR("NOR write: %llu bytes at %llu of %llu for 0x%llx refused (err=%d)",
			length, first, total, offset, ret);
		return HTTP_409_CONFLICT;
	}
	nor_left = length;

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

/* The handler of POST /nor/write counts on this, as that of POST /sd/write does */
BUILD_ASSERT(CONFIG_HTTP_SERVER_MAX_STREAMS == 1,
	     "POST /nor/write needs a connection to have one HTTP/2 stream");

/*
 * POST /nor/write. The handler works as that of POST /sd/write does:
 * it checks the headers on the first call of a request, passes the body
 * on as it comes, answers, and drops what still comes of a request that
 * has its answer. The comment above sd_write_handler() in sd_http.c
 * says what in Zephyr's HTTP server shapes it.
 *
 * One thing is this handler's own, the query. Every call with headers
 * reads it from the URL that the server keeps for the connection: the
 * request line's over HTTP/1.1, the last ":path" over HTTP/2. The
 * server finds the resource by the path before the "?" and leaves the
 * query as the client sent it. Trailers bring no ":path", so their call
 * reads the query of their own request again.
 *
 * And the query needs one check that POST /sd/write does without. If a
 * client sends a second request on an HTTP/1.1 connection before it has
 * the answer to the first, the server can append the second URL to the
 * first and pass the second body on as more of the first, with no call
 * with headers. Without a query the two URLs in a row name no resource,
 * and that is the end of it. With one they still name this resource. So
 * every call that brings data reads the query again: two URLs in a row
 * are no "?offset=N", and the request and its write end there.
 */
static int nor_write_handler(struct http_client_ctx *client,
			     enum http_transaction_status status,
			     const struct http_request_ctx *request_ctx,
			     struct http_response_ctx *response_ctx,
			     void *user_data)
{
	uint64_t offset;
	size_t len;
	int code;
	int ret;

	ARG_UNUSED(user_data);

	if (status == HTTP_SERVER_TRANSACTION_ABORTED ||
	    status == HTTP_SERVER_TRANSACTION_COMPLETE) {
		if (nor_left > 0) {
			/* The connection closed inside the body */
			nor_write_cancel();
		}
		nor_left = 0;
		return 0;
	}

	if (client->http2_upgrade || client->has_upgrade_header) {
		return -ENOTCONN;
	}

	if (request_ctx->headers_status != HTTP_HEADER_STATUS_NONE) {
		response_ctx->status = nor_request_begin(client, request_ctx, response_ctx);
	}

	if (nor_left == 0) {
		/* The request has its answer: drop what still comes of it */
		return 0;
	}

	if (!nor_query_offset(strchr(client->url_buffer, '?'), &offset)) {
		LOG_ERR("NOR write: the URL of the request has changed");
		nor_write_cancel();
		nor_left = 0;
		response_ctx->status = HTTP_400_BAD_REQUEST;
		return 0;
	}

	/* nor_write_data() sleeps while the flash is busy, for 5 s at most */
	len = MIN(request_ctx->data_len, nor_left);
	ret = nor_write_data(request_ctx->data, len);
	nor_left -= len;
	if (ret < 0) {
		code = HTTP_500_INTERNAL_SERVER_ERROR;
	} else if (nor_left == 0) {
		code = HTTP_204_NO_CONTENT;
	} else if (status == HTTP_SERVER_REQUEST_DATA_FINAL) {
		/* The body was shorter than its Content-Length */
		code = HTTP_400_BAD_REQUEST;
	} else {
		return 0;
	}

	if (code != HTTP_204_NO_CONTENT) {
		LOG_ERR("NOR write: failed with %llu bytes of the request to come (err=%d)",
			nor_left, ret);
		/* This request brings the write no more data */
		nor_write_cancel();
		nor_left = 0;
	}
	response_ctx->status = code;

	return 0;
}

HTTP_HANDLER_RAW(nor_write, "/nor/write", BIT(HTTP_POST), NULL,
		 nor_write_handler);
