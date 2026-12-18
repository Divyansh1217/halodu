/* SPDX-License-Identifier: Apache-2.0 */
#ifndef DUVI_HAL_H_
#define DUVI_HAL_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/**
 * Hardware abstraction boundary for Duvi Eyewear OS.
 *
 * Implemented by hal_sim.c on virtual Zephyr boards (mps3_an547 / native_sim)
 * and by hal_halo.c on physical Halo hardware (-b halo).
 */
int duvi_hal_init(void);
uint8_t duvi_hal_capabilities(void);
int duvi_hal_ble_send(const uint8_t *frame, size_t len);
int duvi_hal_mic_start(void);
int duvi_hal_mic_stop(void);
int duvi_hal_speaker_start(void);
int duvi_hal_speaker_write(const uint8_t *pcm, size_t len);
int duvi_hal_speaker_stop(void);
int duvi_hal_speaker_clear(void);
int duvi_hal_camera_capture(void);
int duvi_hal_battery_read(uint16_t *mv_out, uint8_t *pct_out);
void duvi_hal_led_set(bool on);

/* Entry point for virtual/simulation runs; no-op on physical Halo. */
void duvi_hal_run_sim(void);

#endif /* DUVI_HAL_H_ */
