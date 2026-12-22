/*
 * HTTP web landing page
 *
 * Copyright (c) 2023, Emna Rekik
 * Copyright (c) 2024, Nordic Semiconductor
 * SPDX-FileCopyrightText: Copyright The Zephyr Project Contributors
 *
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/net/http/server.h>
#include <zephyr/net/http/service.h>
#include <zephyr/data/json.h>
#include <stdio.h>

#include "http.h"
#include "power.h"

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_webui, LOG_LEVEL_INF);

static const uint8_t index_html_gz[] = {
#include "index.html.gz.inc"
};
BUILD_ASSERT(sizeof(index_html_gz) < 16384,
             "index.html.gz is >= 16KiB, which may fail due to issues with Zephyr's HTTP/2 server");

static const uint8_t script_js_gz[] = {
#include "script.js.gz.inc"
};
BUILD_ASSERT(sizeof(script_js_gz) < 16384,
             "script.js.gz is >= 16KiB, which may fail due to issues with Zephyr's HTTP/2 server");

static struct http_resource_detail_static index_html_gz_resource_detail = {
	.common = {
			.type = HTTP_RESOURCE_TYPE_STATIC,
			.bitmask_of_supported_http_methods = BIT(HTTP_GET),
			.content_encoding = "gzip",
			.content_type = "text/html",
		},
	.static_data = index_html_gz,
	.static_data_len = sizeof(index_html_gz),
};

static struct http_resource_detail_static script_js_gz_resource_detail = {
	.common = {
			.type = HTTP_RESOURCE_TYPE_STATIC,
			.bitmask_of_supported_http_methods = BIT(HTTP_GET),
			.content_encoding = "gzip",
			.content_type = "text/javascript",
		},
	.static_data = script_js_gz,
	.static_data_len = sizeof(script_js_gz),
};

static const uint8_t logo_png[] = {
#include "logo.png.inc"
};

static struct http_resource_detail_static logo_png_resource_detail = {
	.common = {
			.type = HTTP_RESOURCE_TYPE_STATIC,
			.bitmask_of_supported_http_methods = BIT(HTTP_GET),
			.content_type = "image/png",
		},
	.static_data = logo_png,
	.static_data_len = sizeof(logo_png),
};

static const uint8_t favicon_png[] = {
#include "favicon.png.inc"
};

static struct http_resource_detail_static favicon_png_resource_detail = {
	.common = {
			.type = HTTP_RESOURCE_TYPE_STATIC,
			.bitmask_of_supported_http_methods = BIT(HTTP_GET),
			.content_type = "image/png",
		},
	.static_data = favicon_png,
	.static_data_len = sizeof(favicon_png),
};

ALL_HTTP_RESOURCE_DEFINE(index_html_gz_resource, "/",
			 &index_html_gz_resource_detail);
ALL_HTTP_RESOURCE_DEFINE(script_js_gz_resource, "/script.js",
			 &script_js_gz_resource_detail);
ALL_HTTP_RESOURCE_DEFINE(logo_png_resource, "/logo.png",
			 &logo_png_resource_detail);
ALL_HTTP_RESOURCE_DEFINE(favicon_png_resource, "/favicon.png",
			 &favicon_png_resource_detail);
