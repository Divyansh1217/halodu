/* SPDX-License-Identifier: Apache-2.0 */
#include "duvi_hal.h"
#include "wake_word.h"

#include <zephyr/sys/printk.h>

int duvi_hal_init(void)
{
	(void)duvi_wake_init();
	printk("[HAL-HALO] Initialized Duvi OS on physical Halo board\n");
	return 0;
}

uint8_t duvi_hal_capabilities(void)
{
	return 0x07U; /* mic + speaker + camera */
}

int duvi_hal_ble_send(const uint8_t *frame, size_t len)
{
	ARG_UNUSED(frame);
	ARG_UNUSED(len);
	/* TODO: connect to Alif BLE GATT TX notification */
	return 0;
}

int duvi_hal_mic_start(void)
{
	return 0;
}

int duvi_hal_mic_stop(void)
{
	return 0;
}

int duvi_hal_speaker_start(void)
{
	return 0;
}

int duvi_hal_speaker_stop(void)
{
	return 0;
}

int duvi_hal_speaker_clear(void)
{
	return 0;
}

int duvi_hal_camera_capture(void)
{
	return 0;
}

int duvi_hal_battery_read(uint16_t *mv_out, uint8_t *pct_out)
{
	if (mv_out != NULL) {
		*mv_out = 4000U;
	}
	if (pct_out != NULL) {
		*pct_out = 85U;
	}
	return 0;
}

void duvi_hal_led_set(bool on)
{
	ARG_UNUSED(on);
}

void duvi_hal_run_sim(void)
{
	/* No-op on physical Halo hardware */
}
