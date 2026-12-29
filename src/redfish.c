/*
 * Minimal Zephyr Redfish Implementation
 * Implements: ComputerSystem.Reset (On/ForceOff/PowerCycle/ForceRestart,
 * and GracefulShutdown/GracefulRestart with host control over I2C)
 *
 * redfishtool Systems -r 192.168.2.55 -vvv -I system
 * redfishtool Systems -r 192.168.2.55 -vvv reset On
 * redfishtool Systems -r 192.168.2.55 -vvv reset ForceOff
 * redfishtool Systems -r 192.168.2.55 -vvv reset PowerCycle
 * redfishtool Systems -r 192.168.2.55 -vvv reset ForceRestart
 *
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/net/net_ip.h>
#include <zephyr/net/http/server.h>
#include <zephyr/net/http/service.h>
#include <zephyr/net/tls_credentials.h>
#include <zephyr/data/json.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/logging/log.h>
#ifdef CONFIG_APP_MCUBOOT_UPDATE
#include <bootutil/image.h>
#include <zephyr/storage/flash_map.h>
#include <zephyr/dfu/flash_img.h>
#include <zephyr/dfu/mcuboot.h>
#endif
#include <time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#include "main.h"
#include "config.h"
#include "http.h"
#include "power.h"
#include "host_ctrl_i2c.h"
#include "time.h"
#include "sensors.h"
#include "vpd.h"
#include "git_sha.h"
#include "https_cert.h"
#include "console_logger.h"
#include "jtag.h"
#include "jtag_server_ws.h"
#include "muxes.h"

LOG_MODULE_REGISTER(redfish_app, CONFIG_LOG_DEFAULT_LEVEL);

/*** Redfish HTTP handlers ***/

#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
/*
 * A ReplaceCertificate request: the largest chain that can be installed, as
 * PEM, with its line breaks escaped in the JSON string, a BEGIN/END pair per
 * certificate, and the rest of the request. Clients send the request in one
 * TLS record, so it can't be bigger than a received record either.
 */
#define USER_DATA_BUFFER_CERT_POST_SIZE							\
	MIN(CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN,						\
	    HTTPS_CERT_PEM_SIZE(HTTPS_CERT_CHAIN_DER_MAX) + HTTPS_CERT_CHAIN_DER_MAX / 48 +	\
	    HTTPS_CERT_CHAIN_COUNT_MAX * 64 + 512)
BUILD_ASSERT(USER_DATA_BUFFER_CERT_POST_SIZE >= HTTPS_CERT_PEM_SIZE(HTTPS_CERT_LEAF_DER_MAX),
	     "A ReplaceCertificate request must fit the largest certificate");
/*
 * The largest certificate that can be installed, plus its escaped line
 * breaks and the rest of the Certificate resource. A certificate whose
 * subject and issuer don't fit as well isn't installed, see
 * cert_resource_check().
 */
#define USER_DATA_BUFFER_CERT_GET_SIZE	(HTTPS_CERT_PEM_SIZE(HTTPS_CERT_LEAF_DER_MAX) + 1536)
/*
 * Room for those and the other requests. The certificate GET and
 * GenerateCSR handlers also take working buffers, about 4.2 and 1.5 KiB,
 * from here while they run. If a ReplaceCertificate request is being
 * received at the same time, there's no room for the GET's, and it gets a
 * 503.
 */
#define USER_DATA_HEAP_SIZE		(2048 + USER_DATA_BUFFER_CERT_POST_SIZE + \
					 USER_DATA_BUFFER_CERT_GET_SIZE)
#else
#define USER_DATA_HEAP_SIZE		2048
#endif

K_HEAP_DEFINE(heap_data_buffer, USER_DATA_HEAP_SIZE);

/* Error response body */
struct redfish_message {
	const char *message_id;
	const char *message;
};
static const struct json_obj_descr message_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_message, "MessageId", message_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_message, "Message", message, JSON_TOK_STRING),
};

struct redfish_error_body {
	const char *code;
	const char *message;
	struct redfish_message extended_info[1];
	size_t extended_info_len;
};
static const struct json_obj_descr error_body_descr[] = {
	JSON_OBJ_DESCR_PRIM(struct redfish_error_body, code, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM(struct redfish_error_body, message, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_error_body, "@Message.ExtendedInfo",
				       extended_info, 1, extended_info_len,
				       message_descr, ARRAY_SIZE(message_descr)),
};

struct redfish_error {
	struct redfish_error_body error;
};
static const struct json_obj_descr error_descr[] = {
	JSON_OBJ_DESCR_OBJECT(struct redfish_error, error, error_body_descr),
};

/*
 * Make a POST handler respond with status and a Redfish error body,
 * replacing the request in user_data. Returns status.
 */
static __maybe_unused int redfish_error(struct http_resource_user_data *user_data, int status,
					const char *message_id, const char *message)
{
	const struct redfish_error error = {
		.error = {
			.code = message_id,
			.message = message,
			.extended_info = { { .message_id = message_id, .message = message } },
			.extended_info_len = 1,
		},
	};

	LOG_WRN("%s", message);

	user_data->data_len = 0;
	user_data->respond = json_obj_encode(error_descr, ARRAY_SIZE(error_descr), &error,
					     user_data_json_append, user_data) == 0;
	return status;
}

/* Redfish resources are HTTP_HANDLER() resources, see http.h */
#define REDFISH_HANDLER		HTTP_HANDLER
#define REDFISH_HANDLER_SIZED	HTTP_HANDLER_SIZED
#define REDFISH_HANDLER_RAW	HTTP_HANDLER_RAW

/*** Core Redfish types/containers ***/

/* Collection: Member nested object */
struct redfish_member {
	const char *odata_id;
};
static const struct json_obj_descr member_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_member, "@odata.id",
				  odata_id, JSON_TOK_STRING),
};

/* A collection has one member, or a serial interface per host console, or a mux per board mux */
#ifdef CONFIG_APP_CONSOLE_LOGGER
#define REDFISH_SERIAL_INTERFACES	NCONSOLE
#else
#define REDFISH_SERIAL_INTERFACES	0
#endif
#ifdef CONFIG_APP_MUXES
#define REDFISH_MUXES			NMUX
#else
#define REDFISH_MUXES			0
#endif

#define REDFISH_COLLECTION_MEMBERS_MAX MAX(1, MAX(REDFISH_SERIAL_INTERFACES, REDFISH_MUXES))

#define MUXES_URL			"/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes"

/* Collection of members */
struct redfish_collection {
	const char *odata_id;
	const char *odata_type;
	const char *name;
	int32_t members_count;
	size_t members_len;
	struct redfish_member members[REDFISH_COLLECTION_MEMBERS_MAX];
};
static const struct json_obj_descr collection_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_collection, "@odata.id",
				  odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_collection, "@odata.type",
				  odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_collection, "Name",
				  name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_collection,
				  "Members@odata.count", members_count,
				  JSON_TOK_NUMBER),
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_collection,
				       "Members", members,
				       REDFISH_COLLECTION_MEMBERS_MAX, members_len,
				       member_descr, ARRAY_SIZE(member_descr)),
};

/* Link (nested by others) */
struct redfish_link {
	const char *odata_id;
};
static const struct json_obj_descr link_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_link, "@odata.id",
				  odata_id, JSON_TOK_STRING),
};

/* ResetType array */
struct redfish_reset_action {
	const char *target;
	const char *reset_type_values[6];
	size_t reset_type_values_len;
};
static const struct json_obj_descr reset_action_descr[] = {
	JSON_OBJ_DESCR_PRIM(struct redfish_reset_action, target, JSON_TOK_STRING),
	JSON_OBJ_DESCR_ARRAY_NAMED(struct redfish_reset_action,
				   "ResetType@Redfish.AllowableValues",
				   reset_type_values, 6, reset_type_values_len,
				   JSON_TOK_STRING),
};

struct redfish_reset_payload {
	const char *reset_type;
};
static const struct json_obj_descr reset_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_reset_payload, "ResetType",
				  reset_type, JSON_TOK_STRING)
};


/*** /redfish/ ***/
struct redfish_version {
	const char *v1;
};
static const struct json_obj_descr version_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_version, "v1",
				  v1, JSON_TOK_STRING),
};

/* GET /redfish/ */
static int redfish_version_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_version version = {
		.v1 = "/redfish/v1/"
	};
	int ret;

	ret = json_obj_encode(version_descr, ARRAY_SIZE(version_descr),
			      &version, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode redfish/v1/: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(redfish_version, "/redfish/",
		false, /* do not require auth */
		redfish_version_get_handler, NULL, NULL);
ALL_HTTP_RESOURCE_DEFINE(redfish_version_no_slash, "/redfish", &redfish_version_detail);

/*** /redfish/v1/ ***/
/* ServiceRoot Links (Sessions is mandatory per the ServiceRoot schema) */
struct redfish_service_root_links {
	struct redfish_link sessions;
};
static const struct json_obj_descr service_root_links_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root_links, "Sessions",
				    sessions, link_descr),
};

struct redfish_service_root {
	const char *odata_type;
	const char *odata_id;
	const char *id;
	const char *name;
	const char *redfish_version;
	const char *uuid;
	struct redfish_link account_service;
	struct redfish_link session_service;
	struct redfish_link systems;
	struct redfish_link managers;
	struct redfish_link chassis;
#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
	struct redfish_link certificate_service;
#endif
#ifdef CONFIG_APP_MCUBOOT_UPDATE
	struct redfish_link update_service;
#endif
	struct redfish_service_root_links links;
};
static const struct json_obj_descr service_root_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_service_root, "@odata.type",
				  odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_service_root, "@odata.id",
				  odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_service_root, "Id",
				  id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_service_root, "Name",
				  name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_service_root, "RedfishVersion",
				  redfish_version, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_service_root, "UUID",
				  uuid, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root, "AccountService",
				    account_service, link_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root, "SessionService",
				    session_service, link_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root, "Managers",
				    managers, link_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root, "Systems",
				    systems, link_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root, "Chassis",
				    chassis, link_descr),
#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root, "CertificateService",
				    certificate_service, link_descr),
#endif
#ifdef CONFIG_APP_MCUBOOT_UPDATE
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root, "UpdateService",
				    update_service, link_descr),
#endif
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_service_root, "Links",
				    links, service_root_links_descr),
};

/* GET /redfish/v1/ */
static int service_root_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_service_root service_root = {
		.odata_type = "#ServiceRoot.v1_16_1.ServiceRoot",
		.odata_id = "/redfish/v1/",
		.id = "RootService",
		.name = "Root Service",
		.redfish_version = "1.15.0",
		.uuid = "92384634-2938-2342-8820-489239905423",
		.account_service = {
			.odata_id = "/redfish/v1/AccountService"
		},
		.session_service = {
			.odata_id = "/redfish/v1/SessionService"
		},
		.managers = {
			.odata_id = "/redfish/v1/Managers"
		},
		.systems = {
			.odata_id = "/redfish/v1/Systems"
		},
		.chassis = {
			.odata_id = "/redfish/v1/Chassis"
		},
#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
		.certificate_service = {
			.odata_id = "/redfish/v1/CertificateService"
		},
#endif
#ifdef CONFIG_APP_MCUBOOT_UPDATE
		.update_service = {
			.odata_id = "/redfish/v1/UpdateService"
		},
#endif
		.links = {
			.sessions = {
				.odata_id = "/redfish/v1/SessionService/Sessions"
			},
		},
	};
	int ret;

	ret = json_obj_encode(service_root_descr, ARRAY_SIZE(service_root_descr),
				&service_root, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode service root: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(service_root, "/redfish/v1/",
		false, /* do not require auth */
		service_root_get_handler, NULL, NULL);
ALL_HTTP_RESOURCE_DEFINE(service_root_no_slash, "/redfish/v1", &service_root_detail);

/*** /redfish/v1/SessionService ***/
struct redfish_session_service {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	struct redfish_link sessions;
};
static const struct json_obj_descr session_service_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_session_service, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_session_service, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_session_service, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_session_service, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_session_service, "Sessions", sessions, link_descr),
};

/* GET /redfish/v1/SessionService */
static int session_service_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_session_service session_service = {
		.odata_id = "/redfish/v1/SessionService",
		.odata_type = "#SessionService.v1_1_9.SessionService",
		.id = "SessionService",
		.name = "Session Service",
		.sessions = {
			.odata_id = "/redfish/v1/SessionService/Sessions",
		},
	};
	int ret;

	ret = json_obj_encode(session_service_descr, ARRAY_SIZE(session_service_descr),
				&session_service, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode session service: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(session_service, "/redfish/v1/SessionService",
		false, /* do not require auth */
		session_service_get_handler, NULL, NULL);

/*** /redfish/v1/SessionService/Sessions ***/
/*
 * WallaBMC uses HTTP Basic auth and has no active sessions, so this is an
 * empty (but schema-valid) SessionCollection.
 */
/* GET /redfish/v1/SessionService/Sessions */
static int sessions_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection sessions_collection = {
		.odata_id = "/redfish/v1/SessionService/Sessions",
		.odata_type = "#SessionCollection.SessionCollection",
		.name = "Session Collection",
		.members_count = 0,
		.members_len = 0,
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
				&sessions_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode sessions collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(sessions_collection, "/redfish/v1/SessionService/Sessions",
		true, /* require auth */
		sessions_collection_get_handler, NULL, NULL);


/*** /redfish/v1/odata ***/
struct redfish_odata_value {
	const char *name;
	const char *kind;
	const char *url;
};
static const struct json_obj_descr odata_value_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_odata_value, "name",
				  name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_odata_value, "kind",
				  kind, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_odata_value, "url",
				  url, JSON_TOK_STRING),
};

#ifdef CONFIG_APP_MCUBOOT_UPDATE
#define REDFISH_ODATA_VALUES_MAX 6
#else
#define REDFISH_ODATA_VALUES_MAX 5
#endif

struct redfish_odata {
	const char *odata_context;
	size_t value_count;
	struct redfish_odata_value value[REDFISH_ODATA_VALUES_MAX];
};
static const struct json_obj_descr odata_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_odata, "@odata.context",
				  odata_context, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_odata, "value", value,
				       REDFISH_ODATA_VALUES_MAX, value_count,
				       odata_value_descr, ARRAY_SIZE(odata_value_descr)),
};

/* GET /redfish/v1/odata */
static int odata_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_odata odata = {
		.odata_context = "/redfish/v1/$metadata",
		.value_count = REDFISH_ODATA_VALUES_MAX,
		.value = {
			{ .name = "Service", .kind = "Singleton", .url = "/redfish/v1/", },
			{ .name = "Systems", .kind = "Singleton", .url = "/redfish/v1/Systems", },
			{ .name = "Managers", .kind = "Singleton", .url = "/redfish/v1/Managers", },
			{ .name = "AccountService", .kind = "Singleton", .url = "/redfish/v1/AccountService", },
			{ .name = "Chassis", .kind = "Singleton", .url = "/redfish/v1/Chassis", },
#ifdef CONFIG_APP_MCUBOOT_UPDATE
			{ .name = "UpdateService", .kind = "Singleton", .url = "/redfish/v1/UpdateService", },
#endif
		},
	};
	int ret;

	ret = json_obj_encode(odata_descr, ARRAY_SIZE(odata_descr),
				&odata, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode odata: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(odata, "/redfish/v1/odata",
		false, /* do not require auth */
		odata_get_handler, NULL, NULL);

/*** /redfish/v1/AccountService ***/
struct redfish_account_service {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	struct redfish_link accounts;
};
static const struct json_obj_descr account_service_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account_service, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account_service, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account_service, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account_service, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_account_service, "Accounts", accounts, link_descr),
};

/* GET /redfish/v1/AccountService */
static int account_service_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_account_service account_service = {
		.odata_id = "/redfish/v1/AccountService",
		.odata_type = "#AccountService.v1_10_0.AccountService",
		.id = "AccountService",
		.name = "Account Service",
		.accounts = {
			.odata_id = "/redfish/v1/AccountService/Accounts",
		},
	};
	int ret;

	ret = json_obj_encode(account_service_descr, ARRAY_SIZE(account_service_descr),
				&account_service, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode account service: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(account_service, "/redfish/v1/AccountService",
		false, /* do not require auth */
		account_service_get_handler, NULL, NULL);

/* GET /redfish/v1/AccountService/Accounts */
static int accounts_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection accounts_collection = {
		.odata_id = "/redfish/v1/AccountService/Accounts",
		.odata_type = "#ManagerAccountCollection.ManagerAccountCollection",
		.name = "Accounts Collection",
		.members_count = 1,
		.members = {
			{
				.odata_id = "/redfish/v1/AccountService/Accounts/1",
			},
		},
		.members_len = 1,
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
				&accounts_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode manager: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(accounts_collection, "/redfish/v1/AccountService/Accounts",
		true, /* require auth */
		accounts_collection_get_handler, NULL, NULL);

/*** /redfish/v1/AccountService/Account/1 ***/
struct redfish_account {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *role_id;
	const char *name;
	const char *user_name;
	const char *password; // Write-only
	const char *account_types[1];
	size_t account_types_count;
};
static const struct json_obj_descr account_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account, "RoleId", role_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account, "UserName", user_name, JSON_TOK_STRING),
	// Password is usually not returned in GET, but we need descriptor for PATCH parsing
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_account, "Password", password, JSON_TOK_STRING),
	JSON_OBJ_DESCR_ARRAY_NAMED(struct redfish_account, "AccountTypes", account_types,
				   1, account_types_count, JSON_TOK_STRING),
};

/* PATCH /redfish/v1/AccountService/Account/1 */
static int account_patch_handler(struct http_resource_user_data *user_data)
{
	struct redfish_account payload;
	int ret;

	memset(&payload, 0, sizeof(payload));
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     account_descr, ARRAY_SIZE(account_descr), &payload);
	if (ret < 0) {
		LOG_ERR("Account: Bad JSON (err=%d)", ret);
		return HTTP_400_BAD_REQUEST;
	}

	if (payload.password) {
		ret = config_bmc_password_set(payload.password);
		if (ret) {
			LOG_ERR("Account: Failed to set password (err=%d)", ret);
			return ret == -EINVAL ? HTTP_400_BAD_REQUEST
					      : HTTP_500_INTERNAL_SERVER_ERROR;
		}
		LOG_INF("Admin Password Updated");
	}

	return 0;
}

/* GET /redfish/v1/AccountService/Account/1 */
static int account_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_account account = {
		.odata_id = "/redfish/v1/AccountService/Accounts/1",
		.odata_type = "#ManagerAccount.v1_9_0.ManagerAccount",
		.id = "1",
		.name = "Administrator",
		.role_id = "Administrator",
		.user_name = "admin",
		.password = NULL,
		/*
		 * Zephyr's JSON parser turns NULL password into an empty string
		 * ("") instead of null. That causes redfish validation to complain,
		 * but it shouldn't be a big deal.
		 */
		.account_types = { "Redfish" },
		.account_types_count = 1,
	};
	int ret;

	ret = json_obj_encode(account_descr, ARRAY_SIZE(account_descr),
				&account, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode account: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(account, "/redfish/v1/AccountService/Accounts/1",
		true, /* require auth */
		account_get_handler, account_patch_handler, NULL);

/*** /redfish/v1/Managers ***/
/* GET /redfish/v1/Managers */
static int managers_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection managers_collection = {
		.odata_id = "/redfish/v1/Managers",
		.odata_type = "#ManagerCollection.ManagerCollection",
		.name = "Manager Collection",
		.members_count = 1,
		.members = {
			{
				.odata_id = "/redfish/v1/Managers/bmc"
			}
		},
		.members_len = 1
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
				&managers_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode managers collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(managers_collection, "/redfish/v1/Managers",
		true, /* require auth */
		managers_collection_get_handler, NULL, NULL);

/*** /redfish/v1/Managers/bmc ***/

/* Manager: Actions nested object */
struct redfish_manager_actions {
	struct redfish_reset_action reset_action;
};

static const struct json_obj_descr manager_actions_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_manager_actions, "#Manager.Reset",
				    reset_action, reset_action_descr),
};

/* Manager: CommandShell nested object, for the BMC shell on the network */
struct redfish_command_shell {
	bool service_enabled;
	int32_t max_concurrent_sessions;
	const char *connect_types[2];
	size_t connect_types_len;
};
static const struct json_obj_descr command_shell_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_command_shell, "ServiceEnabled",
				  service_enabled, JSON_TOK_TRUE),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_command_shell, "MaxConcurrentSessions",
				  max_concurrent_sessions, JSON_TOK_NUMBER),
	JSON_OBJ_DESCR_ARRAY_NAMED(struct redfish_command_shell, "ConnectTypesSupported",
				   connect_types, 2, connect_types_len, JSON_TOK_STRING),
};

struct redfish_manager_oem_wallabmc {
	const char *odata_type;
	const char *zephyr_version;
	const char *command_shell_web_socket_uri;
	struct redfish_link muxes;
};
static const struct json_obj_descr manager_oem_wallabmc_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager_oem_wallabmc,
				   "@odata.type", odata_type,
				   JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager_oem_wallabmc,
				   "ZephyrVersion", zephyr_version,
				   JSON_TOK_STRING),
#ifdef CONFIG_SHELL_BACKEND_WEBSOCKET
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager_oem_wallabmc,
				   "CommandShellWebSocketUri", command_shell_web_socket_uri,
				   JSON_TOK_STRING),
#endif
#ifdef CONFIG_APP_MUXES
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_manager_oem_wallabmc,
				    "Muxes", muxes, link_descr),
#endif
};
struct redfish_manager_oem {
	struct redfish_manager_oem_wallabmc wallabmc;
};
static const struct json_obj_descr manager_oem_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_manager_oem, "WallaBMC",
				     wallabmc, manager_oem_wallabmc_descr),
};
struct redfish_manager {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	const char *uuid;
	const char *date_time;
	const char *firmware_version;
	struct redfish_command_shell command_shell;
	struct redfish_manager_oem oem;
	struct redfish_link ethernet_interfaces;
	struct redfish_link serial_interfaces;
	struct redfish_manager_actions actions;
};
static const struct json_obj_descr manager_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager, "UUID", uuid, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager, "DateTime", date_time, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_manager, "FirmwareVersion", firmware_version, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_manager, "CommandShell", command_shell, command_shell_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_manager, "Oem", oem, manager_oem_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_manager, "EthernetInterfaces", ethernet_interfaces, link_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_manager, "SerialInterfaces", serial_interfaces, link_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_manager, "Actions", actions, manager_actions_descr),
};

static const char *get_iso_time(void)
{
	static char str[30];
	struct timespec ts;
	struct tm *tm_info;

	clock_gettime(CLOCK_REALTIME, &ts);
	tm_info = gmtime(&ts.tv_sec);
	strftime(str, sizeof(str), "%Y-%m-%dT%H:%M:%SZ", tm_info);

	return str;
}

/* PATCH /redfish/v1/Managers/bmc */
static int manager_patch_handler(struct http_resource_user_data *user_data)
{
	struct redfish_manager payload;
	int ret;

	memset(&payload, 0, sizeof(payload));
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     manager_descr, ARRAY_SIZE(manager_descr), &payload);
	if (ret < 0) {
		LOG_ERR("Manager: Bad JSON (err=%d)", ret);
		return HTTP_400_BAD_REQUEST;
	}

	if (payload.date_time) {
		ret = time_set_from_iso_str(payload.date_time);
		if (ret) {
			LOG_ERR("Failed to set date/time (err=%d)", ret);
			return HTTP_500_INTERNAL_SERVER_ERROR;
		}
	}

	return 0;
}

/* GET /redfish/v1/Managers/bmc */
static int manager_get_handler(struct http_resource_user_data *user_data)
{
	struct redfish_manager manager = {
		.odata_id = "/redfish/v1/Managers/bmc",
		.odata_type = "#Manager.v1_11_0.Manager",
		.id = "bmc",
		.uuid = NULL,
		.name = "WallaBMC",
		.date_time = get_iso_time(),
		.firmware_version = PROJECT_GIT_SHA,
		.oem = { .wallabmc = {
			.odata_type = "#WallaBMC.v1_0_0.WallaBMC",
			.zephyr_version = BANNER_VERSION,
#ifdef CONFIG_SHELL_BACKEND_WEBSOCKET
			.command_shell_web_socket_uri = "/" CONFIG_SHELL_WEBSOCKET_ENDPOINT_URL,
#endif
			.muxes = { .odata_id = MUXES_URL },
		} },
		.ethernet_interfaces = {
			.odata_id = "/redfish/v1/Managers/bmc/EthernetInterfaces",
		},
		.serial_interfaces = {
			.odata_id = "/redfish/v1/Managers/bmc/SerialInterfaces",
		},
		.actions = {
			.reset_action = {
				.target = "/redfish/v1/Managers/bmc/Actions/Manager.Reset",
				.reset_type_values = {
					"ForceRestart"
				},
				.reset_type_values_len = 1
			},
		},
	};
	struct redfish_command_shell *shell = &manager.command_shell;
	int ret;

	/*
	 * Each shell that is built serves one client at a time. That holds
	 * for the websocket even where both HTTP services are built: their
	 * backends share a socket service, which polls the last client only.
	 */
	if (IS_ENABLED(CONFIG_SHELL_BACKEND_WEBSOCKET))
		shell->connect_types[shell->connect_types_len++] = "Oem";
	if (IS_ENABLED(CONFIG_SHELL_BACKEND_TELNET))
		shell->connect_types[shell->connect_types_len++] = "Telnet";
	shell->max_concurrent_sessions = shell->connect_types_len;
	shell->service_enabled = shell->connect_types_len > 0;

	ret = get_bmc_uuid_string(&manager.uuid);
	if (ret < 0) {
		LOG_ERR("Failed to get BMC UUID: %d", ret);
	}

	ret = json_obj_encode(manager_descr, ARRAY_SIZE(manager_descr),
				&manager, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode manager: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(manager, "/redfish/v1/Managers/bmc",
		true, /* require auth */
		manager_get_handler, manager_patch_handler, NULL);

/*** /redfish/v1/Managers/bmc/EthernetInterfaces ***/
/* GET /redfish/v1/Managers/bmc/EthernetInterfaces */
static int ethernet_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection ethernet_collection = {
		.odata_id = "/redfish/v1/Managers/bmc/EthernetInterfaces",
		.odata_type = "#EthernetInterfaceCollection.EthernetInterfaceCollection",
		.name = "Ethernet Interface Collection",
		.members_count = 1,
		.members = {
			{
				.odata_id = "/redfish/v1/Managers/bmc/EthernetInterfaces/eth0"
			}
		},
		.members_len = 1
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
				&ethernet_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode ethernet interfaces collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(ethernet_interfaces, "/redfish/v1/Managers/bmc/EthernetInterfaces",
		true, /* require auth */
		ethernet_collection_get_handler, NULL, NULL);

/*** /redfish/v1/Managers/bmc/EthernetInterfaces/eth0 ***/
/* DHCPv4 */
struct redfish_dhcp_v4 {
	uint8_t dhcp_enabled;
};
static const struct json_obj_descr dhcp_v4_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_dhcp_v4, "DHCPEnabled", dhcp_enabled, JSON_TOK_TRUE),
};

/* IPv4Address */
struct redfish_ipv4_addr {
	const char *address;
	const char *subnet_mask;
	const char *gateway;
	const char *address_origin;
};
static const struct json_obj_descr ipv4_addr_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ipv4_addr, "Address", address, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ipv4_addr, "SubnetMask", subnet_mask, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ipv4_addr, "Gateway", gateway, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ipv4_addr, "AddressOrigin", address_origin, JSON_TOK_STRING),
};

/* EthInterface */
struct redfish_ethernet_interface {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	const char *host_name;
	struct redfish_dhcp_v4 dhcp_v4;
	struct redfish_ipv4_addr ipv4_addresses[1];
	size_t ipv4_count;
	struct redfish_ipv4_addr ipv4_static_addresses[1];
	size_t ipv4_static_count;
};
static const struct json_obj_descr ethernet_interface_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ethernet_interface, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ethernet_interface, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ethernet_interface, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ethernet_interface, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ethernet_interface, "HostName", host_name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_ethernet_interface, "DHCPv4", dhcp_v4, dhcp_v4_descr),
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_ethernet_interface, "IPv4Addresses", ipv4_addresses,
		       1, ipv4_count, ipv4_addr_descr, ARRAY_SIZE(ipv4_addr_descr)),
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_ethernet_interface, "IPv4StaticAddresses", ipv4_static_addresses,
		       1, ipv4_static_count, ipv4_addr_descr, ARRAY_SIZE(ipv4_addr_descr)),
};

/* PATCH /redfish/v1/Managers/bmc/EthernetInterfaces/eth0 */
static int ethernet_patch_handler(struct http_resource_user_data *user_data)
{
	struct redfish_ethernet_interface payload;
	int ret;

	memset(&payload, 0, sizeof(payload));
	payload.dhcp_v4.dhcp_enabled = 0xff; /* sentinel */
	payload.ipv4_static_count = -1;
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     ethernet_interface_descr,
			     ARRAY_SIZE(ethernet_interface_descr), &payload);
	if (ret < 0) {
		LOG_ERR("eth0: Bad JSON (err=%d)", ret);
		return HTTP_400_BAD_REQUEST;
	}

	if (payload.host_name) {
		ret = config_bmc_hostname_set(payload.host_name);
		if (ret) {
			LOG_ERR("Failed to set hostname (err=%d)", ret);
			return ret == -EINVAL ? HTTP_400_BAD_REQUEST :
					       HTTP_500_INTERNAL_SERVER_ERROR;
		}
	}

	if (payload.dhcp_v4.dhcp_enabled != 0xff)
		config_bmc_use_dhcp4_set(payload.dhcp_v4.dhcp_enabled);

	if (payload.ipv4_static_count != -1) {
		struct redfish_ipv4_addr *redfish_static_addr = &payload.ipv4_static_addresses[0];

		/* If count is 0 then the addresses will be 0 (which clears the static IP) */
		ret = config_bmc_default_ip4_set(redfish_static_addr->address);
		if (ret) {
			LOG_ERR("Failed to set static IP address (err=%d)", ret);
			return HTTP_500_INTERNAL_SERVER_ERROR;
		}

		ret = config_bmc_default_ip4_nm_set(redfish_static_addr->subnet_mask);
		if (ret) {
			LOG_ERR("Failed to set static IP subnet mask address (err=%d)", ret);
			return HTTP_500_INTERNAL_SERVER_ERROR;
		}

		ret = config_bmc_default_ip4_gw_set(redfish_static_addr->gateway);
		if (ret) {
			LOG_ERR("Failed to set static IP gateway address (err=%d)", ret);
			return HTTP_500_INTERNAL_SERVER_ERROR;
		}
	}

	return 0;
}

/* GET /redfish/v1/Managers/bmc/EthernetInterfaces/eth0 */
static int ethernet_get_handler(struct http_resource_user_data *user_data)
{
	struct redfish_ethernet_interface ethernet_interface = {
		.odata_id = "/redfish/v1/Managers/bmc/EthernetInterfaces/eth0",
		.odata_type = "#EthernetInterface.v1_5_0.EthernetInterface",
		.id = "eth0",
		.name = "BMC Ethernet Interface",
		.host_name = net_hostname_get(),
		.dhcp_v4 = { .dhcp_enabled = config_bmc_use_dhcp4(), },
		.ipv4_count = 0,
		.ipv4_static_count = 0,
		.ipv4_static_addresses = {
			{
				.address = "0.0.0.0",
				.subnet_mask = "0.0.0.0",
				.gateway = "0.0.0.0",
			},
		},
	};
	int ret;

	struct net_if *iface = net_if_get_default();
	char ip_str[NET_IPV4_ADDR_LEN];
	char nm_str[NET_IPV4_ADDR_LEN];
	char gw_str[NET_IPV4_ADDR_LEN];
	if (iface) {
		struct redfish_ipv4_addr *redfish_addr = &ethernet_interface.ipv4_addresses[0];
		const struct net_if_ipv4 *ipv4 = iface->config.ip.ipv4;

		for (int i = 0; i < NET_IF_MAX_IPV4_ADDR; i++) {
			const struct net_if_addr_ipv4 *addr = &ipv4->unicast[i];

			if (addr->ipv4.is_used) {
				ethernet_interface.ipv4_count = 1;
				net_addr_ntop(AF_INET, &addr->ipv4.address.in_addr, ip_str, sizeof(ip_str));
				redfish_addr->address = ip_str;
				net_addr_ntop(AF_INET, &addr->netmask, nm_str, sizeof(nm_str));
				redfish_addr->subnet_mask = nm_str;
				if (addr->ipv4.addr_type == NET_ADDR_DHCP)
					redfish_addr->address_origin = "DHCP";
				else if (addr->ipv4.addr_type == NET_ADDR_MANUAL ||
					 addr->ipv4.addr_type == NET_ADDR_OVERRIDABLE)
					redfish_addr->address_origin = "Static";
				else
					redfish_addr->address_origin = "Unknown";

				if (addr->ipv4.addr_state == NET_ADDR_PREFERRED)
					break;
			}
		}

		if (ethernet_interface.ipv4_count == 1) {
			const struct net_in_addr gw_addr = net_if_ipv4_get_gw(iface);

			if (gw_addr.s_addr) {
				net_addr_ntop(AF_INET, &gw_addr, gw_str, sizeof(gw_str));
				redfish_addr->gateway = gw_str;
			} else {
				redfish_addr->gateway = "0.0.0.0";
			}
		}
	}

	if (config_bmc_default_ip4()) {
		struct redfish_ipv4_addr *redfish_static_addr = &ethernet_interface.ipv4_static_addresses[0];
		char static_ip_str[NET_IPV4_ADDR_LEN];
		char static_nm_str[NET_IPV4_ADDR_LEN];
		char static_gw_str[NET_IPV4_ADDR_LEN];
		uint32_t addr;

		ethernet_interface.ipv4_static_count = 1,

		addr = config_bmc_default_ip4();
		net_addr_ntop(AF_INET, &addr, static_ip_str, sizeof(static_ip_str));
		redfish_static_addr->address = static_ip_str;

		addr = config_bmc_default_ip4_nm();
		net_addr_ntop(AF_INET, &addr, static_nm_str, sizeof(static_nm_str));
		redfish_static_addr->subnet_mask = static_nm_str;

		addr = config_bmc_default_ip4_gw();
		net_addr_ntop(AF_INET, &addr, static_gw_str, sizeof(static_gw_str));
		redfish_static_addr->gateway = static_gw_str;
	}

	ret = json_obj_encode(ethernet_interface_descr, ARRAY_SIZE(ethernet_interface_descr),
				&ethernet_interface, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode ethernet interface: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(ethernet, "/redfish/v1/Managers/bmc/EthernetInterfaces/eth0",
		true, /* require auth */
		ethernet_get_handler, ethernet_patch_handler, NULL);

/*** /redfish/v1/Managers/bmc/NetworkProtocol ***/
struct redfish_ntp {
	uint8_t protocol_enabled;
	const char *ntp_servers[1];
	size_t ntp_servers_count;
};
static const struct json_obj_descr ntp_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_ntp , "ProtocolEnabled", protocol_enabled, JSON_TOK_TRUE),
	JSON_OBJ_DESCR_ARRAY_NAMED(struct redfish_ntp , "NTPServers", ntp_servers, 1, ntp_servers_count, JSON_TOK_STRING),
};

#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
struct redfish_https {
	uint8_t protocol_enabled;
	int32_t port;
	struct redfish_link certificates;
};
static const struct json_obj_descr https_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_https, "ProtocolEnabled", protocol_enabled, JSON_TOK_TRUE),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_https, "Port", port, JSON_TOK_NUMBER),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_https, "Certificates", certificates, link_descr),
};
#endif

#if defined(CONFIG_JTAG)
/*
 * The JTAG chains, each served to OpenOCD's remote_bitbang on a TCP port
 * with JTAG_SERVER_TCP and a websocket with JTAG_SERVER_WS, in devicetree
 * order. The schema has no JTAG, so they
 * are a WallaBMC extension, shaped like its protocols: a chain whose GPIOs
 * were not ready is listed as not enabled, with port 0.
 */
struct redfish_jtag {
	const char *name;
	bool protocol_enabled;
	int32_t port;
	const char *web_socket_uri;
};
static const struct json_obj_descr jtag_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_jtag, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_jtag, "ProtocolEnabled", protocol_enabled, JSON_TOK_TRUE),
#ifdef CONFIG_JTAG_SERVER_TCP
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_jtag, "Port", port, JSON_TOK_NUMBER),
#endif
#ifdef CONFIG_JTAG_SERVER_WS
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_jtag, "WebSocketUri", web_socket_uri, JSON_TOK_STRING),
#endif
};
struct redfish_network_protocol_oem_wallabmc {
	const char *odata_type;
	struct redfish_jtag jtag[NJTAG];
	size_t jtag_count;
};
static const struct json_obj_descr network_protocol_oem_wallabmc_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_network_protocol_oem_wallabmc,
				  "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_network_protocol_oem_wallabmc,
				       "JTAG", jtag, NJTAG, jtag_count,
				       jtag_descr, ARRAY_SIZE(jtag_descr)),
};
struct redfish_network_protocol_oem {
	struct redfish_network_protocol_oem_wallabmc wallabmc;
};
static const struct json_obj_descr network_protocol_oem_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_network_protocol_oem, "WallaBMC",
				    wallabmc, network_protocol_oem_wallabmc_descr),
};
#endif

/* NetworkProtocol */
struct redfish_network_protocol {
	const char *odata_type;
	const char *id;
	struct redfish_ntp ntp;
#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
	struct redfish_https https;
#endif
#if defined(CONFIG_JTAG)
	struct redfish_network_protocol_oem oem;
#endif
};
static const struct json_obj_descr network_protocol_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_network_protocol, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_network_protocol, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_network_protocol, "NTP", ntp, ntp_descr),
#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_network_protocol, "HTTPS", https, https_descr),
#endif
#if defined(CONFIG_JTAG)
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_network_protocol, "Oem", oem, network_protocol_oem_descr),
#endif
};

/* PATCH /redfish/v1/Managers/bmc/NetworkProtocol */
static int network_protocol_patch_handler(struct http_resource_user_data *user_data)
{
	struct redfish_network_protocol payload;
	int ret;

	memset(&payload, 0, sizeof(payload));
	payload.ntp.protocol_enabled = 0xff; /* sentinel */
	payload.ntp.ntp_servers_count = -1;

	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     network_protocol_descr,
			     ARRAY_SIZE(network_protocol_descr), &payload);
	if (ret < 0) {
		LOG_ERR("NetworkProtocol: Bad JSON (err=%d)", ret);
		return HTTP_400_BAD_REQUEST;
	}

	if (payload.ntp.ntp_servers_count != -1) {
		/* If count is 0 then the address will be 0 (which clears the static IP) */
		ret = config_bmc_ntp_server_set(payload.ntp.ntp_servers[0]);
		if (ret) {
			LOG_ERR("Failed to set NTP server address (err=%d)", ret);
			return HTTP_500_INTERNAL_SERVER_ERROR;
		}
	}

	if (payload.ntp.protocol_enabled != 0xff)
		config_bmc_use_ntp_set(payload.ntp.protocol_enabled);

	return 0;
}

/* GET /redfish/v1/Managers/bmc/NetworkProtocol */
static int network_protocol_get_handler(struct http_resource_user_data *user_data)
{
	struct redfish_network_protocol network_protocol = {
		.odata_type = "#ManagerNetworkProtocol.v1_9_0.ManagerNetworkProtocol",
		.id = "NetworkProtocol",
		.ntp = {
			.protocol_enabled = config_bmc_use_ntp(),
		},
#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
		.https = {
			.protocol_enabled = true,
			.port = 443,
			.certificates = {
				.odata_id = "/redfish/v1/Managers/bmc/NetworkProtocol/HTTPS/Certificates",
			},
		},
#endif
	};
	int ret;

	if (config_bmc_ntp_server()) {
		network_protocol.ntp.ntp_servers[0] = config_bmc_ntp_server();
		network_protocol.ntp.ntp_servers_count = 1;
	}

#if defined(CONFIG_JTAG)
	/* A chain is served when it came up and a server is built to serve it */
	const bool served = IS_ENABLED(CONFIG_JTAG_SERVER_TCP) || IS_ENABLED(CONFIG_JTAG_SERVER_WS);

	network_protocol.oem.wallabmc.odata_type = "#WallaBMC.v1_0_0.ManagerNetworkProtocol";
	for (unsigned i = 0; i < NJTAG; i++) {
		const struct jtag *jtag = jtag_get_node(i);

		network_protocol.oem.wallabmc.jtag[i] = (struct redfish_jtag) {
			.name = jtag->name,
			.protocol_enabled = jtag->enabled && served,
#ifdef CONFIG_JTAG_SERVER_TCP
			.port = jtag->listen_port,
#endif
#ifdef CONFIG_JTAG_SERVER_WS
			.web_socket_uri = jtag_ws_path(jtag),
#endif
		};
	}
	network_protocol.oem.wallabmc.jtag_count = NJTAG;
#endif

	ret = json_obj_encode(network_protocol_descr, ARRAY_SIZE(network_protocol_descr),
				&network_protocol, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode network protocol: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(network_protocol, "/redfish/v1/Managers/bmc/NetworkProtocol",
		true, /* require auth */
		network_protocol_get_handler, network_protocol_patch_handler, NULL);

/* POST /redfish/v1/Managers/bmc/Actions/Manager.Reset */
static int manager_reset_post_handler(struct http_resource_user_data *user_data)
{
	struct redfish_reset_payload payload;
	int ret;

	memset(&payload, 0, sizeof(payload));
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     reset_descr, ARRAY_SIZE(reset_descr), &payload);
	if (ret < 0 || !payload.reset_type) {
		LOG_ERR("Manager.Reset: Bad JSON (err=%d)", ret);
		return HTTP_400_BAD_REQUEST;
	}

	LOG_INF("Manager Reset Action: %s", payload.reset_type);

	if (strcmp(payload.reset_type, "ForceRestart") == 0) {
		bmc_reboot();

		/*
		 * A successful restart does not return success. This is an
		 * implementation detail. We could schedule work for later
		 * to do the reboot and return success here, but then there
		 * is no guarantee that would succeed. This is simpler for
		 * now and usable by the WebUI. If a client really wants
		 * success here, we could change it.
		 */

		LOG_ERR("Manager.Reset: type %s operation failed",
				payload.reset_type);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	} else {
		LOG_ERR("Manager.Reset: Bad reset type");
		return HTTP_400_BAD_REQUEST;
	}
}

REDFISH_HANDLER(manager_reset, "/redfish/v1/Managers/bmc/Actions/Manager.Reset",
		true, /* require auth */
		NULL, NULL, manager_reset_post_handler);

/*** /redfish/v1/Managers/bmc/SerialInterfaces ***/
/* The host consoles: a SerialInterface per console, named by its label */
#define SERIAL_INTERFACES_URL		"/redfish/v1/Managers/bmc/SerialInterfaces"
#define SERIAL_INTERFACE_URL(node)	SERIAL_INTERFACES_URL "/" DT_PROP(node, label)
#define SERIAL_INTERFACE_MEMBER(node)	{ .odata_id = SERIAL_INTERFACE_URL(node) },

/* GET /redfish/v1/Managers/bmc/SerialInterfaces */
static int serial_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection serial_collection = {
		.odata_id = SERIAL_INTERFACES_URL,
		.odata_type = "#SerialInterfaceCollection.SerialInterfaceCollection",
		.name = "Serial Interface Collection",
		.members_count = REDFISH_SERIAL_INTERFACES,
#ifdef CONFIG_APP_CONSOLE_LOGGER
		.members = {
			DT_FOREACH_STATUS_OKAY(wallabmc_console_uart, SERIAL_INTERFACE_MEMBER)
		},
#endif
		.members_len = REDFISH_SERIAL_INTERFACES,
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
			      &serial_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode serial interfaces collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(serial_interfaces, SERIAL_INTERFACES_URL,
		true, /* require auth */
		serial_collection_get_handler, NULL, NULL);

/*** /redfish/v1/Managers/bmc/SerialInterfaces/<console label> ***/

#ifdef CONFIG_APP_CONSOLE_LOGGER
/*
 * Where the console is served goes in an OEM object: the schema has no
 * property for it. A console behind a board mux adds the mux, the route
 * that reaches the BMC and whether the mux is on it; the descriptors come
 * in two versions for that, as a nested object cannot be shortened.
 */
struct redfish_serial_oem_wallabmc {
	const char *odata_type;
	const char *web_socket_uri;
	int32_t raw_tcp_port;
	const char *default_bit_rate;
	struct redfish_link mux;
	const char *mux_route;
	bool connected;
};
#define SERIAL_OEM_WALLABMC_DESCR						\
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_oem_wallabmc,		\
				  "@odata.type", odata_type, JSON_TOK_STRING),	\
	IF_ENABLED(CONFIG_APP_WEB_TERMINAL_HOST_SERIAL,				\
		   (JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_oem_wallabmc, \
					      "WebSocketUri", web_socket_uri,	\
					      JSON_TOK_STRING),))		\
	IF_ENABLED(CONFIG_CONSOLE_BRIDGE,					\
		   (JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_oem_wallabmc, \
					      "RawTcpPort", raw_tcp_port,	\
					      JSON_TOK_NUMBER),))		\
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_oem_wallabmc,		\
				  "DefaultBitRate", default_bit_rate, JSON_TOK_STRING),
static const struct json_obj_descr serial_oem_wallabmc_descr[] = {
	SERIAL_OEM_WALLABMC_DESCR
};
static const struct json_obj_descr serial_oem_wallabmc_mux_descr[] = {
	SERIAL_OEM_WALLABMC_DESCR
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_serial_oem_wallabmc, "Mux", mux, link_descr),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_oem_wallabmc, "MuxRoute", mux_route,
				  JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_oem_wallabmc, "Connected", connected,
				  JSON_TOK_TRUE),
};
struct redfish_serial_oem {
	struct redfish_serial_oem_wallabmc wallabmc;
};
static const struct json_obj_descr serial_oem_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_serial_oem, "WallaBMC",
				    wallabmc, serial_oem_wallabmc_descr),
};
static const struct json_obj_descr serial_oem_mux_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_serial_oem, "WallaBMC",
				    wallabmc, serial_oem_wallabmc_mux_descr),
};

struct redfish_serial_interface {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	bool interface_enabled;
	struct redfish_serial_oem oem;
	const char *bit_rate;
};
#define SERIAL_INTERFACE_DESCR(oem_descr)					\
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_interface, "@odata.id", odata_id, JSON_TOK_STRING), \
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_interface, "@odata.type", odata_type, JSON_TOK_STRING), \
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_interface, "Id", id, JSON_TOK_STRING), \
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_interface, "Name", name, JSON_TOK_STRING), \
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_interface, "InterfaceEnabled", interface_enabled, JSON_TOK_TRUE), \
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_serial_interface, "Oem", oem, oem_descr), \
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_interface, "BitRate", bit_rate, JSON_TOK_STRING),
static const struct json_obj_descr serial_interface_descr[] = {
	SERIAL_INTERFACE_DESCR(serial_oem_descr)
};
static const struct json_obj_descr serial_interface_mux_descr[] = {
	SERIAL_INTERFACE_DESCR(serial_oem_mux_descr)
};
BUILD_ASSERT(ARRAY_SIZE(serial_interface_mux_descr) == ARRAY_SIZE(serial_interface_descr),
	     "one shape, encoded with the one length");

/*
 * GET of any member. A get handler is not told its URL, so each member has
 * its own, made by SERIAL_INTERFACE_DEFINE(), which passes the console's
 * label and URL on.
 */
static int serial_interface_get(struct http_resource_user_data *user_data,
				const char *label, const char *odata_id, const char *mux_url)
{
	struct redfish_serial_interface serial_interface = {
		.odata_id = odata_id,
		.odata_type = "#SerialInterface.v1_3_0.SerialInterface",
		.id = label,
		.name = label,
	};
	const struct json_obj_descr *descr = serial_interface_descr;
	const struct console *c = console_find(label);
	char bit_rate[11];
	char default_bit_rate[11];
	int ret;

	if (!c)
		return HTTP_404_NOT_FOUND;

	serial_interface.interface_enabled = c->ready;

	snprintf(bit_rate, sizeof(bit_rate), "%u", (unsigned int)c->baud);
	serial_interface.bit_rate = bit_rate;
	snprintf(default_bit_rate, sizeof(default_bit_rate), "%u", (unsigned int)c->default_baud);
	serial_interface.oem.wallabmc.default_bit_rate = default_bit_rate;

	serial_interface.oem.wallabmc.odata_type = "#WallaBMC.v1_0_0.SerialInterface";
	if (IS_ENABLED(CONFIG_APP_WEB_TERMINAL_HOST_SERIAL))
		serial_interface.oem.wallabmc.web_socket_uri = console_ws_path(c);
	if (IS_ENABLED(CONFIG_CONSOLE_BRIDGE))
		serial_interface.oem.wallabmc.raw_tcp_port = console_bridge_port(c);
	if (c->mux && mux_url) {
		serial_interface.oem.wallabmc.mux.odata_id = mux_url;
		serial_interface.oem.wallabmc.mux_route = c->mux_route;
		serial_interface.oem.wallabmc.connected = console_connected(c);
		descr = serial_interface_mux_descr;
	}
	ret = json_obj_encode(descr, ARRAY_SIZE(serial_interface_descr), &serial_interface,
			      user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode serial interface %s: %d", label, ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

/*
 * A resource has a static path, so there is one per console, generated
 * from the devicetree; the node's ordinal makes the names unique. The
 * names go through REDFISH_HANDLER, which expands them before
 * REDFISH_HANDLER_SIZED pastes.
 */
/* PATCH parses with its own descriptor: BitRate is the only settable property */
struct redfish_serial_patch {
	const char *bit_rate;
};

static const struct json_obj_descr serial_patch_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_serial_patch, "BitRate", bit_rate, JSON_TOK_STRING),
};

/*
 * PATCH of member: BitRate, UART baud rate as a string, is kept persistent.
 */
static int serial_interface_patch(struct http_resource_user_data *user_data, const char *label)
{
	struct redfish_serial_patch payload;
	struct console *c = console_find(label);
	char message[96];
	unsigned long baud;
	char *end;
	int ret;

	if (!c)
		return HTTP_404_NOT_FOUND;

	memset(&payload, 0, sizeof(payload));
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     serial_patch_descr, ARRAY_SIZE(serial_patch_descr), &payload);
	if (ret < 0)
		return redfish_error(user_data, HTTP_400_BAD_REQUEST, "Base.1.8.MalformedJSON",
				     "The request body is not valid JSON");
	if (!payload.bit_rate)
		return redfish_error(user_data, HTTP_400_BAD_REQUEST, "Base.1.8.PropertyMissing",
				     "BitRate is the property to PATCH");
	baud = strtoul(payload.bit_rate, &end, 10);
	if (*end || baud == 0 || baud > INT32_MAX) {
		snprintf(message, sizeof(message), "BitRate \"%.20s\" is not a number of baud",
			 payload.bit_rate);
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.PropertyValueTypeError", message);
	}

	ret = console_baud_set(c, baud);
	if (ret == -EINVAL) {
		snprintf(message, sizeof(message), "The %s console's UART does not take %lu baud",
			 label, baud);
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.PropertyValueNotInList", message);
	}
	if (ret == -ENOTSUP) {
		snprintf(message, sizeof(message), "The %s console's UART cannot change its rate",
			 label);
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.PropertyNotWritable", message);
	}
	if (ret) {
		snprintf(message, sizeof(message), "The %s console: %lu baud failed (err=%d)", label,
			 baud, ret);
		return redfish_error(user_data, HTTP_500_INTERNAL_SERVER_ERROR,
				     "Base.1.8.GeneralError", message);
	}

	return 0;
}

#define SERIAL_INTERFACE(node)		UTIL_CAT(serial_interface_, DT_DEP_ORD(node))
#define SERIAL_INTERFACE_GET(node)	UTIL_CAT(serial_interface_get_, DT_DEP_ORD(node))
#define SERIAL_INTERFACE_PATCH(node)	UTIL_CAT(serial_interface_patch_, DT_DEP_ORD(node))

/* The console's mux resource, when it names a mux, made at build time as the URLs are */
#define SERIAL_INTERFACE_MUX_URL(node)						\
	COND_CODE_1(DT_NODE_HAS_PROP(node, mux),				\
		    (MUXES_URL "/" DT_PROP(DT_PHANDLE(node, mux), label)), (NULL))

#define SERIAL_INTERFACE_DEFINE(node)						\
static int SERIAL_INTERFACE_GET(node)(struct http_resource_user_data *user_data) \
{										\
	return serial_interface_get(user_data, DT_PROP(node, label),		\
				    SERIAL_INTERFACE_URL(node),			\
				    SERIAL_INTERFACE_MUX_URL(node));		\
}										\
static int SERIAL_INTERFACE_PATCH(node)(struct http_resource_user_data *user_data) \
{										\
	return serial_interface_patch(user_data, DT_PROP(node, label));		\
}										\
REDFISH_HANDLER(SERIAL_INTERFACE(node), SERIAL_INTERFACE_URL(node),		\
		true, /* require auth */					\
		SERIAL_INTERFACE_GET(node), SERIAL_INTERFACE_PATCH(node), NULL)

DT_FOREACH_STATUS_OKAY(wallabmc_console_uart, SERIAL_INTERFACE_DEFINE)
#endif /* CONFIG_APP_CONSOLE_LOGGER */

/*** /redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes ***/

/*
 * The board's muxes, the wallabmc,mux nodes: the schema has no resource
 * for a signal router, so they are an OEM collection, linked from the
 * manager's Oem.WallaBMC. A member tells the routes a mux has, the one
 * chosen for it and its default; a PATCH of Route moves it, and the route
 * is kept across reboots. While a subsystem holds the mux on a route of
 * its own, a JTAG session say, ActiveRoute and Owner tell so, and the
 * PATCH is refused.
 */
#ifdef CONFIG_APP_MUXES
#define MUX_URL(node)		MUXES_URL "/" DT_PROP(node, label)
#define MUX_MEMBER(node)	{ .odata_id = MUX_URL(node) },

/* GET /redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes */
static int muxes_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection muxes_collection = {
		.odata_id = MUXES_URL,
		.odata_type = "#WallaBMC.v1_0_0.MuxCollection",
		.name = "Mux Collection",
		.members_count = NMUX,
		.members = {
			DT_FOREACH_STATUS_OKAY(wallabmc_mux, MUX_MEMBER)
		},
		.members_len = NMUX,
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
			      &muxes_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode muxes collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(muxes_collection, MUXES_URL,
		true, /* require auth */
		muxes_collection_get_handler, NULL, NULL);

/*** /redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/<mux label> ***/

struct redfish_mux {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	const char *default_route;
	const char *routes[MUX_ROUTES_MAX];
	size_t routes_len;
	bool held_only;
	const char *route;
	const char *active_route;
	const char *owner;
};
/*
 * The optional ones stay last, in this order: mux_get() leaves out Owner
 * while nobody holds the mux, ActiveRoute too before a route is applied,
 * and Route as well before one is chosen.
 */
static const struct json_obj_descr mux_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "DefaultRoute", default_route, JSON_TOK_STRING),
	JSON_OBJ_DESCR_ARRAY_NAMED(struct redfish_mux, "Routes", routes, MUX_ROUTES_MAX, routes_len,
				   JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "HeldOnly", held_only, JSON_TOK_TRUE),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "Route", route, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "ActiveRoute", active_route, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux, "Owner", owner, JSON_TOK_STRING),
};

/* PATCH parses with its own descriptor: Route is the only settable property */
struct redfish_mux_patch {
	const char *route;
};
static const struct json_obj_descr mux_patch_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_mux_patch, "Route", route, JSON_TOK_STRING),
};

/* GET of any member: as the serial interfaces, each has its own handler, which passes its label on */
static int mux_get(struct http_resource_user_data *user_data, const char *label, const char *odata_id)
{
	struct redfish_mux mux = {
		.odata_id = odata_id,
		.odata_type = "#WallaBMC.v1_0_0.Mux",
		.id = label,
		.name = label,
	};
	size_t descr_len = ARRAY_SIZE(mux_descr);
	const struct mux *m = mux_find(label);
	int ret;

	if (!m)
		return HTTP_404_NOT_FOUND;

	mux.default_route = mux_default_route(m);
	mux.routes_len = mux_route_count(m);
	for (size_t i = 0; i < mux.routes_len; i++)
		mux.routes[i] = mux_route_name(m, i);
	mux.held_only = m->held_only;
	mux_status(m, &mux.route, &mux.active_route, &mux.owner);
	if (!mux.owner)
		descr_len--;
	if (!mux.active_route)
		descr_len = MIN(descr_len, ARRAY_SIZE(mux_descr) - 2);
	if (!mux.route)
		descr_len = MIN(descr_len, ARRAY_SIZE(mux_descr) - 3);

	ret = json_obj_encode(mux_descr, descr_len, &mux, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode mux %s: %d", label, ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

/* PATCH of any member */
static int mux_patch(struct http_resource_user_data *user_data, const char *label)
{
	struct redfish_mux_patch payload;
	struct mux *m = mux_find(label);
	char message[96];
	int ret;

	if (!m)
		return HTTP_404_NOT_FOUND;

	memset(&payload, 0, sizeof(payload));
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     mux_patch_descr, ARRAY_SIZE(mux_patch_descr), &payload);
	if (ret < 0)
		return redfish_error(user_data, HTTP_400_BAD_REQUEST, "Base.1.8.MalformedJSON",
				     "The request body is not valid JSON");
	if (!payload.route)
		return redfish_error(user_data, HTTP_400_BAD_REQUEST, "Base.1.8.PropertyMissing",
				     "Route is the property to PATCH");

	ret = mux_route_set(m, payload.route);
	if (ret == -EINVAL) {
		snprintf(message, sizeof(message), "Mux %s has no route %s", label, payload.route);
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.PropertyValueNotInList", message);
	}
	if (ret == -EPERM) {
		snprintf(message, sizeof(message),
			 "Mux %s is routed only by the BMC subsystem that holds it", label);
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.PropertyNotWritable", message);
	}
	if (ret == -EBUSY) {
		/* Told without the lock: the holder may have let go since, and the lines moved */
		const char *owner = mux_owner(m), *active = mux_active_route(m);

		snprintf(message, sizeof(message), "Mux %s is held on %s by %s", label,
			 active ? active : "no route", owner ? owner : "a subsystem");
		return redfish_error(user_data, HTTP_409_CONFLICT, "Base.1.8.ResourceInUse", message);
	}
	if (ret) {
		snprintf(message, sizeof(message), "Mux %s: route %s failed (err=%d)", label,
			 payload.route, ret);
		return redfish_error(user_data, HTTP_500_INTERNAL_SERVER_ERROR,
				     "Base.1.8.GeneralError", message);
	}

	return 0;
}

#define MUX_RESOURCE(node)	UTIL_CAT(mux_resource_, DT_DEP_ORD(node))
#define MUX_GET(node)		UTIL_CAT(mux_get_, DT_DEP_ORD(node))
#define MUX_PATCH(node)		UTIL_CAT(mux_patch_, DT_DEP_ORD(node))

#define MUX_RESOURCE_DEFINE(node)						\
static int MUX_GET(node)(struct http_resource_user_data *user_data)		\
{										\
	return mux_get(user_data, DT_PROP(node, label), MUX_URL(node));		\
}										\
static int MUX_PATCH(node)(struct http_resource_user_data *user_data)		\
{										\
	return mux_patch(user_data, DT_PROP(node, label));			\
}										\
REDFISH_HANDLER(MUX_RESOURCE(node), MUX_URL(node),				\
		true, /* require auth */					\
		MUX_GET(node), MUX_PATCH(node), NULL)

DT_FOREACH_STATUS_OKAY(wallabmc_mux, MUX_RESOURCE_DEFINE)
#endif /* CONFIG_APP_MUXES */

/*** /redfish/v1/Systems ***/
/* GET /redfish/v1/Systems */
static int systems_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection systems_collection = {
		.odata_id = "/redfish/v1/Systems",
		.odata_type = "#ComputerSystemCollection.ComputerSystemCollection",
		.name = "Computer System Collection",
		.members_count = 1,
		.members = {
			{
				.odata_id = "/redfish/v1/Systems/system"
			}
		},
		.members_len = 1
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
				&systems_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode systems collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(systems_collection, "/redfish/v1/Systems",
		true, /* require auth */
		systems_collection_get_handler, NULL, NULL);

/*** /redfish/v1/Systems/system ***/
static char serial_number[] = "12345";

/*
 * PowerState is encoded through JSON_TOK_ENCODED_OBJ so it can be null:
 * Redfish's PowerState enum has no "Unknown" value and DSP0266 says a
 * property whose value the service cannot determine is null. The
 * encoder appends the string raw, hence the quotes.
 */
static const char *power_state_json(void)
{
	int state = host_power_state();

	if (state < 0)
		return "null";

	return state ? "\"On\"" : "\"Off\"";
}

/* System Info: Actions nested object */
struct redfish_system_actions {
	struct redfish_reset_action reset_action;
};

static const struct json_obj_descr system_actions_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_system_actions, "#ComputerSystem.Reset",
				    reset_action, reset_action_descr),
};

/* System Info: ProcessorSummary nested object */
struct redfish_processor_summary {
	const char *odata_type;
	int32_t count;
	const char *model;
};
static const struct json_obj_descr processor_summary_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_processor_summary, "Count",
				  count, JSON_TOK_NUMBER),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_processor_summary, "Model",
				  model, JSON_TOK_STRING),
};

/* System Info: MemorySummary nested object */
#define REDFISH_SYSTEM_CHASSIS_MAX	1
#define REDFISH_SYSTEM_MANAGERS_MAX	1

struct redfish_system_links {
	size_t chassis_len;
	struct redfish_link chassis[REDFISH_SYSTEM_CHASSIS_MAX];
	size_t managed_by_len;
	struct redfish_link managed_by[REDFISH_SYSTEM_MANAGERS_MAX];
};
static const struct json_obj_descr system_links_descr[] = {
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_system_links,
				       "Chassis", chassis,
				       REDFISH_SYSTEM_CHASSIS_MAX, chassis_len,
				       link_descr, ARRAY_SIZE(link_descr)),
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_system_links,
				       "ManagedBy", managed_by,
				       REDFISH_SYSTEM_MANAGERS_MAX, managed_by_len,
				       link_descr, ARRAY_SIZE(link_descr)),
};

struct redfish_memory_summary {
	int32_t total_system_GiB;
};
static const struct json_obj_descr memory_summary_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_memory_summary, "TotalSystemMemoryGiB",
				  total_system_GiB, JSON_TOK_NUMBER),
};

struct redfish_computer_system {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *uuid;
	const char *name;
	const char *system_type;
	const char *manufacturer;
	const char *model;
	const char *serial_number;
	const char *host_name;
	const char *power_restore_policy;
	const char *power_state;
	struct redfish_processor_summary processor_summary;
	struct redfish_memory_summary memory_summary;
	struct redfish_system_actions actions;
	struct redfish_system_links links;
};
static const struct json_obj_descr computer_system_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "@odata.id",
				  odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "@odata.type",
				  odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "Id",
				  id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "UUID",
				  uuid, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "Name",
				  name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "SystemType",
				  system_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "Manufacturer",
				  manufacturer, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "Model",
				  model, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "SerialNumber",
				  serial_number, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "PowerRestorePolicy",
				  power_restore_policy, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "PowerState",
				  power_state, JSON_TOK_ENCODED_OBJ),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_computer_system, "ProcessorSummary",
				    processor_summary, processor_summary_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_computer_system, "MemorySummary",
				    memory_summary, memory_summary_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_computer_system, "Links",
				    links, system_links_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_computer_system, "Actions",
				    actions, system_actions_descr),
};

/*
 * PATCH parses with its own descriptor: PowerRestorePolicy is the only
 * writable property, and json_obj_parse() cannot decode the ENCODED_OBJ
 * PowerState above, so a PATCH that also carries the read-only
 * PowerState string would otherwise get 400. Other properties are
 * skipped, except that the parser rejects any top-level null value, so
 * a body echoing a null PowerState still gets 400, as before.
 */
static const struct json_obj_descr computer_system_patch_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_computer_system, "PowerRestorePolicy",
				  power_restore_policy, JSON_TOK_STRING),
};

/* PATCH /redfish/v1/Systems/system */
static int system_patch_handler(struct http_resource_user_data *user_data)
{
	struct redfish_computer_system payload;
	int ret;

	memset(&payload, 0, sizeof(payload));
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     computer_system_patch_descr,
			     ARRAY_SIZE(computer_system_patch_descr), &payload);
	if (ret < 0) {
		LOG_ERR("System: Bad JSON (err=%d)", ret);
		return HTTP_400_BAD_REQUEST;
	}

	if (payload.power_restore_policy) {
		if (!strcmp(payload.power_restore_policy, "AlwaysOn")) {
			ret = config_host_auto_poweron_set(true);
		} else if (!strcmp(payload.power_restore_policy, "AlwaysOff")) {
			ret = config_host_auto_poweron_set(false);
		} else {
			LOG_ERR("System: Bad power restore value");
			return HTTP_400_BAD_REQUEST;
		}
		if (ret) {
			LOG_ERR("Failed to set host auto-poweron(err=%d)", ret);
			return HTTP_500_INTERNAL_SERVER_ERROR;
		}
	}

	return 0;
}

/* GET /redfish/v1/Systems/system */
static int system_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_computer_system computer_system = {
		.odata_id = "/redfish/v1/Systems/system",
		.odata_type = "#ComputerSystem.v1_22_0.ComputerSystem",
		.id = "system",
		.uuid = "38947555-7742-3448-3784-823347823834",
		.name = CONFIG_REDFISH_SYSTEM_PRODUCT_NAME,
		.system_type = "Physical",
		.manufacturer = CONFIG_REDFISH_SYSTEM_MANUFACTURER,
		.model = CONFIG_REDFISH_SYSTEM_MODEL,
		.serial_number = serial_number,
		.processor_summary = {
			.odata_type = "#ProcessorSummary.v1_4_0.ProcessorSummary",
			.count = CONFIG_REDFISH_SYSTEM_PROCESSOR_COUNT,
			.model = CONFIG_REDFISH_SYSTEM_PROCESSOR_MODEL,
		},
		.memory_summary = {
			.total_system_GiB = CONFIG_REDFISH_SYSTEM_MEMORY_GIB,
		},
		.power_restore_policy = config_host_auto_poweron() ? "AlwaysOn" : "AlwaysOff",
		.power_state = power_state_json(),
		.links = {
			.chassis_len = 1,
			.chassis = {
				{
					.odata_id = "/redfish/v1/Chassis/1"
				},
			},
			.managed_by_len = 1,
			.managed_by = {
				{
					.odata_id = "/redfish/v1/Managers/bmc"
				},
			},
		},
		.actions = {
			.reset_action = {
				.target = "/redfish/v1/Systems/system/Actions/ComputerSystem.Reset",
				.reset_type_values = {
					"On",
					"ForceOff",
					"PowerCycle",
					"ForceRestart",
					"GracefulShutdown",
					"GracefulRestart",
				},
				/* The graceful types only when the host can be asked */
				.reset_type_values_len = host_ctrl_available() ? 6 : 4
			}
		}
	};
	int ret;

	ret = json_obj_encode(computer_system_descr, ARRAY_SIZE(computer_system_descr),
				&computer_system, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode computer system: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(system, "/redfish/v1/Systems/system",
		true, /* require auth */
		system_get_handler, system_patch_handler, NULL);

/* POST /redfish/v1/Systems/system/Actions/ComputerSystem.Reset */
static int system_reset_post_handler(struct http_resource_user_data *user_data)
{
	struct redfish_reset_payload payload;
	int ret;

	memset(&payload, 0, sizeof(payload));
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     reset_descr, ARRAY_SIZE(reset_descr), &payload);
	if (ret < 0 || !payload.reset_type) {
		LOG_ERR("ComputerSystem.Reset: Bad JSON (err=%d)", ret);
		return HTTP_400_BAD_REQUEST;
	}

	LOG_INF("System Reset Action: %s", payload.reset_type);

	if (strcmp(payload.reset_type, "On") == 0) {
		ret = power_set_state(true, false);
	} else if (strcmp(payload.reset_type, "ForceOff") == 0) {
		ret = power_force_off(false);
	} else if (strcmp(payload.reset_type, "PowerCycle") == 0) {
		ret = power_cycle(false);
	} else if (strcmp(payload.reset_type, "ForceRestart") == 0) {
		ret = power_reset(false);
		if (ret == -ENOTSUP) {
			/*
			 * ForceRestart can be implemented as PowerCycle. Redfish
			 * does not specify exactly how all reset types are
			 * implemented.
			 */
			LOG_INF("ForceRestart: no reset support, falling back to PowerCycle");
			ret = power_cycle(false);
		}
	} else if (host_ctrl_available() &&
		   strcmp(payload.reset_type, "GracefulShutdown") == 0) {
		ret = host_ctrl_request_shutdown();
	} else if (host_ctrl_available() &&
		   strcmp(payload.reset_type, "GracefulRestart") == 0) {
		ret = host_ctrl_request_reboot();
	} else {
		LOG_ERR("ComputerSystem.Reset: Bad reset type");
		return HTTP_400_BAD_REQUEST;
	}

	if (ret == -EHOSTDOWN) {
		/* A graceful request needs a running host to act on it */
		LOG_WRN("ComputerSystem.Reset: type %s rejected, host is off",
			payload.reset_type);
		return HTTP_409_CONFLICT;
	}

	if (ret == -EBUSY) {
		/*
		 * Another host power operation is in progress, or a borrower
		 * has host power locked out. The client can retry.
		 */
		LOG_WRN("ComputerSystem.Reset: type %s rejected, host power is busy",
			payload.reset_type);
		return HTTP_503_SERVICE_UNAVAILABLE;
	}

	if (ret < 0) {
		LOG_ERR("ComputerSystem.Reset: type %s operation failed",
				payload.reset_type);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(system_reset, "/redfish/v1/Systems/system/Actions/ComputerSystem.Reset",
		true, /* require auth */
		NULL, NULL, system_reset_post_handler);

/*** /redfish/v1/Chassis ***/
/* GET /redfish/v1/Chassis */
static int chassis_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection chassis_collection = {
		.odata_id = "/redfish/v1/Chassis",
		.odata_type = "#ChassisCollection.ChassisCollection",
		.name = "Chassis Collection",
		.members_count = 1,
		.members = {
			{
				.odata_id = "/redfish/v1/Chassis/1"
			}
		},
		.members_len = 1
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
			      &chassis_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode chassis collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(chassis_collection, "/redfish/v1/Chassis",
		true, /* require auth */
		chassis_collection_get_handler, NULL, NULL);

/*** /redfish/v1/Chassis/1 ***/
#define REDFISH_CHASSIS_COMPUTER_SYSTEMS_MAX	1

struct redfish_chassis_links {
	size_t computer_systems_len;
	struct redfish_link computer_systems[REDFISH_CHASSIS_COMPUTER_SYSTEMS_MAX];
	size_t managed_by_len;
	struct redfish_link managed_by[REDFISH_SYSTEM_MANAGERS_MAX];
};
static const struct json_obj_descr chassis_links_descr[] = {
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_chassis_links,
				       "ComputerSystems", computer_systems,
				       REDFISH_CHASSIS_COMPUTER_SYSTEMS_MAX, computer_systems_len,
				       link_descr, ARRAY_SIZE(link_descr)),
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_chassis_links,
				       "ManagedBy", managed_by,
				       REDFISH_SYSTEM_MANAGERS_MAX, managed_by_len,
				       link_descr, ARRAY_SIZE(link_descr)),
};

struct redfish_chassis {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	const char *chassis_type;
	const char *manufacturer;
	const char *model;
	const char *serial_number;
	const char *power_state;
	struct redfish_link sensors;
	struct redfish_chassis_links links;
};
static const struct json_obj_descr chassis_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "@odata.id",
				  odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "@odata.type",
				  odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "Id",
				  id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "Name",
				  name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "ChassisType",
				  chassis_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "Manufacturer",
				  manufacturer, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "Model",
				  model, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "SerialNumber",
				  serial_number, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_chassis, "PowerState",
				  power_state, JSON_TOK_ENCODED_OBJ),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_chassis, "Sensors",
				    sensors, link_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_chassis, "Links",
				    links, chassis_links_descr),
};

/* GET /redfish/v1/Chassis/1 */
static int chassis_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_chassis chassis = {
		.odata_id = "/redfish/v1/Chassis/1",
		.odata_type = "#Chassis.v1_22_0.Chassis",
		.id = "1",
		.name = "Chassis",
		.chassis_type = "StandAlone",
		.manufacturer = CONFIG_REDFISH_SYSTEM_MANUFACTURER,
		.model = CONFIG_REDFISH_SYSTEM_MODEL,
		.serial_number = serial_number,
		.power_state = power_state_json(),
		.sensors = {
			.odata_id = "/redfish/v1/Chassis/1/Sensors"
		},
		.links = {
			.computer_systems_len = 1,
			.computer_systems = {
				{
					.odata_id = "/redfish/v1/Systems/system"
				},
			},
			.managed_by_len = 1,
			.managed_by = {
				{
					.odata_id = "/redfish/v1/Managers/bmc"
				},
			},
		},
	};
	int ret;

	ret = json_obj_encode(chassis_descr, ARRAY_SIZE(chassis_descr),
			      &chassis, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode chassis: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(chassis, "/redfish/v1/Chassis/1",
		true, /* require auth */
		chassis_get_handler, NULL, NULL);

/*** /redfish/v1/Chassis/1/Sensors ***/

#ifdef CONFIG_APP_SENSORS
#define REDFISH_SENSORS_MEMBERS_MAX	1
#else
#define REDFISH_SENSORS_MEMBERS_MAX	0
#endif

/* GET /redfish/v1/Chassis/1/Sensors */
static int sensors_collection_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection sensors_collection = {
		.odata_id = "/redfish/v1/Chassis/1/Sensors",
		.odata_type = "#SensorCollection.SensorCollection",
		.name = "Chassis Sensor Collection",
		.members_count = REDFISH_SENSORS_MEMBERS_MAX,
#ifdef CONFIG_APP_SENSORS
		.members = {
			{
				.odata_id = "/redfish/v1/Chassis/1/Sensors/TempBmc"
			}
		},
		.members_len = 1,
#else
		.members_len = 0,
#endif
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
			      &sensors_collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode sensors collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(sensors_collection, "/redfish/v1/Chassis/1/Sensors",
		true, /* require auth */
		sensors_collection_get_handler, NULL, NULL);

/*** /redfish/v1/Chassis/1/Sensors/TempBmc ***/

#ifdef CONFIG_APP_SENSORS
struct redfish_sensor {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	int32_t reading;
	const char *reading_type;
	const char *reading_units;
	const char *physical_context;
};
static const struct json_obj_descr sensor_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_sensor, "@odata.id",
				  odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_sensor, "@odata.type",
				  odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_sensor, "Id",
				  id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_sensor, "Name",
				  name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_sensor, "Reading",
				  reading, JSON_TOK_NUMBER),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_sensor, "ReadingType",
				  reading_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_sensor, "ReadingUnits",
				  reading_units, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_sensor, "PhysicalContext",
				  physical_context, JSON_TOK_STRING),
};

/* GET /redfish/v1/Chassis/1/Sensors/TempBmc */
static int sensor_temp_bmc_get_handler(struct http_resource_user_data *user_data)
{
	struct redfish_sensor sensor_temp_bmc = {
		.odata_id = "/redfish/v1/Chassis/1/Sensors/TempBmc",
		.odata_type = "#Sensor.v1_2_0.Sensor",
		.id = "TempBmc",
		.name = "BMC SoC Temperature",
		.reading = 40,
		.reading_type = "Temperature",
		.reading_units = "Cel",
		.physical_context = "Manager",
	};
	struct sensor_value val;
	int ret;

	ret = read_die_temperature(&val);
	if (ret < 0) {
		/* XXX: mark sensor as not okay? */
		sensor_temp_bmc.reading = -1;
	} else {
		/* XXX: how to do decimals without FP */
		sensor_temp_bmc.reading = val.val1;
	}

	ret = json_obj_encode(sensor_descr, ARRAY_SIZE(sensor_descr),
			      &sensor_temp_bmc, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode Sensor TempBmc: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(sensor_temp_bmc, "/redfish/v1/Chassis/1/Sensors/TempBmc",
		true, /* require auth */
		sensor_temp_bmc_get_handler, NULL, NULL);
#endif /* CONFIG_APP_SENSORS */

#if defined(CONFIG_APP_HTTPS_PUBLIC_KEY)
/*** Certificates: /redfish/v1/CertificateService and the HTTPS certificate ***/
#define CERT_SERVICE_URL	"/redfish/v1/CertificateService"
#define HTTPS_CERTS_URL		"/redfish/v1/Managers/bmc/NetworkProtocol/HTTPS/Certificates"
#define HTTPS_CERT_URL		HTTPS_CERTS_URL "/1"

/* CertificateService */
struct redfish_action_target {
	const char *target;
};
static const struct json_obj_descr action_target_descr[] = {
	JSON_OBJ_DESCR_PRIM(struct redfish_action_target, target, JSON_TOK_STRING),
};

struct redfish_cert_service_actions {
	struct redfish_action_target generate_csr;
	struct redfish_action_target replace_certificate;
};
static const struct json_obj_descr cert_service_actions_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_cert_service_actions,
				    "#CertificateService.GenerateCSR",
				    generate_csr, action_target_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_cert_service_actions,
				    "#CertificateService.ReplaceCertificate",
				    replace_certificate, action_target_descr),
};

struct redfish_cert_service {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	struct redfish_cert_service_actions actions;
	struct redfish_link certificate_locations;
};
static const struct json_obj_descr cert_service_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_service, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_service, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_service, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_service, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_cert_service, "Actions", actions,
				    cert_service_actions_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_cert_service, "CertificateLocations",
				    certificate_locations, link_descr),
};

/* GET /redfish/v1/CertificateService */
static int cert_service_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_cert_service cert_service = {
		.odata_id = CERT_SERVICE_URL,
		.odata_type = "#CertificateService.v1_0_4.CertificateService",
		.id = "CertificateService",
		.name = "Certificate Service",
		.actions = {
			.generate_csr = {
				.target = CERT_SERVICE_URL "/Actions/CertificateService.GenerateCSR",
			},
			.replace_certificate = {
				.target = CERT_SERVICE_URL "/Actions/CertificateService.ReplaceCertificate",
			},
		},
		.certificate_locations = {
			.odata_id = CERT_SERVICE_URL "/CertificateLocations",
		},
	};
	int ret;

	ret = json_obj_encode(cert_service_descr, ARRAY_SIZE(cert_service_descr),
			      &cert_service, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode certificate service: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(cert_service, CERT_SERVICE_URL,
		true, /* require auth */
		cert_service_get_handler, NULL, NULL);

/* CertificateLocations */
struct redfish_cert_locations_links {
	struct redfish_member certificates[1];
	size_t certificates_len;
	int32_t certificates_count;
};
static const struct json_obj_descr cert_locations_links_descr[] = {
	JSON_OBJ_DESCR_OBJ_ARRAY_NAMED(struct redfish_cert_locations_links, "Certificates",
				       certificates, 1, certificates_len,
				       member_descr, ARRAY_SIZE(member_descr)),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_locations_links, "Certificates@odata.count",
				  certificates_count, JSON_TOK_NUMBER),
};

struct redfish_cert_locations {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	struct redfish_cert_locations_links links;
};
static const struct json_obj_descr cert_locations_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_locations, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_locations, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_locations, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_locations, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_cert_locations, "Links", links,
				    cert_locations_links_descr),
};

/* GET /redfish/v1/CertificateService/CertificateLocations */
static int cert_locations_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_cert_locations cert_locations = {
		.odata_id = CERT_SERVICE_URL "/CertificateLocations",
		.odata_type = "#CertificateLocations.v1_0_2.CertificateLocations",
		.id = "CertificateLocations",
		.name = "Certificate Locations",
		.links = {
			.certificates = { { .odata_id = HTTPS_CERT_URL } },
			.certificates_len = 1,
			.certificates_count = 1,
		},
	};
	int ret;

	ret = json_obj_encode(cert_locations_descr, ARRAY_SIZE(cert_locations_descr),
			      &cert_locations, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode certificate locations: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(cert_locations, CERT_SERVICE_URL "/CertificateLocations",
		true, /* require auth */
		cert_locations_get_handler, NULL, NULL);

/* GET /redfish/v1/Managers/bmc/NetworkProtocol/HTTPS/Certificates */
static int https_certs_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_collection collection = {
		.odata_id = HTTPS_CERTS_URL,
		.odata_type = "#CertificateCollection.CertificateCollection",
		.name = "HTTPS Certificate Collection",
		.members_count = 1,
		.members = { { .odata_id = HTTPS_CERT_URL } },
		.members_len = 1,
	};
	int ret;

	ret = json_obj_encode(collection_descr, ARRAY_SIZE(collection_descr),
			      &collection, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode HTTPS certificate collection: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(https_certs, HTTPS_CERTS_URL,
		true, /* require auth */
		https_certs_get_handler, NULL, NULL);

/* Certificate */
struct redfish_cert_dn {
	const char *cn;
	const char *o;
	const char *ou;
	const char *l;
	const char *st;
	const char *c;
	const char *email;
};
static const struct json_obj_descr cert_dn_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_dn, "CommonName", cn, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_dn, "Organization", o, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_dn, "OrganizationalUnit", ou, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_dn, "City", l, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_dn, "State", st, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_dn, "Country", c, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert_dn, "Email", email, JSON_TOK_STRING),
};

struct redfish_cert {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	const char *certificate_string;
	const char *certificate_type;
	struct redfish_cert_dn subject;
	struct redfish_cert_dn issuer;
	const char *valid_not_before;
	const char *valid_not_after;
	const char *key_usage[4];
	size_t key_usage_len;
	const char *fingerprint;
	const char *fingerprint_hash_algorithm;
	const char *serial_number;
};

/* Subject and Issuer are filled in by cert_get_handler() */
#define CERT_DESCR_SUBJECT	6
#define CERT_DESCR_ISSUER	7
static const struct json_obj_descr cert_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "CertificateString",
				  certificate_string, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "CertificateType",
				  certificate_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_cert, "Subject", subject, cert_dn_descr),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_cert, "Issuer", issuer, cert_dn_descr),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "ValidNotBefore",
				  valid_not_before, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "ValidNotAfter",
				  valid_not_after, JSON_TOK_STRING),
	JSON_OBJ_DESCR_ARRAY_NAMED(struct redfish_cert, "KeyUsage", key_usage, 4,
				   key_usage_len, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "Fingerprint", fingerprint, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "FingerprintHashAlgorithm",
				  fingerprint_hash_algorithm, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_cert, "SerialNumber",
				  serial_number, JSON_TOK_STRING),
};

/*
 * Only the attributes that are present are included, so make descriptors
 * for those. dn_descr must have room for ARRAY_SIZE(cert_dn_descr).
 */
static size_t cert_dn_fill(const struct https_cert_dn *dn, struct redfish_cert_dn *out,
			   struct json_obj_descr *dn_descr)
{
	const char *values[] = { dn->cn, dn->o, dn->ou, dn->l, dn->st, dn->c, dn->email };
	const char **fields = (const char **)out;
	size_t n = 0;

	BUILD_ASSERT(ARRAY_SIZE(values) == ARRAY_SIZE(cert_dn_descr));
	BUILD_ASSERT(sizeof(struct redfish_cert_dn) == sizeof(values));

	for (size_t i = 0; i < ARRAY_SIZE(values); i++) {
		fields[i] = values[i];
		if (values[i][0])
			dn_descr[n++] = cert_dn_descr[i];
	}

	return n;
}

/* The Certificate resource, and the descriptors to encode it */
struct cert_resource {
	struct redfish_cert cert;
	struct json_obj_descr descr[ARRAY_SIZE(cert_descr)];
	struct json_obj_descr subject_descr[ARRAY_SIZE(cert_dn_descr)];
	struct json_obj_descr issuer_descr[ARRAY_SIZE(cert_dn_descr)];
};

static void cert_resource_fill(struct cert_resource *r, const struct https_cert_details *d,
			       const char *pem)
{
	struct redfish_cert *cert = &r->cert;

	*cert = (struct redfish_cert) {
		.odata_id = HTTPS_CERT_URL,
		.odata_type = "#Certificate.v1_8_0.Certificate",
		.id = "1",
		.name = "HTTPS Certificate",
		.certificate_string = pem,
		.certificate_type = "PEM",
		.valid_not_before = d->not_before,
		.valid_not_after = d->not_after,
		.fingerprint = d->fingerprint,
		.fingerprint_hash_algorithm = "TPM_ALG_SHA256",
		.serial_number = d->serial,
	};

	if (d->digital_signature)
		cert->key_usage[cert->key_usage_len++] = "DigitalSignature";
	if (d->key_agreement)
		cert->key_usage[cert->key_usage_len++] = "KeyAgreement";
	if (d->server_auth)
		cert->key_usage[cert->key_usage_len++] = "ServerAuthentication";
	if (d->client_auth)
		cert->key_usage[cert->key_usage_len++] = "ClientAuthentication";

	memcpy(r->descr, cert_descr, sizeof(r->descr));
	r->descr[CERT_DESCR_SUBJECT].object.sub_descr = r->subject_descr;
	r->descr[CERT_DESCR_SUBJECT].object.sub_descr_len =
		cert_dn_fill(&d->subject, &cert->subject, r->subject_descr);
	r->descr[CERT_DESCR_ISSUER].object.sub_descr = r->issuer_descr;
	r->descr[CERT_DESCR_ISSUER].object.sub_descr_len =
		cert_dn_fill(&d->issuer, &cert->issuer, r->issuer_descr);
}

/*
 * Check the Certificate resource for a certificate that's being installed
 * fits in its buffer. The PEM isn't needed, only its length, plus one for
 * each line break, which is escaped in JSON.
 */
static int cert_resource_check(const struct https_cert_details *d, size_t der_len)
{
	struct cert_resource *r;
	ssize_t len;

	r = k_heap_alloc(&heap_data_buffer, sizeof(*r), K_NO_WAIT);
	if (!r)
		return -ENOMEM;

	cert_resource_fill(r, d, "");
	len = json_calc_encoded_len(r->descr, ARRAY_SIZE(r->descr), &r->cert);
	k_heap_free(&heap_data_buffer, r);
	if (len < 0)
		return len;

	len += HTTPS_CERT_PEM_LEN(der_len) + HTTPS_CERT_PEM_LINES(der_len);
	if (len > USER_DATA_BUFFER_CERT_GET_SIZE) {
		LOG_WRN("Certificate resource would be %zd bytes, at most %d", len,
			USER_DATA_BUFFER_CERT_GET_SIZE);
		return -E2BIG;
	}

	return 0;
}

/* GET /redfish/v1/Managers/bmc/NetworkProtocol/HTTPS/Certificates/1 */
static int cert_get_handler(struct http_resource_user_data *user_data)
{
	/*
	 * Too large for the stack, and only needed while the handler runs, so
	 * from the same heap as the response.
	 */
	struct {
		struct https_cert_details details;
		char pem[HTTPS_CERT_PEM_SIZE(HTTPS_CERT_LEAF_DER_MAX)];
		struct cert_resource r;
	} *s;
	int ret;

	s = k_heap_alloc(&heap_data_buffer, sizeof(*s), K_NO_WAIT);
	if (!s) {
		LOG_ERR("No memory for the HTTPS certificate");
		return HTTP_503_SERVICE_UNAVAILABLE;
	}

	ret = https_cert_get(&s->details, s->pem, sizeof(s->pem));
	if (ret) {
		ret = ret == -ENOENT ? HTTP_404_NOT_FOUND : HTTP_500_INTERNAL_SERVER_ERROR;
		goto out;
	}

	cert_resource_fill(&s->r, &s->details, s->pem);
	ret = json_obj_encode(s->r.descr, ARRAY_SIZE(s->r.descr), &s->r.cert,
			      user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode HTTPS certificate: %d", ret);
		ret = HTTP_500_INTERNAL_SERVER_ERROR;
	} else {
		ret = 0;
	}

out:
	k_heap_free(&heap_data_buffer, s);
	return ret;
}

/*
 * DELETE /redfish/v1/Managers/bmc/NetworkProtocol/HTTPS/Certificates/1
 *
 * There must always be a certificate, so replace it with a new self-signed
 * one for the same key, like HPE iLO does.
 */
static int cert_delete_handler(struct http_resource_user_data *user_data)
{
	int ret;

	ret = https_cert_self_signed();
	if (ret)
		return redfish_error(user_data, HTTP_500_INTERNAL_SERVER_ERROR,
				     "Base.1.8.GeneralError",
				     "Could not issue and save a self-signed certificate");

	return 0;
}

REDFISH_HANDLER_SIZED(https_cert, HTTPS_CERT_URL,
		      true, /* require auth */
		      cert_get_handler, NULL, NULL, cert_delete_handler,
		      USER_DATA_BUFFER_CERT_GET_SIZE, USER_DATA_BUFFER_POST_SIZE);

/* GenerateCSR */
#define CSR_ALT_NAMES_MAX	8

struct redfish_generate_csr {
	struct redfish_link certificate_collection;
	const char *cn;
	const char *o;
	const char *ou;
	const char *l;
	const char *st;
	const char *c;
	const char *email;
	const char *alt_names[CSR_ALT_NAMES_MAX];
	size_t alt_names_len;
	const char *key_pair_algorithm;
	const char *key_curve_id;
	int32_t key_bit_length;
};
static const struct json_obj_descr generate_csr_descr[] = {
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_generate_csr, "CertificateCollection",
				    certificate_collection, link_descr),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "CommonName", cn, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "Organization", o, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "OrganizationalUnit", ou,
				  JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "City", l, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "State", st, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "Country", c, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "Email", email, JSON_TOK_STRING),
	JSON_OBJ_DESCR_ARRAY_NAMED(struct redfish_generate_csr, "AlternativeNames", alt_names,
				   CSR_ALT_NAMES_MAX, alt_names_len, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "KeyPairAlgorithm",
				  key_pair_algorithm, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "KeyCurveId",
				  key_curve_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr, "KeyBitLength",
				  key_bit_length, JSON_TOK_NUMBER),
};

struct redfish_generate_csr_response {
	const char *csr_string;
	struct redfish_link certificate_collection;
};
static const struct json_obj_descr generate_csr_response_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_generate_csr_response, "CSRString",
				  csr_string, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_generate_csr_response,
				    "CertificateCollection", certificate_collection, link_descr),
};

static bool str_in(const char *s, const char *const *list, size_t n)
{
	for (size_t i = 0; i < n; i++) {
		if (!strcasecmp(s, list[i]))
			return true;
	}
	return false;
}

/*
 * Undo the escapes in a JSON string in place, json_obj_parse() leaves them.
 * The parser has checked they're valid. \uXXXX isn't supported, a client
 * can send UTF-8 instead, so returns -EINVAL for it.
 */
static int json_unescape(char *s)
{
	char *w = s;

	if (!s)
		return 0;

	for (; *s; s++) {
		if (*s != '\\') {
			*w++ = *s;
			continue;
		}

		switch (*++s) {
		case 'b': *w++ = '\b'; break;
		case 'f': *w++ = '\f'; break;
		case 'n': *w++ = '\n'; break;
		case 'r': *w++ = '\r'; break;
		case 't': *w++ = '\t'; break;
		case '"':
		case '\\':
		case '/':
			*w++ = *s;
			break;
		default:
			return -EINVAL;
		}
	}
	*w = '\0';

	return 0;
}

/* json_unescape() each of the n strings *strs[i] */
static int json_unescape_strs(const char **const strs[], size_t n)
{
	for (size_t i = 0; i < n; i++) {
		if (json_unescape((char *)*strs[i]))
			return -EINVAL;
	}

	return 0;
}

#define JSON_UNICODE_ESCAPE_ERROR \
	"Unicode escapes (\\uXXXX) in strings are not supported, send UTF-8 instead"

/* POST /redfish/v1/CertificateService/Actions/CertificateService.GenerateCSR */
static int generate_csr_post_handler(struct http_resource_user_data *user_data)
{
	static const char *const algorithms[] = { "TPM_ALG_ECDSA", "EC", "ECDSA" };
	static const char *const curves[] = { "TPM_ECC_NIST_P256", "prime256v1", "secp256r1",
					      "P-256" };
	/* The CSR as PEM, from the same heap as the request while it's made */
	const size_t csr_size = 1536;
	char *csr;
	struct redfish_generate_csr payload;
	struct redfish_generate_csr_response response = {
		.certificate_collection = { .odata_id = HTTPS_CERTS_URL },
	};
	const char **const strs[] = {
		&payload.certificate_collection.odata_id, &payload.cn, &payload.o, &payload.ou,
		&payload.l, &payload.st, &payload.c, &payload.email, &payload.key_pair_algorithm,
		&payload.key_curve_id,
	};
	struct https_cert_csr_params params;
	const char *err;
	int ret;

	memset(&payload, 0, sizeof(payload));
	payload.key_bit_length = -1;
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len, generate_csr_descr,
			     ARRAY_SIZE(generate_csr_descr), &payload);
	if (ret < 0)
		return redfish_error(user_data, HTTP_400_BAD_REQUEST, "Base.1.8.MalformedJSON",
				     "The request body is not valid JSON");

	ret = json_unescape_strs(strs, ARRAY_SIZE(strs));
	for (size_t i = 0; !ret && i < payload.alt_names_len; i++)
		ret = json_unescape((char *)payload.alt_names[i]);
	if (ret)
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.ActionParameterValueError",
				     JSON_UNICODE_ESCAPE_ERROR);

	if (!payload.certificate_collection.odata_id ||
	    strcmp(payload.certificate_collection.odata_id, HTTPS_CERTS_URL))
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.ActionParameterValueError",
				     "CertificateCollection must be " HTTPS_CERTS_URL);

	/* Only the existing P-256 key can be used */
	if ((payload.key_pair_algorithm &&
	     !str_in(payload.key_pair_algorithm, algorithms, ARRAY_SIZE(algorithms))) ||
	    (payload.key_curve_id &&
	     !str_in(payload.key_curve_id, curves, ARRAY_SIZE(curves))) ||
	    (payload.key_bit_length != -1 && payload.key_bit_length != 256))
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.ActionParameterValueError",
				     "Only ECDSA P-256 keys are supported: KeyPairAlgorithm "
				     "TPM_ALG_ECDSA, KeyCurveId TPM_ECC_NIST_P256, "
				     "KeyBitLength 256");

	params = (struct https_cert_csr_params) {
		.cn = payload.cn,
		.o = payload.o,
		.ou = payload.ou,
		.l = payload.l,
		.st = payload.st,
		.c = payload.c,
		.email = payload.email,
		.alt_names = payload.alt_names,
		.alt_count = payload.alt_names_len,
	};

	csr = k_heap_alloc(&heap_data_buffer, csr_size, K_NO_WAIT);
	if (!csr) {
		LOG_ERR("No memory for the CSR");
		return HTTP_503_SERVICE_UNAVAILABLE;
	}

	ret = https_cert_csr_generate(&params, csr, csr_size, &err);
	if (ret) {
		ret = redfish_error(user_data, ret == -EINVAL || ret == -E2BIG ?
				    HTTP_400_BAD_REQUEST : HTTP_500_INTERNAL_SERVER_ERROR,
				    ret == -EINVAL || ret == -E2BIG ?
				    "Base.1.8.ActionParameterValueError" :
				    "Base.1.8.GeneralError", err);
		goto out;
	}

	/* The request isn't needed any more, write the response over it */
	response.csr_string = csr;
	user_data->data_len = 0;
	ret = json_obj_encode(generate_csr_response_descr,
			      ARRAY_SIZE(generate_csr_response_descr),
			      &response, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode GenerateCSR response: %d", ret);
		ret = HTTP_500_INTERNAL_SERVER_ERROR;
		goto out;
	}

	user_data->respond = true;
	ret = 0;
out:
	k_heap_free(&heap_data_buffer, csr);
	return ret;
}

REDFISH_HANDLER_SIZED(generate_csr,
		      CERT_SERVICE_URL "/Actions/CertificateService.GenerateCSR",
		      true, /* require auth */
		      NULL, NULL, generate_csr_post_handler, NULL,
		      USER_DATA_BUFFER_GET_SIZE, 2048);

/* ReplaceCertificate */
struct redfish_replace_certificate {
	const char *certificate_string;
	const char *certificate_type;
	struct redfish_link certificate_uri;
};
static const struct json_obj_descr replace_certificate_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_replace_certificate, "CertificateString",
				  certificate_string, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_replace_certificate, "CertificateType",
				  certificate_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_OBJECT_NAMED(struct redfish_replace_certificate, "CertificateUri",
				    certificate_uri, link_descr),
};

/* POST /redfish/v1/CertificateService/Actions/CertificateService.ReplaceCertificate */
static int replace_certificate_post_handler(struct http_resource_user_data *user_data)
{
	struct redfish_replace_certificate payload;
	const char **const strs[] = {
		&payload.certificate_string, &payload.certificate_type,
		&payload.certificate_uri.odata_id,
	};
	const char *err;
	int ret;

	memset(&payload, 0, sizeof(payload));
	ret = json_obj_parse(user_data->data_buffer, user_data->data_len,
			     replace_certificate_descr, ARRAY_SIZE(replace_certificate_descr),
			     &payload);
	if (ret < 0)
		return redfish_error(user_data, HTTP_400_BAD_REQUEST, "Base.1.8.MalformedJSON",
				     "The request body is not valid JSON");

	if (json_unescape_strs(strs, ARRAY_SIZE(strs)))
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.ActionParameterValueError",
				     JSON_UNICODE_ESCAPE_ERROR);

	if (!payload.certificate_uri.odata_id ||
	    strcmp(payload.certificate_uri.odata_id, HTTPS_CERT_URL))
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.ActionParameterValueError",
				     "CertificateUri must be " HTTPS_CERT_URL);

	if (payload.certificate_type && strcmp(payload.certificate_type, "PEM"))
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.ActionParameterValueError",
				     "CertificateType must be PEM");

	if (!payload.certificate_string)
		return redfish_error(user_data, HTTP_400_BAD_REQUEST,
				     "Base.1.8.ActionParameterMissing",
				     "CertificateString is required");

	ret = https_cert_install((char *)payload.certificate_string, cert_resource_check, &err);
	if (ret)
		return redfish_error(user_data, ret == -EINVAL || ret == -E2BIG ?
				     HTTP_400_BAD_REQUEST : HTTP_500_INTERNAL_SERVER_ERROR,
				     ret == -EINVAL || ret == -E2BIG ?
				     "Base.1.8.ActionParameterValueError" : "Base.1.8.GeneralError",
				     err);

	return 0;
}

REDFISH_HANDLER_SIZED(replace_certificate,
		      CERT_SERVICE_URL "/Actions/CertificateService.ReplaceCertificate",
		      true, /* require auth */
		      NULL, NULL, replace_certificate_post_handler, NULL,
		      USER_DATA_BUFFER_GET_SIZE, USER_DATA_BUFFER_CERT_POST_SIZE);
#endif /* CONFIG_APP_HTTPS_PUBLIC_KEY */

#ifdef CONFIG_APP_MCUBOOT_UPDATE
/*** /redfish/v1/UpdateService ***/

/*
 * Firmware images are pushed with a POST of the raw image to HttpPushUri.
 * HttpPushUri is deprecated from UpdateService v1_15_0 in favour of
 * MultipartHttpPushUri, so the resource claims v1_14_2, the last version
 * where it is not. Moving to the multipart push later means adding
 * MultipartHttpPushUri (present since v1_6_0) at another URI, then
 * raising the version.
 *
 * The push only stores the image for MCUboot to install at the next reset,
 * hence "upload". OpenBMC's /redfish/v1/UpdateService/update also applies
 * the update and reboots, and answers with a task, so that name is avoided.
 *
 * HttpPushUriOptions can describe some properties of a firmware update, such
 * as Immediate or OnReset, however this property is also used as a stateful
 * option and lock for clients (part of the reason HttpPushUri is deprecated)
 * so probably better not to add this property at all.
 */
#define UPDATE_SERVICE_PUSH_URI "/redfish/v1/UpdateService/upload"

struct redfish_update_service {
	const char *odata_id;
	const char *odata_type;
	const char *id;
	const char *name;
	const char *http_push_uri;
};
static const struct json_obj_descr update_service_descr[] = {
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_update_service, "@odata.id", odata_id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_update_service, "@odata.type", odata_type, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_update_service, "Id", id, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_update_service, "Name", name, JSON_TOK_STRING),
	JSON_OBJ_DESCR_PRIM_NAMED(struct redfish_update_service, "HttpPushUri", http_push_uri, JSON_TOK_STRING),
};

/* GET /redfish/v1/UpdateService */
static int update_service_get_handler(struct http_resource_user_data *user_data)
{
	const struct redfish_update_service update_service = {
		.odata_id = "/redfish/v1/UpdateService",
		.odata_type = "#UpdateService.v1_14_2.UpdateService",
		.id = "UpdateService",
		.name = "Update Service",
		.http_push_uri = UPDATE_SERVICE_PUSH_URI,
	};
	int ret;

	ret = json_obj_encode(update_service_descr, ARRAY_SIZE(update_service_descr),
			      &update_service, user_data_json_append, user_data);
	if (ret < 0) {
		LOG_ERR("Failed to encode update service: %d", ret);
		return HTTP_500_INTERNAL_SERVER_ERROR;
	}

	return 0;
}

REDFISH_HANDLER(update_service, "/redfish/v1/UpdateService",
		true, /* require auth */
		update_service_get_handler, NULL, NULL);

/*** UpdateService HttpPushUri ***/

/* POST UPDATE_SERVICE_PUSH_URI */
static int update_service_upload_post_handler(struct http_client_ctx *client,
			   enum http_transaction_status status,
			   const struct http_request_ctx *request_ctx,
			   struct http_response_ctx *response_ctx,
			   void *user_data)
{
	/*
	 * The image is uploaded in one request, or in pieces, each a request
	 * with a Content-Range, see get_content_range(). The upload state
	 * lives across the requests of an upload in pieces, which must arrive
	 * in order. A new upload, a request without a Content-Range or with
	 * one starting at 0, abandons any upload in pieces that's under way.
	 */
	static struct flash_img_context flash_ctx;
	static size_t content_length;	/* The whole image */
	static size_t received;		/* Of the whole image */
	static size_t header_read;
	static struct image_header hdr;
	static bool upload_started;	/* An image is being received */
	static bool in_pieces;
	static bool in_request;		/* This request's headers were accepted */
	static bool upload_failed;	/* Discard the rest of this request */
	static bool upload_header_valid;
	int ret;

	if (status == HTTP_SERVER_TRANSACTION_ABORTED ||
	    status == HTTP_SERVER_TRANSACTION_COMPLETE) {
		if (in_request && status == HTTP_SERVER_TRANSACTION_ABORTED) {
			LOG_ERR("Firmware upload error: aborted");
			upload_started = false;
		}
		in_request = false;
		upload_failed = false;
		return 0;
	}

	/* Discard remaining stream */
	if (upload_failed)
		goto failed;

	if (!in_request) {
		uint64_t request_length, first = 0, last = 0, total = 0;
		bool piece;

		if (validate_and_set_headers(client, response_ctx, BIT(HTTP_POST)) < 0) {
			LOG_ERR("Unsupported HTTP method");
			upload_failed = true;
			return 0;
		}
		if (validate_auth(client) < 0) {
			LOG_ERR("Failed to authenticate");
			set_unauth_response(client, response_ctx);
			upload_failed = true;
			return 0;
		}
		in_request = true;

		request_length = get_content_length(client);
		if (request_length == 0) {
			LOG_ERR("Firmware upload error: no content-length provided");
			response_ctx->status = HTTP_411_LENGTH_REQUIRED;
			goto failed;
		}

		ret = get_content_range(client, &first, &last, &total);
		if (ret == -EINVAL) {
			LOG_ERR("Firmware upload error: bad content-range");
			response_ctx->status = HTTP_416_RANGE_NOT_SATISFIABLE;
			goto failed;
		}
		piece = (ret == 0);
		if (piece && request_length != last - first + 1) {
			LOG_ERR("Firmware upload error: content-range doesn't match the content-length");
			response_ctx->status = HTTP_400_BAD_REQUEST;
			goto failed;
		}

		if (piece && first != 0) {
			/* The next piece of an upload that's under way */
			if (!upload_started || !in_pieces || total != content_length ||
			    first != received) {
				LOG_ERR("Firmware upload error: piece at %llu of %llu out of order, %zu of %zu received",
					first, total, received, content_length);
				response_ctx->status = HTTP_409_CONFLICT;
				goto failed;
			}
		} else {
			if (upload_started)
				LOG_WRN("Firmware upload abandoned at %zu of %zu bytes",
					received, content_length);
			/* Clamped: 4 GiB or more is turned down below */
			content_length = MIN(piece ? total : request_length, SIZE_MAX);

			ret = flash_img_init(&flash_ctx);
			if (ret) {
				LOG_ERR("Firmware upload error: flash_img_init failed (err=%d)", ret);
				response_ctx->status = HTTP_500_INTERNAL_SERVER_ERROR;
				goto failed;
			}
			if (content_length > flash_ctx.flash_area->fa_size) {
				LOG_ERR("Firmware upload of %zu bytes is larger than the %zu byte update slot",
					content_length, flash_ctx.flash_area->fa_size);
				response_ctx->status = HTTP_413_PAYLOAD_TOO_LARGE;
				goto failed;
			}

			LOG_INF("Firmware upload of %zu bytes starting%s", content_length,
				piece ? " in pieces" : "");
			upload_started = true;
			in_pieces = piece;
			upload_header_valid = false;
			header_read = 0;
			received = 0;
		}
	}

	received += request_ctx->data_len;

	/*
	 * Accumulate requests until the image_header is filled, then write
	 * that to flash plus any residual data from the request. Subsequent
	 * requests go directly to flash.
	 */
	if (!upload_header_valid) {
		size_t to_read = request_ctx->data_len;
		if (to_read > sizeof(hdr) - header_read)
			to_read = sizeof(hdr) - header_read;

		memcpy((uint8_t *)&hdr + header_read, request_ctx->data, to_read);

		header_read += to_read;

		if (header_read < sizeof(hdr)) {
			if (status != HTTP_SERVER_REQUEST_DATA_FINAL)
				return 0;
			if (in_pieces && received < content_length) {
				/* A piece shorter than the header, the next is expected */
				response_ctx->status = HTTP_204_NO_CONTENT;
				response_ctx->final_chunk = true;
				return 0;
			}
			LOG_ERR("Firmware upload image header is invalid, failing");
			response_ctx->status = HTTP_400_BAD_REQUEST;
			goto failed;
		}

		if (hdr.ih_magic != IMAGE_MAGIC ||
		    hdr.ih_hdr_size < sizeof(hdr) ||
		    hdr.ih_img_size == 0 ||
		    hdr.ih_hdr_size > content_length ||
		    hdr.ih_img_size > content_length - hdr.ih_hdr_size) {
			LOG_ERR("Firmware upload image header is invalid, failing");
			response_ctx->status = HTTP_400_BAD_REQUEST;
			goto failed;
		}

		LOG_INF("Firmware upload found valid image header");
		upload_header_valid = true;

		ret = flash_img_buffered_write(&flash_ctx, (uint8_t *)&hdr, sizeof(hdr), false);
		if (ret) {
			LOG_ERR("Firmware upload error: flash_img_buffered_write failed (err=%d)", ret);
			response_ctx->status = HTTP_500_INTERNAL_SERVER_ERROR;
			goto failed;
		}
		/* Write any data remaining after the header */
		ret = flash_img_buffered_write(&flash_ctx, request_ctx->data + to_read, request_ctx->data_len - to_read, false);
		if (ret) {
			LOG_ERR("Firmware upload error: flash_img_buffered_write failed (err=%d)", ret);
			response_ctx->status = HTTP_500_INTERNAL_SERVER_ERROR;
			goto failed;
		}
	} else {
		ret = flash_img_buffered_write(&flash_ctx, request_ctx->data, request_ctx->data_len, false);
		if (ret) {
			LOG_ERR("Firmware upload error: flash_img_buffered_write failed (err=%d)", ret);
			response_ctx->status = HTTP_500_INTERNAL_SERVER_ERROR;
			goto failed;
		}
	}

	if (status == HTTP_SERVER_REQUEST_DATA_FINAL) {
		size_t written;

		if (in_pieces && received < content_length) {
			/* This piece is done, the next is expected */
			response_ctx->status = HTTP_204_NO_CONTENT;
			response_ctx->final_chunk = true;
			return 0;
		}

		ret = flash_img_buffered_write(&flash_ctx, NULL, 0, true);
		if (ret) {
			LOG_ERR("Firmware upload error: flash_img_buffered_write flush failed (err=%d)", ret);
			response_ctx->status = HTTP_500_INTERNAL_SERVER_ERROR;
			goto failed;
		}

		written = flash_img_bytes_written(&flash_ctx);
		if (written != content_length) {
			LOG_ERR("Firmware upload received %zu bytes, aborting", written);
			response_ctx->status = HTTP_400_BAD_REQUEST;
			goto failed;
		}

		LOG_INF("Firmware upload done %zu bytes, requesting boot upgrade", written);
		ret = boot_request_upgrade(BOOT_UPGRADE_PERMANENT);
		if (ret) {
			LOG_ERR("Firmware upload error: boot_request_upgrade failed (err=%d)", ret);
			response_ctx->status = HTTP_500_INTERNAL_SERVER_ERROR;
			goto failed;
		}

		response_ctx->status = HTTP_204_NO_CONTENT; /* 204 is success */
		response_ctx->final_chunk = true;
		upload_started = false;
	}

	return 0;

failed:
	/* A request that wasn't accepted doesn't abandon an upload in pieces */
	if (in_request)
		upload_started = false;
	upload_failed = true;
	response_ctx->final_chunk = true;
	return 0;
}

REDFISH_HANDLER_RAW(update_service_upload, UPDATE_SERVICE_PUSH_URI,
		BIT(HTTP_POST), NULL,
		update_service_upload_post_handler);

#endif /* CONFIG_APP_MCUBOOT_UPDATE */

/*** /redfish/v1/$metadata ***/
static const uint8_t redfish_metadata_xml_gz[] = {
#include "redfish_metadata.xml.gz.inc"
};

static struct http_resource_detail_static redfish_metadata_xml_gz_resource_detail = {
	.common = {
			.type = HTTP_RESOURCE_TYPE_STATIC,
			.bitmask_of_supported_http_methods = BIT(HTTP_GET),
			.content_encoding = "gzip",
			.content_type = "application/xml",
		},
	.static_data = redfish_metadata_xml_gz,
	.static_data_len = sizeof(redfish_metadata_xml_gz),
};

ALL_HTTP_RESOURCE_DEFINE(redfish_metadata_xml_gz_resource, "/redfish/v1/$metadata",
			 &redfish_metadata_xml_gz_resource_detail);
