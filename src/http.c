/*
 * HTTP web server
 *
 * Copyright (c) 2023, Emna Rekik
 * Copyright (c) 2024, Nordic Semiconductor
 * SPDX-FileCopyrightText: Copyright The Zephyr Project Contributors
 *
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/net/socket.h>
#include <zephyr/net/tls_credentials.h>
#include <zephyr/net/http/server.h>
#include <zephyr/net/http/service.h>
#include <zephyr/sys/base64.h>
#if defined(CONFIG_SHELL_BACKEND_WEBSOCKET)
#include <zephyr/shell/shell_websocket.h>
#endif
#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_http, LOG_LEVEL_INF);

#include "http.h"
#include "https_cert.h"
#include "config.h"

BUILD_ASSERT(IS_ENABLED(CONFIG_APP_HTTP) || IS_ENABLED(CONFIG_APP_HTTPS),
	     "CONFIG_APP_HTTP=n requires CONFIG_APP_HTTPS");

static uint16_t http_service_port = 80;
HTTP_SERVICE_DEFINE(http_service, NULL, &http_service_port,
		    CONFIG_APP_HTTP_SERVICE_CLIENTS, 10, NULL, NULL, NULL);

#if defined(CONFIG_APP_HTTP)
#if defined(CONFIG_SHELL_BACKEND_WEBSOCKET)
DEFINE_WEBSOCKET_SERVICE(http_service);
#endif
#else /* defined(CONFIG_APP_HTTP) */
/*
 * Plain HTTP doesn't serve anything, resources defined with
 * ALL_HTTP_RESOURCE_DEFINE() redirect to the same URL over HTTPS. The Host
 * header is used so the redirect keeps the name the client used for the BMC,
 * otherwise the address the client connected to.
 */
HTTP_SERVER_REGISTER_HEADER_CAPTURE(capture_host, "host");

#define REDIRECT_CONTENT_TYPE "text/plain"

/* The longest Location, excluding the NUL: "https://", the Host and the URL */
#define LOCATION_MAX_LEN (sizeof("https://") - 1 +			\
			  CONFIG_HTTP_SERVER_MAX_HEADER_LEN - 1 +	\
			  CONFIG_HTTP_SERVER_MAX_URL_LENGTH - 1)

/*
 * Over HTTP/2 the response headers are sent in one HEADERS frame, built in a
 * buffer of HTTP_SERVER_HTTP2_MAX_HEADER_FRAME_LEN bytes. That's the 9 byte
 * frame header, then :status, location and content-type, HPACK encoded. Each
 * is at most a 2 byte name index, a 3 byte string length and the string, not
 * Huffman coded if that would make it longer.
 */
#define HPACK_HEADER_MAX_LEN(value_len) (2 + 3 + (value_len))
BUILD_ASSERT(CONFIG_HTTP_SERVER_HTTP2_MAX_HEADER_FRAME_LEN >=
	     9 + HPACK_HEADER_MAX_LEN(sizeof("308") - 1) +
	     HPACK_HEADER_MAX_LEN(LOCATION_MAX_LEN) +
	     HPACK_HEADER_MAX_LEN(sizeof(REDIRECT_CONTENT_TYPE) - 1),
	     "HTTP_SERVER_HTTP2_MAX_HEADER_FRAME_LEN too small for the HTTPS redirect");

/* Write the BMC's address on the client's connection to buf, as a URL host */
static int local_address(struct http_client_ctx *client, char *buf, size_t len)
{
	struct net_sockaddr_storage addr;
	net_socklen_t addr_len = sizeof(addr);
	struct net_sockaddr *sa = (struct net_sockaddr *)&addr;
	size_t n;

	if (zsock_getsockname(client->fd, sa, &addr_len) < 0)
		return -errno;

	switch (addr.ss_family) {
	case NET_AF_INET:
		if (!net_addr_ntop(NET_AF_INET, &net_sin(sa)->sin_addr, buf, len))
			return -EINVAL;
		return 0;
	case NET_AF_INET6:
		/* An IPv6 literal is in brackets in a URL, leave room for them */
		if (len < 3 ||
		    !net_addr_ntop(NET_AF_INET6, &net_sin6(sa)->sin6_addr, buf + 1, len - 2))
			return -EINVAL;
		buf[0] = '[';
		n = strlen(buf);
		buf[n] = ']';
		buf[n + 1] = '\0';
		return 0;
	default:
		return -EAFNOSUPPORT;
	}
}

static int https_redirect_location(struct http_client_ctx *client,
				   const struct http_request_ctx *request_ctx,
				   char *buf, size_t len)
{
	char addr[NET_INET6_ADDRSTRLEN + 2];
	const char *host = NULL;
	size_t host_len;
	const char *p;
	int ret;

	for (size_t i = 0; i < request_ctx->header_count; i++) {
		if (!strcmp(request_ctx->headers[i].name, "host")) {
			host = request_ctx->headers[i].value;
			break;
		}
	}

	if (host && host[0]) {
		/*
		 * Drop any port, so the redirect goes to the default HTTPS
		 * port. That assumes https_service_port is 443.
		 *
		 * Don't drop the colons in an IPv6 literal ("[::1]:80").
		 * IPv6 is currently disabled, but this avoids a broken
		 * redirect if it's ever enabled.
		 */
		host_len = strlen(host);
		p = strrchr(host, ':');
		if (p && !strchr(p, ']'))
			host_len = p - host;
	} else {
		/*
		 * HTTP/1.0 clients may not send a Host, HTTP/2 clients send
		 * :authority instead, and a Host longer than
		 * HTTP_SERVER_MAX_HEADER_LEN - 1 isn't captured. Use the
		 * address the client connected to.
		 */
		if (request_ctx->headers_status == HTTP_HEADER_STATUS_DROPPED)
			LOG_WRN_ONCE("Host header dropped, longer than %d characters? "
				     "Redirecting to the IP address",
				     CONFIG_HTTP_SERVER_MAX_HEADER_LEN - 1);

		ret = local_address(client, addr, sizeof(addr));
		if (ret)
			return ret;
		host = addr;
		host_len = strlen(addr);
	}

	ret = snprintf(buf, len, "https://%.*s%s", (int)host_len, host,
		       (const char *)client->url_buffer);
	if (ret < 0 || (size_t)ret >= len)
		return -ENOMEM;

	return 0;
}

static int https_redirect_cb(struct http_client_ctx *client,
			     enum http_transaction_status status,
			     const struct http_request_ctx *request_ctx,
			     struct http_response_ctx *response_ctx,
			     void *user_data)
{
	/*
	 * All the redirect resources share this detail, and the server only
	 * lets one client at a time use a detail, so static data can be used
	 * here. Other clients get a 409 Conflict until the request is
	 * complete, so a client that sends a request body to port 80 slowly
	 * makes every redirect fail until it finishes or times out. A detail
	 * per resource would narrow that to one path, at a cost in RAM for
	 * each resource.
	 */
	static char location[LOCATION_MAX_LEN + 1];
	static struct http_header location_header = {
		/* HTTP/2 requires lowercase header names */
		.name = "location",
		.value = location,
	};
	static bool responded;

	if (status == HTTP_SERVER_TRANSACTION_ABORTED ||
	    status == HTTP_SERVER_TRANSACTION_COMPLETE) {
		responded = false;
		return 0;
	}

	/*
	 * Captured headers are only passed in the first callback, so respond
	 * immediately and ignore any request body that follows.
	 */
	if (responded)
		return 0;
	responded = true;

	if (https_redirect_location(client, request_ctx, location, sizeof(location))) {
		response_ctx->status = HTTP_400_BAD_REQUEST;
	} else {
		/* 308 so clients repeat non-GET methods and bodies */
		response_ctx->status = HTTP_308_PERMANENT_REDIRECT;
		response_ctx->headers = &location_header;
		response_ctx->header_count = 1;
	}
	response_ctx->final_chunk = true;

	return 0;
}

struct http_resource_detail_dynamic https_redirect_detail = {
	.common = {
		.type = HTTP_RESOURCE_TYPE_DYNAMIC,
		/* Not HEAD, the server answers that itself without the callback */
		.bitmask_of_supported_http_methods = BIT(HTTP_GET) | BIT(HTTP_POST) |
						     BIT(HTTP_PUT) | BIT(HTTP_PATCH) |
						     BIT(HTTP_DELETE),
		.content_type = REDIRECT_CONTENT_TYPE,
	},
	.cb = https_redirect_cb,
};
#endif /* defined(CONFIG_APP_HTTP) */

#if defined(CONFIG_APP_HTTPS)

#ifndef CONFIG_NET_SOCKETS_SOCKOPT_TLS
#error "CONFIG_NET_SOCKETS_SOCKOPT_TLS=n"
#endif

#if defined(CONFIG_APP_HTTPS_PSK)
#ifndef CONFIG_MBEDTLS_KEY_EXCHANGE_PSK_ENABLED
#error "CONFIG_MBEDTLS_KEY_EXCHANGE_PSK_ENABLED=n"
#endif
#endif

enum tls_tag {
#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
        /** Used for both the public and private server keys */
        HTTP_SERVER_CERTIFICATE_TAG,
#endif
#if defined(CONFIG_APP_HTTPS_PSK)
        PSK_TAG,
#endif
};

static const sec_tag_t sec_tag_list_verify_none[] = {
#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
		HTTP_SERVER_CERTIFICATE_TAG,
#endif
#if defined(CONFIG_APP_HTTPS_PSK)
		PSK_TAG,
#endif
	};

static uint16_t https_service_port = 443;
HTTPS_SERVICE_DEFINE(https_service, NULL, &https_service_port,
		     CONFIG_APP_HTTP_SERVICE_CLIENTS, 10, NULL, NULL, NULL,
		     sec_tag_list_verify_none,
		     sizeof(sec_tag_list_verify_none));

#if defined(CONFIG_SHELL_BACKEND_WEBSOCKET)
DEFINE_WEBSOCKET_SERVICE(https_service);
#endif

static int setup_tls(void)
{
	int err = 0;

#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
	/*
	 * Without a certificate nothing is registered under the tag, and the
	 * HTTP server doesn't start the HTTPS service. Port 80 still starts.
	 */
	if (https_cert_init() == 0)
		https_cert_register(HTTP_SERVER_CERTIFICATE_TAG);
#endif

#if defined(CONFIG_APP_HTTPS_PSK)
	const char *psk;
	int psk_len;
	if (config_bmc_https_psk(&psk, &psk_len)) {
		err = tls_credential_add(PSK_TAG,
					 TLS_CREDENTIAL_PSK,
					 psk,
					 psk_len);
		if (err < 0) {
			LOG_ERR("Failed to register PSK: %d", err);
			return err;
		}

		static const char psk_id[] = "WallaBMC";
		err = tls_credential_add(PSK_TAG,
					 TLS_CREDENTIAL_PSK_ID,
					 psk_id,
					 sizeof(psk_id) - 1);
		if (err < 0) {
			LOG_ERR("Failed to register PSK ID: %d", err);
			return err;
		}
	}
#endif

	return err;
}
#else /* defined(CONFIG_APP_HTTPS) */
static int setup_tls(void)
{
	return 0;
}
#endif /* defined(CONFIG_APP_HTTPS) */

#include <zephyr/net/websocket.h>
/* Zephyr's private header, for the socket under a websocket: see ws_set_nodelay() */
#include <websocket_internal.h>
#define CREDENTIALS_MAX_LEN 64

/*
 * A websocket's frames are small, and TCP holds a small segment until the
 * one before it is acknowledged. A Linux client that sends again as soon as
 * it has its answer, as OpenOCD does, delays that ACK by 40 ms: a second
 * frame, or over TLS the second record of one frame, waits that long. The
 * raw TCP servers turn this off on their sockets. A websocket descriptor
 * takes no socket options, and the socket under it is only in Zephyr's
 * private context, which the caller's websocket_recv_msg() has found for
 * ws_socket.
 */
static void ws_set_nodelay(int ws_socket)
{
	struct websocket_context *ctx = zsock_get_context_object(ws_socket);
	int opt = 1;

	if (ctx == NULL ||
	    zsock_setsockopt(ctx->real_sock, NET_IPPROTO_TCP, ZSOCK_TCP_NODELAY, &opt, sizeof(opt)) < 0)
		LOG_WRN("Websocket socket %d: failed to set TCP_NODELAY: %d", ws_socket, errno);
}

int ws_validate_auth(int ws_socket, struct http_request_ctx *request_ctx, void *user_data)
{
	static const char auth_prefix[] = "Auth:";
	uint8_t rx_buf[sizeof(auth_prefix) + CREDENTIALS_MAX_LEN];
	uint32_t message_type;
	uint64_t remaining;
	int rc;
	int32_t timeout_ms = 3000;

	/* The client's first message is the auth, so a ping sent before it fails auth */
	rc = websocket_recv_msg(ws_socket, rx_buf, sizeof(rx_buf) - 1,
				&message_type, &remaining, timeout_ms);
	if (rc <= 0) {
		LOG_WRN("No websocket auth message (err=%d)", rc);
		return -EIO;
	}

	rx_buf[rc] = '\0'; /* Nul terminate so we can strcmp it */

	if (memcmp(rx_buf, auth_prefix, sizeof(auth_prefix) - 1)) {
		LOG_WRN("No websocket auth message (%s)", rx_buf);
		return -EINVAL;
	}

	const char *auth = rx_buf + sizeof(auth_prefix) - 1;

	uint8_t expected[CREDENTIALS_MAX_LEN];
	snprintf(expected, sizeof(expected), "%s_%s", "admin", config_bmc_admin_password());

	if (strcmp(auth, expected)) {
		LOG_WRN("Websocket auth incorrect (%s)", rx_buf);
		return -EPERM;
	}

	ws_set_nodelay(ws_socket);

	return 0;
}

#if defined(CONFIG_APP_HTTP)
static int (*shell_http_ws_cb)(int ws_socket, struct http_request_ctx *request_ctx, void *user_data);

int shell_http_ws_auth_cb(int ws_socket, struct http_request_ctx *request_ctx, void *user_data)
{
	int rc = ws_validate_auth(ws_socket, request_ctx, user_data);
	if (rc < 0)
		return rc;

	return shell_http_ws_cb(ws_socket, request_ctx, user_data);
}
#endif

static int (*shell_https_ws_cb)(int ws_socket, struct http_request_ctx *request_ctx, void *user_data);

int shell_https_ws_auth_cb(int ws_socket, struct http_request_ctx *request_ctx, void *user_data)
{
	int rc = ws_validate_auth(ws_socket, request_ctx, user_data);
	if (rc < 0)
		return rc;

	return shell_https_ws_cb(ws_socket, request_ctx, user_data);
}

/* "Basic" (not session based) authentication, uses HTTP Authorization header */
HTTP_SERVER_REGISTER_HEADER_CAPTURE(capture_authorization, "authorization");
HTTP_SERVER_REGISTER_HEADER_CAPTURE(capture_x_auth_code, "x-auth-code");

int validate_auth(struct http_client_ctx *client)
{
	size_t header_count = client->header_capture_ctx.count;
	const struct http_header *headers = client->header_capture_ctx.headers;
	const char *auth_header = NULL;
	const char *prefix = "Basic ";

	for (unsigned int i = 0; i < header_count; i++) {
		const struct http_header *h = &headers[i];
		if (!strcmp(h->name, "authorization") ||
		    !strcmp(h->name, "Authorization")) {
			auth_header = h->value;
			break;
		}
	}

	if (auth_header == NULL) {
		LOG_WRN("No auth header");
		return -1;
	}

	if (strncmp(auth_header, prefix, strlen(prefix)) != 0) {
		LOG_WRN("Not basic auth");
		return -1; // Not Basic auth
	}

	// Extract the Base64 token part
	const char *b64_token = auth_header + strlen(prefix);
	size_t token_len = strlen(b64_token);

	uint8_t decoded_buf[CREDENTIALS_MAX_LEN];
	size_t decoded_len = 0;

	int ret = base64_decode(decoded_buf, sizeof(decoded_buf) - 1, &decoded_len,
				b64_token, token_len);
	if (ret < 0) {
		LOG_WRN("BASE64 decode failed");
		return ret;
	}

	decoded_buf[decoded_len] = '\0';

	uint8_t expected[CREDENTIALS_MAX_LEN];
	snprintf(expected, sizeof(expected), "%s:%s", "admin", config_bmc_admin_password());

	if (strcmp((char *)decoded_buf, expected) == 0)
		return 0; // Success!

	LOG_WRN("Authentication did not match");

	return -1;
}

int validate_and_set_headers(struct http_client_ctx *client,
			     struct http_response_ctx *ctx,
			     uint32_t supported_methods)
{
	if (!(BIT(client->method) & supported_methods)) {
		ctx->status = HTTP_405_METHOD_NOT_ALLOWED;
		if (supported_methods == (BIT(HTTP_GET))) {
			static const struct http_header headers[] = {
				{ .name = "allow", .value = "GET" },
			};
			ctx->headers = headers;
			ctx->header_count = ARRAY_SIZE(headers);
		} else if (supported_methods == (BIT(HTTP_POST))) {
			static const struct http_header headers[] = {
				{ .name = "allow", .value = "POST" },
			};
			ctx->headers = headers;
			ctx->header_count = ARRAY_SIZE(headers);
		} else if (supported_methods == (BIT(HTTP_GET) | BIT(HTTP_PATCH))) {
			static const struct http_header headers[] = {
				{ .name = "allow", .value = "GET, PATCH" },
			};
			ctx->headers = headers;
			ctx->header_count = ARRAY_SIZE(headers);
		} else if (supported_methods == (BIT(HTTP_GET) | BIT(HTTP_DELETE))) {
			static const struct http_header headers[] = {
				{ .name = "allow", .value = "GET, DELETE" },
			};
			ctx->headers = headers;
			ctx->header_count = ARRAY_SIZE(headers);
		} else {
			LOG_ERR("Unsupported supported methods!");
		}
		ctx->final_chunk = true;
		ctx->body = NULL;
		ctx->body_len = 0;
		return -1;
	}

	if (client->method == HTTP_GET) {
		static const struct http_header headers[] = {
			{ .name = "content-type", .value = "application/json" },
			{ .name = "cache-control", .value = "no-cache" },
		};
		ctx->headers = headers;
		ctx->header_count = ARRAY_SIZE(headers);
	}

	return 0;
}

/*
 * XXX: Zephyr could provide a send_http1_401 response to send a
 * canonical 401 header, but this still seems to work.
 */
void set_unauth_response(struct http_client_ctx *client,
			 struct http_response_ctx *ctx)
{
	/* XXX: should this also include allow header? */
	static struct http_header extra_headers[] = {
		{ .name = "www-authenticate", .value = "Basic realm=\"BMC\"" },
	};
	size_t header_count = client->header_capture_ctx.count;
	const struct http_header *headers = client->header_capture_ctx.headers;
	bool webui = false;

	for (unsigned int i = 0; i < header_count; i++) {
		if (!strcmp(headers[i].name, "x-auth-code") &&
		    !strcmp(headers[i].value, "webui")) {
			webui = true;
			break;
		}
	}

	ctx->status = HTTP_401_UNAUTHORIZED;
	ctx->final_chunk = true;
	if (!webui) {
		/*
		 * Special case hack for the JS request coming from the WebUI.
		 * If we return a www-authenticate header here, the browser
		 * intercepts it and pops up a standard HTTP login box, which
		 * is not what we want (the JS interprets the request and
		 * displays an authentication error).
		 */
		ctx->headers = extra_headers;
		ctx->header_count = ARRAY_SIZE(extra_headers);
	}
	ctx->body = NULL;
	ctx->body_len = 0;
}

static bool alloc_user_data(struct http_resource_user_data *user_data, size_t size)
{
	/*
	 * Don't wait, this runs on the HTTP server thread, which is the only
	 * thread that frees.
	 */
	user_data->data_buffer = k_heap_alloc(&heap_data_buffer, size, K_NO_WAIT);
	if (!user_data->data_buffer) {
		LOG_ERR("No memory for %zu byte request buffer", size);
		return false;
	}

	user_data->started = true;
	user_data->respond = false;
	user_data->size = size;
	user_data->data_len = 0;
	return true;
}

static void free_user_data(struct http_resource_user_data *user_data)
{
	if (!user_data->started)
		return;

	user_data->started = false;
	user_data->respond = false;
	user_data->size = 0;
	user_data->data_len = 0;
	k_heap_free(&heap_data_buffer, user_data->data_buffer);
	user_data->data_buffer = NULL;
}

static bool append_user_data(struct http_resource_user_data *user_data, const void *src, size_t size)
{
	if (user_data->data_len + size > user_data->size) {
		LOG_WRN("HTTP user_data buffer out of space size=%zu < %zu",
			user_data->size, user_data->data_len + size);
		return false;
	}

	memcpy(user_data->data_buffer + user_data->data_len, src, size);
	user_data->data_len += size;

	return true;
}

int user_data_json_append(const char *bytes, size_t len, void *data)
{
	struct http_resource_user_data *user_data = data;

	if (!append_user_data(user_data, bytes, len))
		return -ENOSPC;
	return 0;
}

int http_handler(struct http_client_ctx *client,
		 enum http_transaction_status status,
		 const struct http_request_ctx *request_ctx,
		 struct http_response_ctx *response_ctx,
		 struct http_resource_user_data *user_data,
		 bool require_auth,
		 int (*get_fn)(struct http_resource_user_data *user_data),
		 int (*patch_fn)(struct http_resource_user_data *user_data),
		 int (*post_fn)(struct http_resource_user_data *user_data),
		 int (*delete_fn)(struct http_resource_user_data *user_data))
{
	uint32_t allow_methods = 0;
	int ret;

	if (status == HTTP_SERVER_TRANSACTION_COMPLETE) {
		if (client->method == HTTP_GET || user_data->respond) {
			free_user_data(user_data);
		} else {
			if (user_data->started) {
				LOG_ERR("user_data not cleared before transaction complete");
				free_user_data(user_data);
			}
		}
		return 0;
	}

	if (status == HTTP_SERVER_TRANSACTION_ABORTED) {
		free_user_data(user_data);
		return 0;
	}

	if (get_fn)
		allow_methods |= BIT(HTTP_GET);
	if (patch_fn)
		allow_methods |= BIT(HTTP_PATCH);
	if (post_fn)
		allow_methods |= BIT(HTTP_POST);
	if (delete_fn)
		allow_methods |= BIT(HTTP_DELETE);

	if (validate_and_set_headers(client, response_ctx, allow_methods) < 0)
		return 0;

	if (require_auth && validate_auth(client) < 0) {
		LOG_ERR("Failed to authenticate");
		set_unauth_response(client, response_ctx);
		return 0;
	}

	if (client->method == HTTP_PATCH || client->method == HTTP_POST ||
	    client->method == HTTP_DELETE) {
		if (!user_data->started && !alloc_user_data(user_data, user_data->post_size)) {
			response_ctx->status = HTTP_503_SERVICE_UNAVAILABLE;
			response_ctx->final_chunk = true;
			return 0;
		}

		/* Accumulate requests into the user_buffer, until the final request. */
		if (request_ctx->data && request_ctx->data_len > 0) {
			if (!append_user_data(user_data, request_ctx->data, request_ctx->data_len)) {
				LOG_ERR("Payload too large");
				free_user_data(user_data);
				response_ctx->status = HTTP_400_BAD_REQUEST;
				response_ctx->final_chunk = true;
				return 0;
			}
		}

		if (status != HTTP_SERVER_REQUEST_DATA_FINAL)
			return 0;

		if (client->method == HTTP_PATCH)
			ret = patch_fn(user_data);
		else if (client->method == HTTP_POST)
			ret = post_fn(user_data);
		else /* client->method == HTTP_DELETE, any body is ignored */
			ret = delete_fn(user_data);

		if (user_data->respond) {
			static const struct http_header headers[] = {
				{ .name = "content-type", .value = "application/json" },
				{ .name = "cache-control", .value = "no-cache" },
			};

			/* Freed when the transaction completes */
			response_ctx->headers = headers;
			response_ctx->header_count = ARRAY_SIZE(headers);
			response_ctx->body = user_data->data_buffer;
			response_ctx->body_len = user_data->data_len;
			response_ctx->status = ret ? ret : HTTP_200_OK;
		} else {
			free_user_data(user_data);
			if (ret)
				response_ctx->status = ret;
			else
				response_ctx->status = HTTP_204_NO_CONTENT; /* 204 is success */
		}

	} else if (client->method == HTTP_GET && get_fn) {
		if (user_data->started) {
			LOG_ERR("HTTP_GET has started user data");
			free_user_data(user_data);
		}

		if (status != HTTP_SERVER_REQUEST_DATA_FINAL) {
			/* No support for accumulating GET requests (they should be small) */
			response_ctx->status = HTTP_400_BAD_REQUEST;
			response_ctx->final_chunk = true;
			return 0;
		}

		if (!alloc_user_data(user_data, user_data->get_size)) {
			response_ctx->status = HTTP_503_SERVICE_UNAVAILABLE;
			response_ctx->final_chunk = true;
			return 0;
		}

		ret = get_fn(user_data);
		if (ret) {
			response_ctx->status = ret;
		} else {
			response_ctx->body = user_data->data_buffer;
			response_ctx->body_len = user_data->data_len;
			response_ctx->status = HTTP_200_OK;
		}
	} else {
		/* Should not get here (validate should have caught it) */
		response_ctx->status = HTTP_500_INTERNAL_SERVER_ERROR;
	}

	response_ctx->final_chunk = true;
	return 0;
}

#ifdef CONFIG_APP_HTTP_BULK_UPLOAD
HTTP_SERVER_REGISTER_HEADER_CAPTURE(capture_content_length, "content-length");
uint64_t get_content_length(const struct http_client_ctx *client)
{
	size_t header_count = client->header_capture_ctx.count;
	const struct http_header *headers = client->header_capture_ctx.headers;

	for (unsigned int i = 0; i < header_count; i++) {
		const struct http_header *h = &headers[i];
		char *endptr;
		uint64_t ret;

		if (strcmp(h->name, "content-length"))
			continue;
		if (h->value[0] == '\0')
			continue;

		ret = strtoull(h->value, &endptr, 10);
		if (*endptr == '\0')
			return ret;
	}

	return 0;
}

/*
 * An image can be uploaded in pieces, each a POST with a Content-Range
 * header, "bytes first-last/total", saying where it goes. The web UI does
 * this because a browser can't limit the size of the TLS records it sends,
 * and the BMC's TLS receive buffer is smaller than a record can be, so each
 * request is kept small enough that no record can exceed it.
 *
 * Returns 0 with the fields filled, -ENOENT without the header, -EINVAL if
 * it's malformed or the range doesn't fit the total.
 */
HTTP_SERVER_REGISTER_HEADER_CAPTURE(capture_content_range, "content-range");
int get_content_range(const struct http_client_ctx *client,
		      uint64_t *first, uint64_t *last, uint64_t *total)
{
	size_t header_count = client->header_capture_ctx.count;
	const struct http_header *headers = client->header_capture_ctx.headers;

	for (unsigned int i = 0; i < header_count; i++) {
		const struct http_header *h = &headers[i];
		const char *p = h->value;
		char *endptr;

		if (strcmp(h->name, "content-range"))
			continue;
		if (strncmp(p, "bytes ", 6))
			return -EINVAL;
		p += 6;

		if (!isdigit((unsigned char)*p))
			return -EINVAL;
		*first = strtoull(p, &endptr, 10);
		if (*endptr != '-' || !isdigit((unsigned char)endptr[1]))
			return -EINVAL;
		*last = strtoull(endptr + 1, &endptr, 10);
		if (*endptr != '/' || !isdigit((unsigned char)endptr[1]))
			return -EINVAL;
		*total = strtoull(endptr + 1, &endptr, 10);
		if (*endptr != '\0')
			return -EINVAL;

		if (*last < *first || *last >= *total)
			return -EINVAL;

		return 0;
	}

	return -ENOENT;
}
#endif /* CONFIG_APP_HTTP_BULK_UPLOAD */

int app_http_server_init(void)
{
	int err;

	err = setup_tls();
	if (err)
		return err;

#if defined(CONFIG_SHELL_BACKEND_WEBSOCKET)
#if defined(CONFIG_APP_HTTP)
	shell_http_ws_cb = GET_WS_DETAIL_NAME(http_service).cb;
	GET_WS_DETAIL_NAME(http_service).cb = shell_http_ws_auth_cb;
	err = shell_websocket_enable(&GET_WS_SHELL_NAME(http_service));
	if (err)
		return err;
#endif
#if defined(CONFIG_APP_HTTPS)
	shell_https_ws_cb = GET_WS_DETAIL_NAME(https_service).cb;
	GET_WS_DETAIL_NAME(https_service).cb = shell_https_ws_auth_cb;
	err = shell_websocket_enable(&GET_WS_SHELL_NAME(https_service));
	if (err)
		return err;
#endif
#endif

	return http_server_start();
}
