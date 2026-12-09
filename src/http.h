/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef __HTTP_H__
#define __HTTP_H__

#ifdef CONFIG_HTTP_SERVER
#include <zephyr/net/http/server.h>
#include <zephyr/net/http/service.h>

int app_http_server_init(void);
struct http_request_ctx;
int ws_validate_auth(int ws_socket, struct http_request_ctx *request_ctx, void *user_data);

/*
 * Define a resource on the HTTP (port 80) service.
 *
 * With CONFIG_APP_HTTP=n the HTTP service doesn't serve the resource, it
 * redirects the request to the same URL over HTTPS instead.
 */
#if defined(CONFIG_APP_HTTP)
#define HTTP_ONLY_RESOURCE_DEFINE(name, url, detail)					\
HTTP_RESOURCE_DEFINE(name##_http, http_service, url, detail);
#else
extern struct http_resource_detail_dynamic https_redirect_detail;
#define HTTP_ONLY_RESOURCE_DEFINE(name, url, detail)					\
HTTP_RESOURCE_DEFINE(name##_http, http_service, url, &https_redirect_detail);
#endif

/* Define a resource on the HTTPS (port 443) service, if HTTPS is enabled */
#if defined(CONFIG_APP_HTTPS)
#define HTTPS_ONLY_RESOURCE_DEFINE(name, url, detail)					\
HTTP_RESOURCE_DEFINE(name##_https, https_service, url, detail);
#else
#define HTTPS_ONLY_RESOURCE_DEFINE(name, url, detail)
#endif

/* Define a resource on both the HTTP and HTTPS services */
#define ALL_HTTP_RESOURCE_DEFINE(name, url, detail)					\
HTTP_ONLY_RESOURCE_DEFINE(name, url, detail)						\
HTTPS_ONLY_RESOURCE_DEFINE(name, url, detail)

/* Check the request's "Basic" login. Returns 0 if it is the admin's. */
int validate_auth(struct http_client_ctx *client);
/* Make the response a 401 */
void set_unauth_response(struct http_client_ctx *client,
			 struct http_response_ctx *ctx);
/*
 * Check the request's method against supported_methods, a mask of
 * BIT(HTTP_GET) etc. Returns 0, with JSON response headers set for a
 * GET, or -1 with the response made a 405.
 */
int validate_and_set_headers(struct http_client_ctx *client,
			     struct http_response_ctx *ctx,
			     uint32_t supported_methods);

/*
 * Return the Content-Length of the request, or 0 if it has none that
 * parses. This and get_content_range() are for handlers that take a
 * large body as it arrives. They are built with APP_HTTP_BULK_UPLOAD,
 * which makes the server keep room for the two headers.
 */
uint64_t get_content_length(const struct http_client_ctx *client);
/*
 * Read "Content-Range: bytes first-last/total". Returns 0 with the
 * fields filled, -ENOENT without the header, -EINVAL if it's malformed
 * or the range doesn't fit the total.
 */
int get_content_range(const struct http_client_ctx *client,
		      uint64_t *first, uint64_t *last, uint64_t *total);

struct http_resource_user_data {
	bool started;
	/* A POST handler put a response body in data_buffer */
	bool respond;
	size_t size;
	size_t data_len;
	uint8_t *data_buffer;
	/* Buffer sizes for the resource */
	size_t get_size;
	size_t post_size;
};

#define USER_DATA_BUFFER_GET_SIZE	1024
#define USER_DATA_BUFFER_POST_SIZE	512

/* json_obj_encode() callback that appends to a struct http_resource_user_data */
int user_data_json_append(const char *bytes, size_t len, void *data);

/*
 * http_handler() allocates request buffers from this heap. redfish.c
 * defines and sizes it.
 */
extern struct k_heap heap_data_buffer;

int http_handler(struct http_client_ctx *client,
		 enum http_transaction_status status,
		 const struct http_request_ctx *request_ctx,
		 struct http_response_ctx *response_ctx,
		 struct http_resource_user_data *user_data,
		 bool require_auth,
		 int (*get_fn)(struct http_resource_user_data *user_data),
		 int (*patch_fn)(struct http_resource_user_data *user_data),
		 int (*post_fn)(struct http_resource_user_data *user_data),
		 int (*delete_fn)(struct http_resource_user_data *user_data));

#define HTTP_HANDLER(name, url, require_auth, get_handler, patch_handler, post_handler)	\
	HTTP_HANDLER_SIZED(name, url, require_auth, get_handler, patch_handler,		\
			   post_handler, NULL, USER_DATA_BUFFER_GET_SIZE,		\
			   USER_DATA_BUFFER_POST_SIZE)

#define HTTP_HANDLER_SIZED(name, url, require_auth, get_handler, patch_handler,		\
			   post_handler, delete_handler, get_size_, post_size_)		\
/* Zephyr HTTP API serialises requests by resource so static data can be used here. */	\
static struct http_resource_user_data name##_user_data = {				\
	.get_size = get_size_,								\
	.post_size = post_size_,							\
};											\
static int name##_handler(struct http_client_ctx *client,				\
			  enum http_transaction_status status,				\
			  const struct http_request_ctx *request_ctx,			\
			  struct http_response_ctx *response_ctx,			\
			  void *user_data)						\
{											\
	return http_handler(client, status, request_ctx, response_ctx,			\
				user_data,						\
				require_auth,						\
				get_handler,						\
				patch_handler,						\
				post_handler,						\
				delete_handler);					\
}											\
static struct http_resource_detail_dynamic name##_detail = {				\
	.common = {									\
		.type = HTTP_RESOURCE_TYPE_DYNAMIC,					\
		.bitmask_of_supported_http_methods = -1U,				\
	},										\
	.cb = name##_handler,								\
	.user_data = &name##_user_data,							\
};											\
ALL_HTTP_RESOURCE_DEFINE(name, url, &name##_detail);

/* Multi request post handler */
#define HTTP_HANDLER_RAW(name, url, methods, data, handler)				\
static struct http_resource_detail_dynamic name##_detail = {				\
	.common = {									\
		.type = HTTP_RESOURCE_TYPE_DYNAMIC,					\
		.bitmask_of_supported_http_methods = methods,				\
	},										\
	.cb = handler,									\
	.user_data = data,								\
};											\
ALL_HTTP_RESOURCE_DEFINE(name, url, &name##_detail);

#else
struct http_request_ctx;
static inline int app_http_server_init(void) { return 0; }
static inline int ws_validate_auth(int ws_socket, struct http_request_ctx *request_ctx, void *user_data) { return -EACCES; }
#endif

#endif
