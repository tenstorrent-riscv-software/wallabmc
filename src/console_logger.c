/*
 * SPDX-FileCopyrightText: © 2025-2026 Tenstorrent USA, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>

#include <zephyr/logging/log.h>
LOG_MODULE_REGISTER(console_logger, LOG_LEVEL_INF);

#include <zephyr/spinlock.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/drivers/gpio.h>
#include <errno.h>
#include <string.h>

#include "synch.h"
#include "console_logger.h"

#define UART_NODE DT_ALIAS(host_console_uart)
static const struct device *uart_dev = DEVICE_DT_GET(UART_NODE);

BUILD_ASSERT(DT_NODE_EXISTS(UART_NODE), "host-console-uart node missing");

/* UART mux select GPIO from device tree */
#define UARTMUXSEL_NODE DT_ALIAS(host_console_uart_muxsel)
#if DT_NODE_EXISTS(UARTMUXSEL_NODE)
static const struct gpio_dt_spec host_console_uart_muxsel_gpio = GPIO_DT_SPEC_GET(UARTMUXSEL_NODE, gpios);
#endif

struct console_log {
	const struct device *uart;
	bool enabled;
	uint64_t received;
	int size;
	struct k_spinlock rx_lock;

	/* TX is serialized by tx_mutex; tx_done is given by the IRQ when
	 * the pending buffer has been fully pushed to the FIFO.
	 */
	struct k_mutex tx_mutex;
	struct k_sem tx_done;
	const uint8_t *tx_buf;
	size_t tx_len;
	size_t tx_pos;

	uint8_t *log_buffer;
};

static struct console_log host_console_log;

static uint8_t log_buffer[CONFIG_APP_CONSOLE_LOG_SIZE];

/* Delay notifying console readers of new data to coalesce data */
#define RX_DELAY_TIME_MS 5

static void rx_data_work_fn(struct k_work *work)
{
	k_event_post(&events, CONSOLE_EVENT_CLIENT_ALL);
}

static K_WORK_DELAYABLE_DEFINE(rx_data_work, rx_data_work_fn);

static void uart_isr_cb(const struct device *dev, void *user_data)
{
	struct console_log *log = user_data;

	for(;;) {
		uart_irq_update(dev);
		if (!uart_irq_is_pending(dev))
			break;

		if (uart_irq_rx_ready(dev) > 0) {
			/*
			 * uart_fifo_read() must read all data from FIFO after
			 * uart_irq_rx_ready() returns true.
			 */
			for (;;) {
				k_spinlock_key_t key = k_spin_lock(&log->rx_lock);
				size_t off = log->received % log->size;
				size_t size = log->size - off;
				int nr = uart_fifo_read(dev, log->log_buffer + off, size);
				if (nr > 0)
					log->received += (size_t)nr;
				k_spin_unlock(&log->rx_lock, key);
				if (nr < 0 || (size_t)nr < size) /* short/zero reads and -ve errors */
					break;
			}
			if (RX_DELAY_TIME_MS)
				k_work_schedule(&rx_data_work, K_MSEC(RX_DELAY_TIME_MS));
			else
				k_event_post(&events, CONSOLE_EVENT_CLIENT_ALL);
		}

		if (uart_irq_tx_ready(dev) > 0) {
			if (log->tx_pos < log->tx_len) {
				int nr = uart_fifo_fill(dev, log->tx_buf + log->tx_pos,
							log->tx_len - log->tx_pos);
				if (nr > 0)
					log->tx_pos += nr;
			}
			if (log->tx_pos >= log->tx_len) {
				uart_irq_tx_disable(dev);
				k_sem_give(&log->tx_done);
			}
		}
	}
}

static ssize_t console_log_read(struct console_log *log, uint8_t *buf, size_t size, uint64_t *ppos)
{
	uint64_t pos = *ppos;
	uint64_t start;
	int off, len;
	k_spinlock_key_t key;
	ssize_t ret = 0;
	size_t copied = 0;

	if (!host_console_available())
		return -ENODEV;

	key = k_spin_lock(&log->rx_lock);
	if (pos > log->received) {
		ret = -EINVAL;
		goto out;
	}

	if (log->received < log->size) {
		start = 0;
	} else {
		start = log->received - log->size;
	}

	if (start > pos)
		pos = start; /* lost characters, advance pos */

	while (copied < size) {
		off = pos % log->size;
		len = MIN(log->received - pos, log->size - off);
		len = MIN(len, size - copied);
		if (len == 0)
			break;
		memcpy(buf + copied, log->log_buffer + off, len);
		pos += len;
		copied += len;
	}

out:
	k_spin_unlock(&log->rx_lock, key);

	*ppos = pos;

	return copied ? copied : ret;
}

static const struct uart_config uart_cfg = {
	.baudrate = 115200,
	.parity = UART_CFG_PARITY_NONE,
	.stop_bits = UART_CFG_STOP_BITS_1,
	.data_bits = UART_CFG_DATA_BITS_8,
	.flow_ctrl = UART_CFG_FLOW_CTRL_NONE,
};

/*
 * Blocks until the ISR has pushed the whole buffer to the FIFO, but not
 * forever: a UART whose TX interrupt never fires must not wedge the
 * bridge that writes to it.
 */
static ssize_t console_log_write(struct console_log *log, const uint8_t *buf, size_t size)
{
	ssize_t ret = size;

	if (!host_console_available())
		return -ENODEV;

	k_mutex_lock(&log->tx_mutex, K_FOREVER);

	log->tx_buf = buf;
	log->tx_len = size;
	log->tx_pos = 0;
	k_sem_reset(&log->tx_done);

	uart_irq_tx_enable(log->uart);
	if (k_sem_take(&log->tx_done, K_MSEC(200 + size * 10 * 1000 / uart_cfg.baudrate)) < 0) {
		uart_irq_tx_disable(log->uart);
		LOG_WRN("TX timed out after %u of %u bytes",
			(unsigned int)log->tx_pos, (unsigned int)size);
		ret = -ETIMEDOUT;
	}

	log->tx_buf = NULL;
	log->tx_len = 0;
	log->tx_pos = 0;

	k_mutex_unlock(&log->tx_mutex);
	return ret;
}

ssize_t host_console_read(uint8_t *buf, size_t size, uint64_t *ppos)
{
	struct console_log *log = &host_console_log;
	return console_log_read(log, buf, size, ppos);
}

int host_console_seek_end(uint64_t *ppos)
{
	struct console_log *log = &host_console_log;
	k_spinlock_key_t key;

	if (!host_console_available())
		return -ENODEV;

	key = k_spin_lock(&log->rx_lock);
	*ppos = log->received;
	k_spin_unlock(&log->rx_lock, key);

	return 0;
}

ssize_t host_console_write(const uint8_t *buf, size_t size)
{
	struct console_log *log = &host_console_log;

	return console_log_write(log, buf, size);
}

bool host_console_available(void)
{
	struct console_log *log = &host_console_log;

	return log->enabled;
}

int console_logger_init(void)
{
	struct console_log *log = &host_console_log;
	int ret;

	LOG_INF("Starting host console logger");

	if (!device_is_ready(uart_dev)) {
		LOG_ERR("UART device not ready");
		return -1;
	}

	log->uart = uart_dev;
	log->size = sizeof(log_buffer);
	k_mutex_init(&log->tx_mutex);
	k_sem_init(&log->tx_done, 0, 1);
	log->log_buffer = log_buffer;

#if DT_NODE_EXISTS(UARTMUXSEL_NODE)
	/* Initialize host_console_uart_muxsel GPIO */
	if (!gpio_is_ready_dt(&host_console_uart_muxsel_gpio)) {
		LOG_ERR("host_console_uart_muxsel GPIO device not ready");
		return -1;
	}

	ret = gpio_pin_configure_dt(&host_console_uart_muxsel_gpio, GPIO_OUTPUT_INACTIVE);
	if (ret < 0) {
		LOG_ERR("Failed to configure host_console_uart_muxsel GPIO: %d", ret);
		return ret;
	}

	gpio_pin_set_dt(&host_console_uart_muxsel_gpio, 1);
	LOG_INF("host_console_uart_muxsel GPIO set");
#endif

	/* A driver without runtime configuration already runs at the devicetree's speed */
	ret = uart_configure(uart_dev, &uart_cfg);
	if (ret < 0 && ret != -ENOSYS && ret != -ENOTSUP) {
		LOG_ERR("UART configure failed: %d", ret);
		return -1;
	}

	ret = uart_irq_callback_user_data_set(uart_dev, uart_isr_cb, log);
	if (ret < 0) {
		LOG_ERR("Failed to set UART IRQ callback: %d", ret);
		return ret;
	}

	uart_irq_rx_enable(uart_dev);

	log->enabled = true;

	LOG_INF("UART IRQ configured for console logger");

	return 0;
}
