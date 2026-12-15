/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */
#define LOG_LEVEL CONFIG_LOG_DEFAULT_LEVEL
#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_config, LOG_LEVEL_INF);

#include <zephyr/shell/shell.h>
#include <stdlib.h>
#include <ctype.h>
#include <zephyr/sys/util.h>
#include <zephyr/kernel.h>

#include <zephyr/net/hostname.h>
#include <zephyr/posix/arpa/inet.h> /* inet_ntop */

#include "config.h"
#include "console_logger.h"
#include "main.h"
#include "muxes.h"
#include "net.h"
#include "wifi.h"
#include "ntp.h"
#include "fs.h"
#include "https_cert.h"

#define MAX_HOSTNAME_LEN CONFIG_NET_HOSTNAME_MAX_LEN

#define MAX_PW_LEN 20

#define MAX_NTP_SERVER_LEN 40

/* 802.11 caps SSID at 32 bytes; WPA-PSK passphrase is 8..63 chars. */
#define MAX_WIFI_SSID_LEN 32
#define MAX_WIFI_PASSWORD_LEN 63

/* Incrementing this allows a flag-day upgrade, but avoid doing it. */
#define CFG_CURRENT_VERSION 3

enum config_id {
	CFG_VERSION = 1,			/* uint8_t */
	CFG_BMC_ADMIN_PASSWORD = 2,		/* C string */
	CFG_BMC_HOSTNAME = 3,			/* C string */
	CFG_BMC_DEFAULT_IP4 = 4,		/* uint32_t */
	CFG_BMC_DEFAULT_IP4_NM = 5,		/* uint32_t */
	CFG_BMC_DEFAULT_IP4_GW = 6,		/* uint32_t */
	CFG_BMC_USE_DHCP4 = 7,			/* uint8_t */
	CFG_BMC_USE_NTP = 8,			/* uint8_t */
	CFG_BMC_NTP_SERVER = 9,			/* C string */
	CFG_HOST_AUTO_POWERON = 10,		/* uint8_t */
	CFG_BMC_WIFI_ENABLE = 11,		/* uint8_t */
	CFG_BMC_WIFI_SSID = 12,			/* C string */
	CFG_BMC_WIFI_PASSWORD = 13,		/* C string */
	CFG_HTTPS_KEY = 14,			/* blob: private key, SEC1 DER */
	CFG_HTTPS_CERT = 15,			/* blob: enum https_cert_source byte, then leaf certificate as DER, or leaf and chain as NUL terminated PEM */
	CFG_HTTPS_EXTRA_NAMES = 16,		/* blob: C string, no NUL */
	CFG_BMC_UART_BAUDS = 17,			/* blob: C string, no NUL: "<console>=<baud>\n" for each console off its devicetree rate */
	CFG_MUX_ROUTES = 18,			/* blob: C string, no NUL: "<mux>=<route>\n" for each mux off its default */
	/*
	 * Add field IDs in increasing order and do not reuse deprecated
	 * ones. Do not change meaning but add new and deprecate old.
	 * Old fields should be deleted after they are upgraded to new --
	 * don't bother handling downgrades.
	 */
};

struct config_data {
	uint8_t version;
	char bmc_hostname[MAX_HOSTNAME_LEN + 1]; /* NULL terminated */
	uint32_t bmc_default_ip4;
	uint8_t bmc_use_dhcp4;
	uint8_t host_auto_poweron;
	char bmc_admin_password[MAX_PW_LEN + 1]; /* NULL terminated */
	uint8_t bmc_use_ntp;
	char bmc_ntp_server[MAX_NTP_SERVER_LEN + 1]; /* NULL terminated */
	uint32_t bmc_default_ip4_nm;
	uint32_t bmc_default_ip4_gw;
#ifdef CONFIG_APP_WIFI
	uint8_t bmc_wifi_enable;
	char bmc_wifi_ssid[MAX_WIFI_SSID_LEN + 1];      /* NULL terminated, empty = unset */
	char bmc_wifi_password[MAX_WIFI_PASSWORD_LEN + 1]; /* NULL terminated */
#endif
};

BUILD_ASSERT(strlen(CONFIG_DEFAULT_ADMIN_PASSWORD) <= MAX_PW_LEN);
#ifdef CONFIG_APP_WIFI
BUILD_ASSERT(strlen(CONFIG_DEFAULT_WIFI_SSID) <= MAX_WIFI_SSID_LEN);
BUILD_ASSERT(strlen(CONFIG_DEFAULT_WIFI_PASSWORD) <= MAX_WIFI_PASSWORD_LEN);
#endif

static struct config_data config_data;

/*
 * strlcpy() is not available in Zephyr, define it ourselves.
 *
 * > strlcpy() copies up to dstsize - 1 characters from the string src to dst,
 * > NUL-terminating the result if dstsize is not 0.
 * > strlcpy() returns the total length of the string it tried to create,
 * > ie. the length of src.
 */
static size_t strlcpy(char *ZRESTRICT dst, const char *ZRESTRICT src, size_t dstsize)
{
	size_t src_len = strlen(src);

	if (dstsize != 0) {
		size_t copy_len = MIN(src_len, dstsize - 1);
		memcpy(dst, src, copy_len);
		dst[copy_len] = '\0';
	}

	return src_len;
}

static bool config_use_fs = false;

static ssize_t __config_read(uint16_t id, void *buf, size_t size)
{
	if (config_use_fs)
		return fs_key_read(id, buf, size);
	/* No persistent storage; error return here indicates default must be used. */
	return -ENODEV;
}

static ssize_t __config_write(uint16_t id, const void *buf, size_t size)
{
	if (config_use_fs)
		return fs_key_write(id, buf, size);
	/* No persistent storage; caller's RAM copy is the only source of truth. */
	return size;
}

#define config_read(id, var)				\
({							\
	__config_read(id, &var, sizeof(var));		\
})

#define config_read_str(id, var)			\
({							\
	ssize_t rc;					\
	rc = __config_read(id, var, sizeof(var) - 1);	\
	if (rc >= 0)					\
		var[rc] = '\0';				\
	rc;						\
})

#define config_write(id, var)				\
({							\
	__config_write(id, &var, sizeof(var));		\
})

#define config_write_str(id, var)			\
({							\
	__config_write(id, var, strlen(var));		\
})


bool config_persistent(void)
{
	return config_use_fs;
}

static int config_blob_id(enum config_blob blob)
{
	switch (blob) {
	case CONFIG_BLOB_HTTPS_KEY:		return CFG_HTTPS_KEY;
	case CONFIG_BLOB_HTTPS_CERT:		return CFG_HTTPS_CERT;
	case CONFIG_BLOB_HTTPS_EXTRA_NAMES:	return CFG_HTTPS_EXTRA_NAMES;
	case CONFIG_BLOB_BMC_UART_BAUDS:	return CFG_BMC_UART_BAUDS;
	case CONFIG_BLOB_MUX_ROUTES:		return CFG_MUX_ROUTES;
	}
	return -EINVAL;
}

ssize_t config_blob_read(enum config_blob blob, void *buf, size_t size)
{
	int id = config_blob_id(blob);

	if (id < 0)
		return id;

	return __config_read(id, buf, size);
}

ssize_t config_blob_read_stored(enum config_blob blob, void *buf, size_t size)
{
	int id = config_blob_id(blob);

	if (id < 0)
		return id;

	/*
	 * Like config_clear(), test fs_enabled() rather than config_use_fs,
	 * so it works even if the config failed to load.
	 */
	return fs_key_read(id, buf, size);
}

int config_blob_write(enum config_blob blob, const void *buf, size_t size)
{
	int id = config_blob_id(blob);
	ssize_t rc;

	if (id < 0)
		return id;

	rc = __config_write(id, buf, size);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%zd)", rc);
		return rc;
	}

	return 0;
}

int config_blob_delete(enum config_blob blob)
{
	/* A zero length NVS write deletes the item */
	return config_blob_write(blob, NULL, 0);
}

const char *config_bmc_hostname(void)
{
	return config_data.bmc_hostname;
}

uint32_t config_bmc_default_ip4(void)
{
	return config_data.bmc_default_ip4;
}

uint32_t config_bmc_default_ip4_nm(void)
{
	return config_data.bmc_default_ip4_nm;
}

uint32_t config_bmc_default_ip4_gw(void)
{
	return config_data.bmc_default_ip4_gw;
}

bool config_bmc_use_dhcp4(void)
{
	return config_data.bmc_use_dhcp4;
}

bool config_host_auto_poweron(void)
{
	return config_data.host_auto_poweron;
}

const char *config_bmc_admin_password(void)
{
	return config_data.bmc_admin_password;
}

bool config_bmc_use_ntp(void)
{
	return config_data.bmc_use_ntp;
}

const char *config_bmc_ntp_server(void)
{
	return config_data.bmc_ntp_server;
}

#ifdef CONFIG_APP_WIFI
bool config_bmc_wifi_enable(void)
{
	return config_data.bmc_wifi_enable;
}

const char *config_bmc_wifi_ssid(void)
{
	return config_data.bmc_wifi_ssid;
}

const char *config_bmc_wifi_password(void)
{
	return config_data.bmc_wifi_password;
}
#endif

#if defined(CONFIG_APP_HTTPS_PSK)
/*
 * This is a placeholder to test PSK. If we want to support it
 * properly it would have to be configurable.
 */
bool config_bmc_https_psk(const char **psk, int *psk_len)
{
	static const char p[] = { 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, };

	*psk = p;
	*psk_len = sizeof(p);
	return true;
}
#endif

int config_bmc_hostname_set(const char *hostname)
{
	int rc;

	/* It's sent in DHCP requests, so it must be a valid DNS label */
	if (strlen(hostname) > MAX_HOSTNAME_LEN || !net_hostname_valid(hostname)) {
		LOG_ERR("Invalid hostname, use up to %d letters, digits and '-'",
			MAX_HOSTNAME_LEN);
		return -EINVAL;
	}

	rc = net_do_set_hostname(hostname);
	if (rc)
		return rc;

	strlcpy(config_data.bmc_hostname, hostname, sizeof(config_data.bmc_hostname));
	rc = config_write_str(CFG_BMC_HOSTNAME, config_data.bmc_hostname);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	https_cert_names_changed();

	return 0;
}

#define CMD_HELP_BMC_HOSTNAME			\
	"Configure BMC hostname\n"		\
	"Usage: bmc hostname <hostname>"

static int cmd_config_bmc_hostname(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = config_bmc_hostname_set(argv[1]);
	if (rc) {
		shell_error(sh, "Could not set BMC hostname (err=%d)", rc);
		return rc;
	}

	shell_info(sh, "BMC hostname set to %s", config_data.bmc_hostname);

	return 0;
}

/* Not reentrant, don't use outside config.c */
static const char *ip4_atos(uint32_t a)
{
	static char ip4_str[INET_ADDRSTRLEN];
	static struct in_addr addr;

	addr.s_addr = a;

	if (inet_ntop(AF_INET, &addr, ip4_str, sizeof(ip4_str)) == NULL) {
		LOG_ERR("Could not convert IPv4 address 0x%08x to str", a);
		return "(invalid)";
	}

	return ip4_str;
}

/* Not reentrant, don't use outside config.c */
static int ip4_stoa(const char *str, uint32_t *out)
{
	static struct in_addr addr;
	int rc;

	rc = inet_pton(AF_INET, str, &addr);
	if (rc != 1) {
		LOG_ERR("Could not convert IPv4 address %s to in_addr", str);
		return -EINVAL;
	}

	*out = addr.s_addr;
	return 0;
}

int config_bmc_default_ip4_set(const char *str)
{
	int rc;

	if (str) {
		rc = ip4_stoa(str, &config_data.bmc_default_ip4);
		if (rc) {
			LOG_ERR("Invalid IPv4 address string: %s", str);
			return rc;
		}
	} else {
		config_data.bmc_default_ip4 = 0; /* Remove default addr */
	}

	rc = net_do_set_default_ip4_from_config();
	if (rc) {
		LOG_ERR("Could not apply BMC default IPv4 address (err=%d)", rc);
		return rc;
	}

	rc = config_write(CFG_BMC_DEFAULT_IP4, config_data.bmc_default_ip4);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	https_cert_names_changed();

	return 0;
}

int config_bmc_default_ip4_nm_set(const char *str)
{
	int rc;

	if (str) {
		rc = ip4_stoa(str, &config_data.bmc_default_ip4_nm);
		if (rc)
			return rc;
	} else {
		config_data.bmc_default_ip4_nm = 0;
	}

	rc = net_do_set_default_ip4_from_config();
	if (rc) {
		LOG_ERR("Could not apply BMC default IPv4 subnet mask address (err=%d)", rc);
		return rc;
	}

	rc = config_write(CFG_BMC_DEFAULT_IP4_NM, config_data.bmc_default_ip4_nm);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

int config_bmc_default_ip4_gw_set(const char *str)
{
	int rc;

	if (str) {
		rc = ip4_stoa(str, &config_data.bmc_default_ip4_gw);
		if (rc)
			return rc;
	} else {
		config_data.bmc_default_ip4_gw = 0;
	}

	rc = net_do_set_default_ip4_from_config();
	if (rc) {
		LOG_ERR("Could not apply BMC default IPv4 gateway address (err=%d)", rc);
		return rc;
	}

	rc = config_write(CFG_BMC_DEFAULT_IP4_GW, config_data.bmc_default_ip4_gw);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

#define CMD_HELP_BMC_DEFAULT_IP4		\
	"Configure BMC default IPv4 address\n"	\
	"Usage: bmc ipv4_address <IPv4 address>"

static int cmd_config_bmc_default_ip4(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = config_bmc_default_ip4_set(argv[1]);
	if (rc) {
		shell_error(sh, "Could not set BMC default IPv4 address (err=%d)", rc);
		return rc;
	}

	shell_info(sh, "BMC default IPv4 address set to %s", argv[1]);

	return 0;
}

#define CMD_HELP_BMC_DEFAULT_IP4_NM			\
	"Configure BMC default IPv4 subnet mask\n"	\
	"Usage: bmc ipv4_subnet_mask <IPv4 address>"

static int cmd_config_bmc_default_ip4_nm(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = config_bmc_default_ip4_nm_set(argv[1]);
	if (rc) {
		shell_error(sh, "Could not set BMC default IPv4 subnet mask (err=%d)", rc);
		return rc;
	}

	shell_info(sh, "BMC default IPv4 subnet mask set to %s", argv[1]);

	return 0;
}

#define CMD_HELP_BMC_DEFAULT_IP4_GW			\
	"Configure BMC default IPv4 gateway\n"	\
	"Usage: bmc ipv4_gateway <IPv4 address>"

static int cmd_config_bmc_default_ip4_gw(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = config_bmc_default_ip4_gw_set(argv[1]);
	if (rc) {
		shell_error(sh, "Could not set BMC default IPv4 gateway (err=%d)", rc);
		return rc;
	}

	shell_info(sh, "BMC default IPv4 gateway set to %s", argv[1]);

	return 0;
}

int config_bmc_use_dhcp4_set(bool use)
{
	int rc;

	if (use != config_data.bmc_use_dhcp4) {
		config_data.bmc_use_dhcp4 = use;
		if (use)
			net_start_dhcp4();
		else
			net_stop_dhcp4();
	}

	/* Save it even if it's unchanged, it may not be in flash */
	rc = config_write(CFG_BMC_USE_DHCP4, config_data.bmc_use_dhcp4);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

#define CMD_HELP_BMC_DHCP4			\
	"BMC DHCP4 enabled\n"			\
	"Usage: bmc dhcpv4 <enable|disable>"

static int cmd_config_bmc_dhcp4(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	if (!strcmp(argv[1], "enable")) {
		config_bmc_use_dhcp4_set(true);
		shell_info(sh, "BMC DHCPv4 enabled");
	} else if (!strcmp(argv[1], "disable")) {
		config_bmc_use_dhcp4_set(false);
		shell_info(sh, "BMC DHCPv4 disabled");
	} else {
		shell_error(sh, "bmc dhcpv4: unknown argument %s", argv[1]);
		return -EINVAL;
	}

	return 0;
}

int config_bmc_use_ntp_set(bool use)
{
	int rc;

	if (use != config_data.bmc_use_ntp) {
		config_data.bmc_use_ntp = use;
		if (use)
			start_ntp();
		else
			stop_ntp();
	}

	/* Save it even if it's unchanged, it may not be in flash */
	rc = config_write(CFG_BMC_USE_NTP, config_data.bmc_use_ntp);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

#define CMD_HELP_BMC_NTP				\
	"BMC NTP time sync enabled\n"			\
	"Usage: bmc ntp <enable|disable>"

static int cmd_config_bmc_ntp(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	if (!strcmp(argv[1], "enable")) {
		rc = config_bmc_use_ntp_set(true);
		if (rc)
			shell_error(sh, "BMC NTP config failed");
		else
			shell_info(sh, "BMC NTP enabled");
	} else if (!strcmp(argv[1], "disable")) {
		rc = config_bmc_use_ntp_set(false);
		if (rc)
			shell_error(sh, "BMC NTP config failed");
		else
			shell_info(sh, "BMC NTP disabled");
	} else {
		shell_error(sh, "bmc ntp: unknown argument %s", argv[1]);
		rc = -EINVAL;
	}

	return rc;
}

int config_bmc_ntp_server_set(const char *ntp_server)
{
	int rc;

	strlcpy(config_data.bmc_ntp_server, ntp_server, sizeof(config_data.bmc_ntp_server));
	rc = config_write_str(CFG_BMC_NTP_SERVER, config_data.bmc_ntp_server);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	if (config_bmc_use_ntp()) {
		rc = stop_ntp();
		if (rc < 0)
			LOG_ERR("Error stopping NTP (err=%d)", rc);
		rc = start_ntp();
		if (rc < 0) {
			LOG_ERR("Error restarting NTP (err=%d)", rc);
			return rc;
		}
	}

	return 0;
}

#define CMD_HELP_BMC_NTP_SERVER				\
	"BMC NTP server address\n"			\
	"Usage: bmc ntp_server <server address>"

static int cmd_config_bmc_ntp_server(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = config_bmc_ntp_server_set(argv[1]);
	if (rc) {
		shell_error(sh, "Could not set BMC NTP server (err=%d)", rc);
		return rc;
	}

	shell_info(sh, "BMC NTP server updated");

	return 0;
}


int config_bmc_password_set(const char *password)
{
	int rc;

	if (strlen(password) > MAX_PW_LEN) {
		LOG_ERR("Password too long, max length is %d characters", MAX_PW_LEN);
		return -EINVAL;
	}

	strlcpy(config_data.bmc_admin_password, password, sizeof(config_data.bmc_admin_password));
	rc = config_write_str(CFG_BMC_ADMIN_PASSWORD, config_data.bmc_admin_password);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

#define CMD_HELP_BMC_ADMIN_PASSWORD		\
	"BMC admin password\n"			\
	"Usage: bmc password <pw>"

static int cmd_config_bmc_password(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = config_bmc_password_set(argv[1]);
	if (rc) {
		shell_error(sh, "Could not set BMC admin password (err=%d)", rc);
		return rc;
	}

	shell_info(sh, "BMC admin password updated");

	return 0;
}

#ifdef CONFIG_APP_WIFI
int config_bmc_wifi_enable_set(bool use)
{
	int rc;

	if (use != config_data.bmc_wifi_enable) {
		config_data.bmc_wifi_enable = use;
		if (use) {
			rc = wifi_connect(config_bmc_wifi_ssid(), config_bmc_wifi_password());
			if (rc) {
				/* Can't do much about it. */
			}
		} else {
			wifi_disconnect();
		}
	}

	/* Save it even if it's unchanged, it may not be in flash */
	rc = config_write(CFG_BMC_WIFI_ENABLE, config_data.bmc_wifi_enable);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

#define CMD_HELP_BMC_WIFI_ENABLE			\
	"BMC Wi-Fi enabled\n"				\
	"Usage: bmc wifi enable <enable|disable>"

static int cmd_config_bmc_wifi_enable(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	if (!strcmp(argv[1], "enable")) {
		rc = config_bmc_wifi_enable_set(true);
		if (rc)
			shell_error(sh, "BMC Wi-Fi config failed");
		else
			shell_info(sh, "BMC Wi-Fi enabled");
	} else if (!strcmp(argv[1], "disable")) {
		rc = config_bmc_wifi_enable_set(false);
		if (rc)
			shell_error(sh, "BMC Wi-Fi config failed");
		else
			shell_info(sh, "BMC Wi-Fi disabled");
	} else {
		rc = -EINVAL;
		shell_error(sh, "bmc wifi: unknown argument %s", argv[1]);
	}

	return rc;
}

int config_bmc_wifi_ssid_set(const char *ssid)
{
	int rc;

	if (ssid == NULL)
		ssid = "";

	if (strlen(ssid) > MAX_WIFI_SSID_LEN) {
		LOG_ERR("Wi-Fi SSID too long");
		return -EINVAL;
	}

	strlcpy(config_data.bmc_wifi_ssid, ssid, sizeof(config_data.bmc_wifi_ssid));
	rc = config_write_str(CFG_BMC_WIFI_SSID, config_data.bmc_wifi_ssid);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

#define CMD_HELP_BMC_WIFI_SSID				\
	"BMC Wi-Fi SSID\n"				\
	"Usage: bmc wifi ssid <SSID>"

static int cmd_config_bmc_wifi_ssid(const struct shell *sh, size_t argc, char **argv)
{
	const char *ssid = NULL;
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	if (argc >= 2)
		ssid = argv[1];

	rc = config_bmc_wifi_ssid_set(ssid);
	if (rc) {
		shell_error(sh, "Could not set Wi-Fi SSID (err=%d)", rc);
		return rc;
	}

	shell_info(sh, "BMC Wi-Fi SSID updated");

	return 0;
}

int config_bmc_wifi_password_set(const char *password)
{
	int rc;

	if (password == NULL)
		password = "";

	if (strlen(password) > MAX_WIFI_PASSWORD_LEN) {
		LOG_ERR("Wi-Fi password too long");
		return -EINVAL;
	}

	strlcpy(config_data.bmc_wifi_password, password, sizeof(config_data.bmc_wifi_password));
	rc = config_write_str(CFG_BMC_WIFI_PASSWORD, config_data.bmc_wifi_password);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

#define CMD_HELP_BMC_WIFI_PASSWORD			\
	"BMC Wi-Fi password\n"				\
	"Usage: bmc wifi password <password>"

static int cmd_config_bmc_wifi_password(const struct shell *sh, size_t argc, char **argv)
{
	const char *password = NULL;
	int rc;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	if (argc >= 2)
		password = argv[1];

	rc = config_bmc_wifi_password_set(password);
	if (rc) {
		shell_error(sh, "Could not set Wi-Fi password (err=%d)", rc);
		return rc;
	}

	shell_info(sh, "BMC Wi-Fi password updated");

	return 0;
}

static int cmd_config_bmc_wifi_show(const struct shell *sh, size_t argc, char **argv)
{
	const char *ssid = config_bmc_wifi_ssid();
	const char *password = config_bmc_wifi_password();

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (ssid[0] == '\0') {
		shell_print(sh, "Wi-Fi: no credentials stored (use `config bmc wifi ssid <ssid> and config bmc wifi password <password>`)");
	} else {
		shell_print(sh, "Wi-Fi SSID:     %s", ssid);
		shell_print(sh, "Wi-Fi password: %s", password);
	}
	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_config_bmc_wifi_cmds,
	SHELL_CMD_ARG(enable,	NULL, CMD_HELP_BMC_WIFI_ENABLE, cmd_config_bmc_wifi_enable, 2, 0),
	SHELL_CMD_ARG(ssid,	NULL, CMD_HELP_BMC_WIFI_SSID, cmd_config_bmc_wifi_ssid, 1, 1),
	SHELL_CMD_ARG(password,	NULL, CMD_HELP_BMC_WIFI_PASSWORD, cmd_config_bmc_wifi_password, 1, 1),
	SHELL_CMD(show,		NULL, "Show the stored Wi-Fi credentials.", cmd_config_bmc_wifi_show),
	SHELL_SUBCMD_SET_END

);
#endif /* CONFIG_APP_WIFI */

#ifdef CONFIG_APP_CONSOLE_LOGGER
#define CMD_HELP_BMC_CONSOLE				\
	"Host console UART baud rate, kept across reboots\n"	\
	"Usage: bmc console <console> [baud]"

static void config_bmc_console_show(const struct shell *sh, const struct console *c)
{
	shell_fprintf(sh, SHELL_NORMAL, "%s console: %u baud%s%s", c->name, c->baud,
		      c->baud == c->default_baud ? " (devicetree)" : "",
		      c->ready ? "" : ", not started");
	if (c->mux)
		shell_fprintf(sh, SHELL_NORMAL, ", behind mux %s%s", c->mux_label,
			      console_connected(c) ? "" : ", routed away from the BMC");
	shell_fprintf(sh, SHELL_NORMAL, "\n");
}

static int cmd_config_bmc_console(const struct shell *sh, size_t argc, char **argv)
{
	struct console *c = console_find(argv[1]);
	unsigned long baud;
	char *end;
	int rc;

	if (!c) {
		shell_error(sh, "No console %s", argv[1]);
		return -ENOENT;
	}
	if (argc == 2) {
		config_bmc_console_show(sh, c);
		return 0;
	}

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	baud = strtoul(argv[2], &end, 10);
	if (*end || baud == 0) {
		shell_error(sh, "Not a number of baud: %s", argv[2]);
		return -EINVAL;
	}
	rc = console_baud_set(c, baud);
	if (rc == -ENOTSUP)
		shell_error(sh, "%s console: the UART's driver cannot change its rate", c->name);
	else if (rc == -ENODEV)
		shell_error(sh, "%s console: not started", c->name);
	else if (rc == -EINVAL)
		shell_error(sh, "%s console: %lu baud refused", c->name, baud);
	else if (rc)
		shell_error(sh, "%s console: %lu baud not saved (err=%d)", c->name, baud, rc);
	else
		shell_info(sh, "%s console: %lu baud", c->name, baud);

	return rc;
}
#endif /* CONFIG_APP_CONSOLE_LOGGER */

SHELL_STATIC_SUBCMD_SET_CREATE(sub_config_bmc_cmds,
	SHELL_CMD_ARG(password,		NULL, CMD_HELP_BMC_ADMIN_PASSWORD, cmd_config_bmc_password, 2, 0),
	SHELL_CMD_ARG(hostname,		NULL, CMD_HELP_BMC_HOSTNAME, cmd_config_bmc_hostname, 2, 0),
	SHELL_CMD_ARG(ipv4_address,	NULL, CMD_HELP_BMC_DEFAULT_IP4, cmd_config_bmc_default_ip4, 2, 0),
	SHELL_CMD_ARG(ipv4_subnet_mask,	NULL, CMD_HELP_BMC_DEFAULT_IP4_NM, cmd_config_bmc_default_ip4_nm, 2, 0),
	SHELL_CMD_ARG(ipv4_gateway,	NULL, CMD_HELP_BMC_DEFAULT_IP4_GW, cmd_config_bmc_default_ip4_gw, 2, 0),
	SHELL_CMD_ARG(dhcpv4,		NULL, CMD_HELP_BMC_DHCP4, cmd_config_bmc_dhcp4, 2, 0),
	SHELL_CMD_ARG(ntp,		NULL, CMD_HELP_BMC_NTP, cmd_config_bmc_ntp, 2, 0),
	SHELL_CMD_ARG(ntp_server,	NULL, CMD_HELP_BMC_NTP_SERVER, cmd_config_bmc_ntp_server, 2, 0),
#ifdef CONFIG_APP_WIFI
	SHELL_CMD(wifi,			&sub_config_bmc_wifi_cmds, "Wi-Fi configuration commands.", NULL),
#endif
#ifdef CONFIG_APP_CONSOLE_LOGGER
	SHELL_CMD_ARG(console,		NULL, CMD_HELP_BMC_CONSOLE, cmd_config_bmc_console, 2, 1),
#endif
	SHELL_SUBCMD_SET_END
);

int config_host_auto_poweron_set(bool on)
{
	int rc;

	config_data.host_auto_poweron = on;

	/* Save it even if it's unchanged, it may not be in flash */
	rc = config_write(CFG_HOST_AUTO_POWERON, config_data.host_auto_poweron);
	if (rc < 0) {
		LOG_ERR("Configuration could not be saved (err=%d)", rc);
		return rc;
	}

	return 0;
}

#define CMD_HELP_HOST_AUTO_POWERON		\
	"Host auto poweron enabled\n"		\
	"Usage: host auto_poweron <enable|disable>"

static int cmd_config_host_auto_poweron(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	if (!strcmp(argv[1], "enable")) {
		config_host_auto_poweron_set(true);
		shell_info(sh, "Host auto poweron enabled");
	} else if (!strcmp(argv[1], "disable")) {
		config_host_auto_poweron_set(false);
		shell_info(sh, "Host auto poweron disabled");
	} else {
		shell_error(sh, "host auto_poweron: unknown argument %s", argv[1]);
		return -EINVAL;
	}

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_config_host_cmds,
	SHELL_CMD_ARG(auto_poweron,	NULL, CMD_HELP_HOST_AUTO_POWERON, cmd_config_host_auto_poweron, 2, 0),
	SHELL_SUBCMD_SET_END
);

/*
 * Items in the configuration flash, by the names "config show -f" and
 * "config clear" use. CFG_VERSION isn't listed, it's managed by
 * config_init(). Wi-Fi items are listed even without CONFIG_APP_WIFI,
 * they may still be in flash from another build.
 */
enum config_item_type {
	CFG_TYPE_STR,		/* C string, stored without its NUL */
	CFG_TYPE_U8,
	CFG_TYPE_IP4,		/* uint32_t, network byte order */
	CFG_TYPE_SECRET,	/* never shown */
	CFG_TYPE_CERT,		/* HTTPS certificate, its fingerprint is shown */
};

static const struct {
	const char *name;
	uint16_t id;
	enum config_item_type type;
} config_items[] = {
	{ "bmc_password",		CFG_BMC_ADMIN_PASSWORD,	CFG_TYPE_SECRET },
	{ "bmc_hostname",		CFG_BMC_HOSTNAME,	CFG_TYPE_STR },
	{ "bmc_ipv4_address",		CFG_BMC_DEFAULT_IP4,	CFG_TYPE_IP4 },
	{ "bmc_ipv4_subnet_mask",	CFG_BMC_DEFAULT_IP4_NM,	CFG_TYPE_IP4 },
	{ "bmc_ipv4_gateway",		CFG_BMC_DEFAULT_IP4_GW,	CFG_TYPE_IP4 },
	{ "bmc_dhcpv4",			CFG_BMC_USE_DHCP4,	CFG_TYPE_U8 },
	{ "bmc_ntp",			CFG_BMC_USE_NTP,	CFG_TYPE_U8 },
	{ "bmc_ntp_server",		CFG_BMC_NTP_SERVER,	CFG_TYPE_STR },
	{ "host_auto_poweron",		CFG_HOST_AUTO_POWERON,	CFG_TYPE_U8 },
	{ "bmc_wifi_enable",		CFG_BMC_WIFI_ENABLE,	CFG_TYPE_U8 },
	{ "bmc_wifi_ssid",		CFG_BMC_WIFI_SSID,	CFG_TYPE_STR },
	{ "bmc_wifi_password",		CFG_BMC_WIFI_PASSWORD,	CFG_TYPE_SECRET },
	{ "https_key",			CFG_HTTPS_KEY,		CFG_TYPE_SECRET },
	{ "https_cert",			CFG_HTTPS_CERT,		CFG_TYPE_CERT },
	{ "https_extra_names",		CFG_HTTPS_EXTRA_NAMES,	CFG_TYPE_STR },
	{ "bmc_uart_bauds",		CFG_BMC_UART_BAUDS,	CFG_TYPE_STR },
	{ "mux_routes",			CFG_MUX_ROUTES,		CFG_TYPE_STR },
};

/* The longest CFG_TYPE_STR item */
#define CONFIG_ITEM_STR_MAX	HTTPS_CERT_EXTRA_NAMES_MAX
BUILD_ASSERT(MAX_HOSTNAME_LEN <= CONFIG_ITEM_STR_MAX);
BUILD_ASSERT(MAX_NTP_SERVER_LEN <= CONFIG_ITEM_STR_MAX);
BUILD_ASSERT(MAX_WIFI_SSID_LEN <= CONFIG_ITEM_STR_MAX);
#ifdef CONFIG_APP_CONSOLE_LOGGER
BUILD_ASSERT(CONSOLE_BAUDS_SAVED_MAX <= CONFIG_ITEM_STR_MAX);
#endif
#ifdef CONFIG_APP_MUXES
BUILD_ASSERT(MUX_SAVED_MAX <= CONFIG_ITEM_STR_MAX);
#endif

static void config_item_show(const struct shell *sh, const char *name, uint16_t id,
			     enum config_item_type type)
{
	char str[CONFIG_ITEM_STR_MAX + 1];
	uint32_t ip4;
	uint8_t u8;
	ssize_t size, rc;

	size = fs_key_size(id);
	if (size == -ENOENT) {
		shell_print(sh, "%s: (not stored)", name);
		return;
	} else if (size < 0) {
		shell_print(sh, "%s: (could not read, err=%zd)", name, size);
		return;
	}

	switch (type) {
	case CFG_TYPE_SECRET:
		shell_print(sh, "%s: (redacted)", name);
		return;
	case CFG_TYPE_CERT:
		rc = https_cert_stored_fingerprint(str, sizeof(str));
		if (rc < 0)
			shell_print(sh, "%s: (%zd bytes)", name, size);
		else
			shell_print(sh, "%s: %s, SHA-256 fingerprint %s", name,
				    rc == HTTPS_CERT_INSTALLED ? "installed" : "self-signed", str);
		return;
	case CFG_TYPE_STR:
		if (size > CONFIG_ITEM_STR_MAX)
			break;
		rc = fs_key_read(id, str, CONFIG_ITEM_STR_MAX);
		if (rc < 0)
			goto err;
		str[rc] = '\0';
		shell_print(sh, "%s: %s", name, str);
		return;
	case CFG_TYPE_U8:
		if (size != sizeof(u8))
			break;
		rc = fs_key_read(id, &u8, sizeof(u8));
		if (rc < 0)
			goto err;
		shell_print(sh, "%s: %u", name, u8);
		return;
	case CFG_TYPE_IP4:
		if (size != sizeof(ip4))
			break;
		rc = fs_key_read(id, &ip4, sizeof(ip4));
		if (rc < 0)
			goto err;
		shell_print(sh, "%s: %s", name, ip4_atos(ip4));
		return;
	}

	shell_print(sh, "%s: (unexpected size, %zd bytes)", name, size);
	return;

err:
	shell_print(sh, "%s: (could not read, err=%zd)", name, rc);
}

static int config_show_flash(const struct shell *sh)
{
	/* Like config_clear(), show the flash even if the config failed to load */
	if (!fs_enabled()) {
		shell_error(sh, "no persistent config storage");
		return -ENODEV;
	}

	shell_print(sh, "--- Configuration flash ---");
	for (size_t i = 0; i < ARRAY_SIZE(config_items); i++)
		config_item_show(sh, config_items[i].name, config_items[i].id,
				 config_items[i].type);
	shell_print(sh, "---------------------------");

	return 0;
}

#define CMD_HELP_SHOW							\
	"Show configuration\n"						\
	"Usage: config show [-f]\n"					\
	"  -f  Show the items stored in the configuration flash, by name.\n"	\
	"      Secrets are redacted."

static int cmd_config_show(const struct shell *sh, size_t argc, char **argv)
{
	if (argc > 1) {
		if (strcmp(argv[1], "-f")) {
			shell_error(sh, "config show: unknown argument %s", argv[1]);
			return -EINVAL;
		}
		return config_show_flash(sh);
	}

	shell_print(sh, "--- Configuration ---");
	shell_print(sh, "BMC hostname: %s",	config_data.bmc_hostname);
	shell_print(sh, "BMC default IPv4 address: %s", ip4_atos(config_data.bmc_default_ip4));
	shell_print(sh, "BMC default IPv4 subnet mask: %s", ip4_atos(config_data.bmc_default_ip4_nm));
	shell_print(sh, "BMC default IPv4 gateway: %s", ip4_atos(config_data.bmc_default_ip4_gw));
	shell_print(sh, "BMC use DHCPv4: %d",	config_data.bmc_use_dhcp4);
	shell_print(sh, "BMC use NTP: %d",	config_data.bmc_use_ntp);
	shell_print(sh, "BMC NTP server: %s",	config_data.bmc_ntp_server);
	shell_print(sh, "Host auto poweron: %d", config_data.host_auto_poweron);
#ifdef CONFIG_APP_CONSOLE_LOGGER
	for (int i = 0; i < NCONSOLE; i++)
		shell_print(sh, "Console %s baud: %u%s", consoles[i].name, consoles[i].baud,
			    consoles[i].baud == consoles[i].default_baud ? " (devicetree)" : "");
#endif
	shell_print(sh, "---------------------");

	return 0;
}

static void config_item_name_get(size_t idx, struct shell_static_entry *entry)
{
	entry->syntax = idx < ARRAY_SIZE(config_items) ? config_items[idx].name : NULL;
	entry->handler = NULL;
	entry->help = NULL;
	entry->subcmd = NULL;
}

SHELL_DYNAMIC_CMD_CREATE(dsub_config_item_name, config_item_name_get);

static const char *config_item_name(uint16_t id)
{
	for (size_t i = 0; i < ARRAY_SIZE(config_items); i++) {
		if (config_items[i].id == id)
			return config_items[i].name;
	}

	return "unknown";
}

static int config_item_lookup(const char *name)
{
	char *end;
	unsigned long id;

	for (size_t i = 0; i < ARRAY_SIZE(config_items); i++) {
		if (!strcmp(name, config_items[i].name))
			return config_items[i].id;
	}

	/* Allow a raw ID, eg. for an item that's no longer used */
	id = strtoul(name, &end, 0);
	if (end == name || *end != '\0' || id == 0 || id > UINT16_MAX)
		return -EINVAL;

	return id;
}

#define CMD_HELP_CLEAR_ITEM						\
	"Mark one item deleted in the configuration flash. The data is not\n"	\
	"erased, it stays in flash until NVS garbage collects its sector,\n"	\
	"use clear_and_reboot to erase it. The running value is unchanged,\n"	\
	"the item gets its default at the next boot.\n"			\
	"\"config show -f\" shows the items in flash.\n"			\
	"Usage: config clear <item|id>"

static int cmd_config_clear_item(const struct shell *sh, size_t argc, char **argv)
{
	ssize_t rc;
	int id;

	ARG_UNUSED(argc);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	id = config_item_lookup(argv[1]);
	if (id < 0) {
		shell_error(sh, "unknown config item %s", argv[1]);
		return id;
	}

	if (id == CFG_VERSION) {
		shell_error(sh, "the config version can't be cleared");
		return -EINVAL;
	}

	/*
	 * Like config_clear(), test fs_enabled() rather than config_use_fs,
	 * so items can be cleared from a config that failed to load.
	 */
	if (!fs_enabled()) {
		shell_error(sh, "no persistent config storage");
		return -ENODEV;
	}

	/*
	 * A zero length NVS write appends a record marking the item
	 * deleted. The old data isn't erased, it stays in flash until NVS
	 * garbage collects its sector.
	 */
	rc = fs_key_write(id, NULL, 0);
	if (rc < 0) {
		shell_error(sh, "could not clear config item %s (err=%zd)", argv[1], rc);
		return rc;
	}

	shell_info(sh, "Config item %s (id %d) marked deleted, reboot to use its default",
		   config_item_name(id), id);
	shell_info(sh, "The old data is still in flash, \"config clear_and_reboot\" erases it");

	return 0;
}

static int cmd_config_clear(const struct shell *sh, size_t argc, char **argv)
{
	int rc;

	ARG_UNUSED(argc);
	ARG_UNUSED(argv);

	if (!is_boot_finished()) {
		shell_error(sh, "must wait for boot to finish");
		return -EAGAIN;
	}

	rc = config_clear();
	if (rc) {
		shell_error(sh, "could not clear config (err=%d)", rc);
		return rc;
	}

	bmc_reboot();

	return 0;
}

SHELL_STATIC_SUBCMD_SET_CREATE(sub_config_cmds,
	SHELL_CMD_ARG(show, NULL, CMD_HELP_SHOW, cmd_config_show, 1, 1),
	SHELL_CMD(bmc,	&sub_config_bmc_cmds, "BMC configuration commands.", NULL),
	SHELL_CMD(host,	&sub_config_host_cmds, "Host configuration commands.", NULL),
	SHELL_CMD_ARG(clear, &dsub_config_item_name, CMD_HELP_CLEAR_ITEM, cmd_config_clear_item, 2, 0),
	SHELL_CMD(clear_and_reboot, NULL, "Clear configuration and reboot system.", &cmd_config_clear),
	SHELL_SUBCMD_SET_END
);

SHELL_CMD_REGISTER(config, &sub_config_cmds, "Configuration commands", NULL);

int config_clear(void)
{
	/*
	 * Don't test config_use_fs here (like config_read/config_write do),
	 * because we want to be able to clear a corrupted config that results
	 * in config_use_fs == false. fs_enabled() means there is persistent
	 * storage.
	 */
	if (fs_enabled())
		return fs_clear();
	/* Nothing to clear if not persistent, succeed. */
	return 0;
}

int config_init(void)
{
	ssize_t rc;

	memset(&config_data, 0, sizeof(config_data));

	if (fs_enabled()) {
		config_use_fs = true;

		rc = config_read(CFG_VERSION, config_data.version);
		if (rc < 0) {
			if (rc == -ENOENT)
				LOG_INF("Config creating new");
			else
				LOG_INF("Config could not be read, creating new");
			config_data.version = CFG_CURRENT_VERSION;
			rc = config_write(CFG_VERSION, config_data.version);
		} else if (config_data.version != CFG_CURRENT_VERSION) {
			LOG_WRN("Config version unknown (version=%d), creating new config", config_data.version);
			rc = config_clear();
			if (rc == 0) {
				config_data.version = CFG_CURRENT_VERSION;
				rc = config_write(CFG_VERSION, config_data.version);
			}
		} else {
			LOG_INF("Config loading from flash");
			rc = 0;
		}
		if (rc < 0) {
			LOG_ERR("Config persistent storage failed, continuing with defaults.");
			LOG_ERR("Use 'config clear_and_reboot' or config reset button (if available) to clear stored config.");
			config_use_fs = false;
		}

	} else {
		LOG_INF("Config persistent storage unavailable, using defaults");
	}

	/*
	 * Fields that can not be read from disk should be given defaults and
	 * written back. Could avoid writing in that case, but that would make
	 * it harder to change defaults in future.
	 */
	rc = config_read_str(CFG_BMC_ADMIN_PASSWORD, config_data.bmc_admin_password);
	if (rc < 0) {
		strlcpy(config_data.bmc_admin_password, CONFIG_DEFAULT_ADMIN_PASSWORD, sizeof(config_data.bmc_admin_password));
		config_write_str(CFG_BMC_ADMIN_PASSWORD, config_data.bmc_admin_password);
	}

	rc = config_read_str(CFG_BMC_HOSTNAME, config_data.bmc_hostname);
	if (rc < 0) {
		/* Default to CONFIG_NET_HOSTNAME, which net_hostname_get() will return */
		strlcpy(config_data.bmc_hostname, net_hostname_get(), sizeof(config_data.bmc_hostname));
		config_write_str(CFG_BMC_HOSTNAME, config_data.bmc_hostname);
	}

	rc = config_read(CFG_BMC_DEFAULT_IP4, config_data.bmc_default_ip4);
	if (rc < 0) {
		config_data.bmc_default_ip4 = 0; /* Default no IP4 addr/gw/netmask */
		config_write(CFG_BMC_DEFAULT_IP4, config_data.bmc_default_ip4);
	}

	rc = config_read(CFG_BMC_DEFAULT_IP4_NM, config_data.bmc_default_ip4_nm);
	if (rc < 0) {
		config_data.bmc_default_ip4_nm = 0;
		config_write(CFG_BMC_DEFAULT_IP4_NM, config_data.bmc_default_ip4_nm);
	}

	rc = config_read(CFG_BMC_DEFAULT_IP4_GW, config_data.bmc_default_ip4_gw);
	if (rc < 0) {
		config_data.bmc_default_ip4_gw = 0;
		config_write(CFG_BMC_DEFAULT_IP4_GW, config_data.bmc_default_ip4_gw);
	}

	rc = config_read(CFG_BMC_USE_DHCP4, config_data.bmc_use_dhcp4);
	if (rc < 0) {
		config_data.bmc_use_dhcp4 = 1; /* default DHCP4 enabled */
		config_write(CFG_BMC_USE_DHCP4, config_data.bmc_use_dhcp4);
	}

	rc = config_read(CFG_BMC_USE_NTP, config_data.bmc_use_ntp);
	if (rc < 0) {
		config_data.bmc_use_ntp = 1; /* default NTP enabled */
		config_write(CFG_BMC_USE_NTP, config_data.bmc_use_ntp);
	}

	rc = config_read_str(CFG_BMC_NTP_SERVER, config_data.bmc_ntp_server);
	if (rc < 0) {
		strlcpy(config_data.bmc_ntp_server, "pool.ntp.org", sizeof(config_data.bmc_ntp_server));
		config_write_str(CFG_BMC_NTP_SERVER, config_data.bmc_ntp_server);
	}

	rc = config_read(CFG_HOST_AUTO_POWERON, config_data.host_auto_poweron);
	if (rc < 0) {
		config_data.host_auto_poweron = 0;
		config_write(CFG_HOST_AUTO_POWERON, config_data.host_auto_poweron);
	}

#ifdef CONFIG_APP_WIFI
	rc = config_read(CFG_BMC_WIFI_ENABLE, config_data.bmc_wifi_enable);
	if (rc < 0) {
		/* Default to Wi-Fi enabled */
		config_data.bmc_wifi_enable = 1;
		config_write(CFG_BMC_WIFI_ENABLE, config_data.bmc_wifi_enable);
	}
	rc = config_read_str(CFG_BMC_WIFI_SSID, config_data.bmc_wifi_ssid);
	if (rc < 0) {
		strlcpy(config_data.bmc_wifi_ssid, CONFIG_DEFAULT_WIFI_SSID, sizeof(config_data.bmc_wifi_ssid));
		config_write_str(CFG_BMC_WIFI_SSID, config_data.bmc_wifi_ssid);
	}

	rc = config_read_str(CFG_BMC_WIFI_PASSWORD, config_data.bmc_wifi_password);
	if (rc < 0) {
		strlcpy(config_data.bmc_wifi_password, CONFIG_DEFAULT_WIFI_PASSWORD, sizeof(config_data.bmc_wifi_password));
		config_write_str(CFG_BMC_WIFI_PASSWORD, config_data.bmc_wifi_password);
	}
#endif

	return 0;
}
