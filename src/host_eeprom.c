/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(wallabmc_host_eeprom, LOG_LEVEL_INF);

#include <zephyr/sys/crc.h>
#include <zephyr/sys/byteorder.h>
#include <zephyr/kernel.h>
#include <zephyr/drivers/i2c.h>
#include <zephyr/drivers/i2c/target/eeprom.h>

#include "host_eeprom.h"

#if DT_NODE_EXISTS(DT_NODELABEL(host_i2c))
#define HOST_I2C_NODE DT_NODELABEL(host_i2c)
#elif DT_NODE_EXISTS(DT_ALIAS(host_i2c))
#define HOST_I2C_NODE DT_ALIAS(host_i2c)
#else
#error "No 'host_i2c' dt node"
#endif

#if DT_NODE_EXISTS(DT_NODELABEL(host_eeprom))
#define HOST_EEPROM_NODE DT_NODELABEL(host_eeprom)
#else
#error "No 'host_eeprom' dt node"
#endif

/* Bus */
static const struct device *host_i2c = DEVICE_DT_GET(HOST_I2C_NODE);

/* host-eeprom device */
static const struct device *host_eeprom = DEVICE_DT_GET(HOST_EEPROM_NODE);

static void host_eeprom_changed(const struct device *dev, void *user_data)
{
	LOG_INF("EEPROM changed");
}

struct tlv_onie_header {
	char id[8];
	uint8_t version;
	uint16_t length;
} __packed;

struct tlv_onie_entry {
	uint8_t type;
	uint8_t length;
	uint8_t value[];
} __packed;

struct tlv_onie_iterator {
	uint16_t size;
	uint16_t offset;
};

#define TLV_FOOTER_SIZE			6

#define TLV_TYPE_PRODUCT_NAME		0x21
#define TLV_TYPE_PART_NUMBER		0x22
#define TLV_TYPE_SERIAL_NUMBER		0x23
#define TLV_TYPE_BASE_MAC_ADDRESS	0x24
#define TLV_TYPE_NUM_MAC_ADDRESS	0x2A
#define TLV_TYPE_MFG_DATE		0x25
#define TLV_TYPE_LABEL_REV		0x27
#define TLV_TYPE_PLATFORM_NAME		0x28
#define TLV_TYPE_VENDOR			0x2D
#define TLV_TYPE_VENDOR_EXT		0xFD
#define TLV_TYPE_CRC			0xFE

static int tlv_onie_start(const struct device *eeprom, uint16_t size, struct tlv_onie_iterator *iterator)
{
	struct tlv_onie_header header = {
		.id = "TlvInfo",
		.version = 0x01,
		.length = 0, /* Filled in at finish() time */
	};
	int ret;

	if (size > eeprom_target_get_size(eeprom))
		return -ENOSPC;

	if (size < sizeof(header) + TLV_FOOTER_SIZE)
		return -ENOSPC;

	iterator->size = size;
	iterator->offset = 0;
	ret = eeprom_target_write_data(eeprom, iterator->offset, &header, sizeof(header));
	if (ret < 0)
		return ret;
	iterator->offset += sizeof(header);

	return 0;
}

static int tlv_onie_entry(const struct device *eeprom, struct tlv_onie_iterator *iterator,
			  uint8_t type, uint8_t length, const void *data)
{
	struct tlv_onie_entry entry = {
		.type = type,
		.length = length,
	};
	int ret;

	if (sizeof(entry) + length + TLV_FOOTER_SIZE > iterator->size - iterator->offset)
		return -ENOSPC;

	ret = eeprom_target_write_data(eeprom, iterator->offset, &entry, sizeof(entry));
	if (ret < 0)
		return ret;
	iterator->offset += sizeof(entry);

	ret = eeprom_target_write_data(eeprom, iterator->offset, data, length);
	if (ret < 0)
		return ret;
	iterator->offset += length;

	return 0;
}
#define tlv_onie_entry_str(eeprom, iterator, type, str)		\
	tlv_onie_entry(eeprom, iterator, type, strlen(str), str)
#define tlv_onie_entry_array(eeprom, iterator, type, data)	\
	tlv_onie_entry(eeprom, iterator, type, sizeof(data), data)

static int tlv_onie_finish(const struct device *eeprom, struct tlv_onie_iterator *iterator)
{
	struct tlv_onie_entry entry = {
		.type = TLV_TYPE_CRC,
		.length = 4,
	};
	uint32_t crc;
	int ret;

	ret = eeprom_target_write_data(eeprom, iterator->offset, &entry, sizeof(entry));
	if (ret < 0)
		return ret;
	iterator->offset += sizeof(entry);

	/* Go back and write the actual length into the header */
	uint16_t length = sys_cpu_to_be16(iterator->offset + sizeof(crc) -
					  sizeof(struct tlv_onie_header));
	ret = eeprom_target_write_data(eeprom, offsetof(struct tlv_onie_header, length),
				       &length, sizeof(length));
	if (ret < 0)
		return ret;

	crc = 0;
	for (int i = 0; i < iterator->offset; i++) {
		uint8_t byte;

		ret = eeprom_target_read_data(eeprom, i, &byte, sizeof(byte));
		if (ret < 0)
			return ret;
		crc = crc32_ieee_update(crc, (void *)&byte, sizeof(byte));
	}

	crc = sys_cpu_to_be32(crc);

	ret = eeprom_target_write_data(eeprom, iterator->offset, &crc, sizeof(crc));
	if (ret < 0)
		return ret;
	iterator->offset += sizeof(crc);

	while (iterator->offset < iterator->size) {
		uint8_t ff = 0xff;
		ret = eeprom_target_write_data(eeprom, iterator->offset, &ff, sizeof(ff));
		if (ret < 0)
			return ret;
		iterator->offset += sizeof(ff);
	}

	return 0;
}

int host_eeprom_init(void)
{
	int ret;

	if (!device_is_ready(host_i2c)) {
		LOG_WRN("No host I2C bus");
		return -ENODEV;
	}

	/* This should be stamped into real EEPROM and passed through (maybe? how about MAC handling?) */
	struct tlv_onie_iterator iterator;
	ret = tlv_onie_start(host_eeprom, eeprom_target_get_size(host_eeprom), &iterator);
	if (ret < 0)
		return ret;
	ret = tlv_onie_entry_str(host_eeprom, &iterator,
			TLV_TYPE_PRODUCT_NAME, "Atlantis SLT");
	if (ret < 0)
		return ret;
	ret = tlv_onie_entry_str(host_eeprom, &iterator,
			TLV_TYPE_PART_NUMBER, "123");
	if (ret < 0)
		return ret;
	ret = tlv_onie_entry_str(host_eeprom, &iterator,
			TLV_TYPE_SERIAL_NUMBER, "S1012");
	if (ret < 0)
		return ret;
	uint8_t mac[6] = { 0x20, 0x8C, 0x47, 0x00, 0x01, 0x00 };
	ret = tlv_onie_entry_array(host_eeprom, &iterator,
			TLV_TYPE_BASE_MAC_ADDRESS, mac);
	if (ret < 0)
		return ret;
	uint16_t num_mac = sys_cpu_to_be16(2);
	ret = tlv_onie_entry(host_eeprom, &iterator,
			TLV_TYPE_NUM_MAC_ADDRESS, sizeof(num_mac), &num_mac);
	if (ret < 0)
		return ret;
	ret = tlv_onie_entry_str(host_eeprom, &iterator,
			TLV_TYPE_MFG_DATE, "01/01/2027 00:00:00");
	if (ret < 0)
		return ret;
	ret = tlv_onie_entry_str(host_eeprom, &iterator,
			TLV_TYPE_LABEL_REV, "1.0");
	if (ret < 0)
		return ret;
	ret = tlv_onie_entry_str(host_eeprom, &iterator,
			TLV_TYPE_PLATFORM_NAME, "riscv64-tenstorrent-atlantis-slt-r0");
	if (ret < 0)
		return ret;
	ret = tlv_onie_entry_str(host_eeprom, &iterator,
			TLV_TYPE_VENDOR, "Tenstorrent");
	if (ret < 0)
		return ret;
	ret = tlv_onie_finish(host_eeprom, &iterator);
	if (ret < 0)
		return ret;

	eeprom_target_set_changed_callback(host_eeprom, host_eeprom_changed, NULL);
	ret = i2c_target_driver_register(host_eeprom);
	if (ret < 0) {
		LOG_ERR("Failed to register host EEPROM target err %d", ret);
		return ret;
	}

	return 0;
}
