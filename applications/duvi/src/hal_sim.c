/* SPDX-License-Identifier: Apache-2.0 */
#include "duvi_hal.h"
#include "duvi_proto.h"

#include <zephyr/device.h>
#include <zephyr/drivers/adc.h>
#include <zephyr/drivers/adc/adc_emul.h>
#include <zephyr/drivers/display.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/gpio/gpio_emul.h>
#include <zephyr/drivers/input/button.h>
#include <zephyr/drivers/regulator.h>
#include <zephyr/drivers/sensor.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/drivers/video.h>
#include <zephyr/fs/fs.h>
#include <zephyr/fs/littlefs.h>
#include <zephyr/kernel.h>
#include <zephyr/pm/device.h>
#include <zephyr/storage/flash_map.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/ring_buffer.h>
#include <string.h>

#include "speaker_protect.h"
#include "wake_word.h"
#include "wake_test_samples.h"

/*
 * Virtual hardware drivers wired via Zephyr's in-tree hardware emulators:
 *   - zephyr,sim-flash + LittleFS mounted at /lfs
 *   - zephyr,adc-emul (battery divider ADC read via adc_read)
 *   - GPIO LED via DT_ALIAS(led0)
 *   - zephyr,gpio-emul + drivers/input/input_gpio_button.c
 *   - zephyr,i2c-emul-controller + Bosch BMA580, QST QMC6308, PixArt PAG7982, TI TPS65132
 *   - zephyr,dummy-dc (256x256 VGA020-equivalent display controller)
 *   - drivers/audio/max98357a/speaker_protect.c DSP limiter
 *   - UART1 ISR + ring_buf GATT bridge over QEMU TCP port 7230
 */

enum sim_event_kind {
	SIM_EVT_RX = 0,
	SIM_EVT_BUTTON,
	SIM_EVT_TAP,
};

struct sim_msg {
	enum sim_event_kind kind;
	uint8_t data[DUVI_MAX_FRAME_LEN + 1];
	size_t len;
};

struct sim_tx_item {
	uint8_t data[DUVI_MAX_FRAME_LEN];
	size_t len;
};

K_MSGQ_DEFINE(duvi_sim_rxq, sizeof(struct sim_msg), 8, 4);
K_MSGQ_DEFINE(duvi_sim_txq, sizeof(struct sim_tx_item), 8, 4);

static const struct device *const bridge_uart =
#if DT_NODE_HAS_STATUS(DT_NODELABEL(uart1), okay)
	DEVICE_DT_GET(DT_NODELABEL(uart1));
#else
	NULL;
#endif

#if DT_NODE_HAS_STATUS(DT_NODELABEL(adc0), okay)
static const struct device *const sim_adc = DEVICE_DT_GET(DT_NODELABEL(adc0));
static bool adc_ready;
static const struct adc_channel_cfg vbat_adc_cfg = {
	.gain = ADC_GAIN_1,
	.reference = ADC_REF_INTERNAL,
	.acquisition_time = ADC_ACQ_TIME_DEFAULT,
	.channel_id = 0,
};
#endif

#if DT_NODE_HAS_STATUS(DT_ALIAS(led0), okay)
static const struct gpio_dt_spec sim_led = GPIO_DT_SPEC_GET(DT_ALIAS(led0), gpios);
static bool led_ready;
#endif

#if DT_HAS_COMPAT_STATUS_OKAY(zephyr_sim_flash)
FS_LITTLEFS_DECLARE_DEFAULT_CONFIG(duvi_lfs_cfg);
static struct fs_mount_t duvi_lfs_mnt = {
	.type = FS_LITTLEFS,
	.fs_data = &duvi_lfs_cfg,
	.storage_dev = (void *)FIXED_PARTITION_ID(storage_partition),
	.mnt_point = "/lfs",
};
static bool lfs_ready;
#endif

static volatile bool bridge_live;
static K_MUTEX_DEFINE(uart_tx_lock);

static int init_sim_storage(void)
{
#if DT_HAS_COMPAT_STATUS_OKAY(zephyr_sim_flash)
	int rc = fs_mount(&duvi_lfs_mnt);
	if (rc < 0) {
		printk("[HAL-SIM] LittleFS mount failed (%d)\n", rc);
		return rc;
	}
	lfs_ready = true;

	struct fs_file_t file;
	uint32_t boot_cnt = 0U;

	fs_file_t_init(&file);
	if (fs_open(&file, "/lfs/boot_cnt.bin", FS_O_CREATE | FS_O_RDWR) == 0) {
		ssize_t rd = fs_read(&file, &boot_cnt, sizeof(boot_cnt));
		if (rd != (ssize_t)sizeof(boot_cnt)) {
			boot_cnt = 0U;
		}
		boot_cnt++;
		(void)fs_seek(&file, 0, FS_SEEK_SET);
		(void)fs_write(&file, &boot_cnt, sizeof(boot_cnt));
		(void)fs_close(&file);
	}
	printk("[HAL-SIM] Zephyr sim-flash + LittleFS mounted at /lfs (boot_cnt=%u)\n",
	       boot_cnt);
#endif
	return 0;
}

static int init_sim_adc(void)
{
#if DT_NODE_HAS_STATUS(DT_NODELABEL(adc0), okay)
	if (!device_is_ready(sim_adc)) {
		printk("[HAL-SIM] adc0 not ready\n");
		return -ENODEV;
	}
	int rc = adc_channel_setup(sim_adc, &vbat_adc_cfg);
	if (rc != 0) {
		printk("[HAL-SIM] adc_channel_setup failed (%d)\n", rc);
		return rc;
	}
	/* 2025 mV at half-divider = 4050 mV simulated Li-Po cell (~83%) */
	rc = adc_emul_const_value_set(sim_adc, 0U, 2025U);
	if (rc != 0) {
		printk("[HAL-SIM] adc_emul_const_value_set failed (%d)\n", rc);
		return rc;
	}
	adc_ready = true;
	printk("[HAL-SIM] Zephyr adc_emul ready (ch0=2025 mV -> ~4050 mV VBAT)\n");
#endif
	return 0;
}

static void init_sim_led(void)
{
#if DT_NODE_HAS_STATUS(DT_ALIAS(led0), okay)
	if (gpio_is_ready_dt(&sim_led) &&
	    gpio_pin_configure_dt(&sim_led, GPIO_OUTPUT_INACTIVE) == 0) {
		led_ready = true;
		printk("[HAL-SIM] Zephyr GPIO LED ready (%s pin %d)\n",
		       sim_led.port->name, sim_led.pin);
	}
#endif
}

int duvi_hal_init(void)
{
	printk("[HAL-SIM] Initialized virtual Halo hardware (board=%s)\n", CONFIG_BOARD);
	(void)init_sim_storage();
	(void)init_sim_adc();
	init_sim_led();
	if (bridge_uart != NULL && device_is_ready(bridge_uart)) {
		printk("[HAL-SIM] UART1 GATT bridge ready\n");
	}
	return 0;
}

uint8_t duvi_hal_capabilities(void)
{
	return 0x07U; /* mic + speaker + camera */
}

int duvi_hal_battery_read(uint16_t *mv_out, uint8_t *pct_out)
{
#if DT_NODE_HAS_STATUS(DT_NODELABEL(adc0), okay)
	if (adc_ready) {
		int16_t sample_buf = 0;
		struct adc_sequence seq = {
			.channels = BIT(0),
			.buffer = &sample_buf,
			.buffer_size = sizeof(sample_buf),
			.resolution = 12,
		};
		int rc = adc_read(sim_adc, &seq);
		if (rc == 0) {
			int32_t mv = sample_buf;
			(void)adc_raw_to_millivolts(adc_ref_internal(sim_adc),
						    ADC_GAIN_1, 12, &mv);
			uint32_t vbat_mv = (uint32_t)(mv > 0 ? mv * 2 : 0);
			uint8_t pct = 0U;

			if (vbat_mv >= 4200U) {
				pct = 100U;
			} else if (vbat_mv > 3300U) {
				pct = (uint8_t)(((vbat_mv - 3300U) * 100U) / 900U);
			}
			if (mv_out != NULL) {
				*mv_out = (uint16_t)vbat_mv;
			}
			if (pct_out != NULL) {
				*pct_out = pct;
			}
			return 0;
		}
	}
#endif
	if (mv_out != NULL) {
		*mv_out = 4000U;
	}
	if (pct_out != NULL) {
		*pct_out = 77U;
	}
	return 0;
}

void duvi_hal_led_set(bool on)
{
#if DT_NODE_HAS_STATUS(DT_ALIAS(led0), okay)
	if (led_ready) {
		(void)gpio_pin_set_dt(&sim_led, on ? 1 : 0);
	}
#else
	ARG_UNUSED(on);
#endif
}

int duvi_hal_ble_send(const uint8_t *frame, size_t len)
{
	if (len > DUVI_MAX_FRAME_LEN) {
		return -1;
	}

	if (!bridge_live) {
		struct sim_tx_item item;
		memcpy(item.data, frame, len);
		item.len = len;
		(void)k_msgq_put(&duvi_sim_txq, &item, K_MSEC(100));
		return 0;
	}

	if (bridge_uart != NULL && device_is_ready(bridge_uart)) {
		uint16_t wire_len = (uint16_t)(1U + len);

		k_mutex_lock(&uart_tx_lock, K_FOREVER);
		uart_poll_out(bridge_uart, (uint8_t)(wire_len & 0xFFU));
		uart_poll_out(bridge_uart, (uint8_t)((wire_len >> 8) & 0xFFU));
		uart_poll_out(bridge_uart, 0x01U); /* Halo GATT data marker */
		for (size_t i = 0; i < len; i++) {
			uart_poll_out(bridge_uart, frame[i]);
		}
		k_mutex_unlock(&uart_tx_lock);
		printk("[HAL-SIM] GATT TX notify (%u bytes, type=0x%02x)\n",
		       wire_len, len >= 2U ? frame[1] : 0U);
	}
	return 0;
}

int duvi_hal_mic_start(void)
{
	printk("[HAL-SIM] mic_start()\n");
	return 0;
}

int duvi_hal_mic_stop(void)
{
	printk("[HAL-SIM] mic_stop()\n");
	return 0;
}

int duvi_hal_speaker_start(void)
{
	printk("[HAL-SIM] speaker_start()\n");
	return 0;
}

int duvi_hal_speaker_write(const uint8_t *pcm, size_t len)
{
	ARG_UNUSED(pcm);
	ARG_UNUSED(len);
	return 0;
}

int duvi_hal_speaker_stop(void)
{
	printk("[HAL-SIM] speaker_stop()\n");
	return 0;
}

int duvi_hal_speaker_clear(void)
{
	printk("[HAL-SIM] speaker_clear()\n");
	return 0;
}

int duvi_hal_camera_capture(void)
{
	printk("[HAL-SIM] camera_capture()\n");
	return 0;
}

static void sim_worker(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);

	struct sim_msg msg;

	while (1) {
		k_msgq_get(&duvi_sim_rxq, &msg, K_FOREVER);
		if (msg.kind == SIM_EVT_RX) {
			duvi_proto_handle_rx(msg.data, msg.len);
		} else if (msg.kind == SIM_EVT_BUTTON) {
			duvi_proto_emit_button((const char *)msg.data);
		} else if (msg.kind == SIM_EVT_TAP) {
			duvi_proto_emit_tap((const char *)msg.data);
		}
	}
}

K_THREAD_DEFINE(duvi_worker_tid, 4096, sim_worker, NULL, NULL, NULL, 5, 0, 0);

static void dispatch_bridge_packet(const uint8_t *pkt, size_t len)
{
	if (len == 0U) {
		return;
	}

	struct sim_msg msg;
	memset(&msg, 0, sizeof(msg));

	if (pkt[0] == 0x01U && len > 1U) {
		size_t inner = len - 1U;
		if (inner > DUVI_MAX_FRAME_LEN) {
			return;
		}
		msg.kind = SIM_EVT_RX;
		memcpy(msg.data, &pkt[1], inner);
		msg.len = inner;
		printk("[HAL-SIM] GATT RX write (%zu bytes, type=0x%02x)\n",
		       len, inner >= 2U ? pkt[2] : 0U);
		(void)k_msgq_put(&duvi_sim_rxq, &msg, K_MSEC(100));
	} else if ((pkt[0] == 0xF1U || pkt[0] == 0xF2U) && len > 1U) {
		size_t slen = len - 1U;
		if (slen >= sizeof(msg.data)) {
			slen = sizeof(msg.data) - 1U;
		}
		msg.kind = (pkt[0] == 0xF1U) ? SIM_EVT_BUTTON : SIM_EVT_TAP;
		memcpy(msg.data, &pkt[1], slen);
		msg.data[slen] = '\0';
		msg.len = slen;
		printk("[HAL-SIM] Injected %s (%s)\n",
		       pkt[0] == 0xF1U ? "button" : "tap", (const char *)msg.data);
		(void)k_msgq_put(&duvi_sim_rxq, &msg, K_MSEC(100));
	} else if (pkt[0] == 0xF3U && len > 1U && ((len - 1U) & 1U) == 0U) {
		bool evaluated = false;
		struct duvi_wake_scores sc = { 0 };
		size_t n_samp = (len - 1U) / 2U;
		duvi_proto_feed_mic_pcm((const int16_t *)&pkt[1], n_samp);
		if (duvi_wake_feed_pcm((const int16_t *)&pkt[1], n_samp, &evaluated, &sc) == 0 &&
		    evaluated) {
			printk("[WAKE] p(silence)=%.3f p(other)=%.3f p(hello_duvi)=%.3f%s\n",
			       (double)sc.silence, (double)sc.other, (double)sc.hello_duvi,
			       sc.triggered ? " [TRIGGERED]" : "");
			if (sc.triggered) {
				duvi_wake_reset();
				msg.kind = SIM_EVT_TAP;
				memcpy(msg.data, "wake:hello_duvi", 16);
				msg.len = 16U;
				(void)k_msgq_put(&duvi_sim_rxq, &msg, K_MSEC(100));
			}
		}
		if (bridge_uart != NULL && device_is_ready(bridge_uart)) {
			uint8_t pct = evaluated ? (uint8_t)(sc.hello_duvi * 100.0f) : 0U;
			k_mutex_lock(&uart_tx_lock, K_FOREVER);
			uart_poll_out(bridge_uart, 0x04U);
			uart_poll_out(bridge_uart, 0x00U);
			uart_poll_out(bridge_uart, 0xF5U);
			uart_poll_out(bridge_uart, evaluated ? 1U : 0U);
			uart_poll_out(bridge_uart, pct);
			uart_poll_out(bridge_uart, (evaluated && sc.triggered) ? 1U : 0U);
			k_mutex_unlock(&uart_tx_lock);
		}
	} else if (pkt[0] == 0xF4U) {
		duvi_wake_reset();
	}
}

RING_BUF_DECLARE(uart_rx_rb, 16384);
static K_SEM_DEFINE(uart_rx_sem, 0, 1);

static void bridge_uart_isr(const struct device *dev, void *user_data)
{
	ARG_UNUSED(user_data);
	uint8_t tmp[64];

	while (uart_irq_update(dev) && uart_irq_is_pending(dev)) {
		if (uart_irq_rx_ready(dev)) {
			int got = uart_fifo_read(dev, tmp, sizeof(tmp));
			if (got > 0) {
				(void)ring_buf_put(&uart_rx_rb, tmp, (uint32_t)got);
				k_sem_give(&uart_rx_sem);
			}
		}
	}
}

static void uart_bridge_loop(void)
{
	if (bridge_uart == NULL || !device_is_ready(bridge_uart)) {
		return;
	}

	uart_irq_callback_set(bridge_uart, bridge_uart_isr);
	uart_irq_rx_enable(bridge_uart);

	uint8_t hdr[2];
	size_t hdr_pos = 0U;
	uint16_t body_want = 0U;
	size_t body_pos = 0U;
	static uint8_t body_buf[700];

	printk("[HAL-SIM] Listening for external host connections on UART1 (IRQ)...\n");

	while (1) {
		uint8_t ch;

		if (ring_buf_get(&uart_rx_rb, &ch, 1U) == 0U) {
			k_sem_take(&uart_rx_sem, K_FOREVER);
			continue;
		}

		if (hdr_pos < 2U) {
			hdr[hdr_pos++] = ch;
			if (hdr_pos == 2U) {
				body_want = (uint16_t)hdr[0] | ((uint16_t)hdr[1] << 8);
				body_pos = 0U;
				if (body_want == 0U || body_want > sizeof(body_buf)) {
					hdr_pos = 0U;
				}
			}
		} else {
			body_buf[body_pos++] = ch;
			if (body_pos == body_want) {
				dispatch_bridge_packet(body_buf, body_want);
				hdr_pos = 0U;
			}
		}
	}
}

static K_SEM_DEFINE(sim_btn_sem, 0, 1);

static void sim_button_cb(const struct device *dev, enum button_action action)
{
	ARG_UNUSED(dev);
	if (action == BUTTON_SINGLE_CLICK) {
		static struct sim_msg bmsg;
		memset(&bmsg, 0, sizeof(bmsg));
		bmsg.kind = SIM_EVT_BUTTON;
		bmsg.len = 7U;
		memcpy(bmsg.data, "single", 7);
		(void)k_msgq_put(&duvi_sim_rxq, &bmsg, K_NO_WAIT);
		k_sem_give(&sim_btn_sem);
	}
}

static void run_halo_hw_emul_tests(void)
{
	/* 1. BMA580 3-axis accelerometer over i2c_emul (real drivers/sensor/bma580) */
	const struct device *bma_dev = DEVICE_DT_GET(DT_NODELABEL(bma580_emul));
	__ASSERT(device_is_ready(bma_dev), "bma580 not ready");
	__ASSERT(pm_device_action_run(bma_dev, PM_DEVICE_ACTION_RESUME) == 0, "bma580 resume failed");
	__ASSERT(sensor_sample_fetch(bma_dev) == 0, "bma580 fetch failed");
	struct sensor_value accel[3];
	__ASSERT(sensor_channel_get(bma_dev, SENSOR_CHAN_ACCEL_XYZ, accel) == 0, "bma580 get failed");
	__ASSERT(accel[2].val1 == 1 && accel[0].val1 == 0 && accel[1].val1 == 0, "unexpected bma580 Z=1g");
	printk("PASS: bma580 over i2c_emul (x=%d.%06d y=%d.%06d z=%d.%06d g)\n",
	       accel[0].val1, accel[0].val2, accel[1].val1, accel[1].val2, accel[2].val1, accel[2].val2);

	/* 2. QMC6308 3-axis magnetometer over i2c_emul (real drivers/sensor/qmc6308.c) */
	const struct device *mag_dev = DEVICE_DT_GET(DT_NODELABEL(qmc6308_emul));
	__ASSERT(device_is_ready(mag_dev), "qmc6308 not ready");
	__ASSERT(pm_device_action_run(mag_dev, PM_DEVICE_ACTION_RESUME) == 0, "qmc6308 resume failed");
	__ASSERT(sensor_sample_fetch(mag_dev) == 0, "qmc6308 fetch failed");
	struct sensor_value magn[3];
	__ASSERT(sensor_channel_get(mag_dev, SENSOR_CHAN_MAGN_XYZ, magn) == 0, "qmc6308 get failed");
	__ASSERT(magn[2].val1 >= 1, "unexpected qmc6308 Z field");
	printk("PASS: qmc6308 over i2c_emul (x=%d.%06d y=%d.%06d z=%d.%06d G)\n",
	       magn[0].val1, magn[0].val2, magn[1].val1, magn[1].val2, magn[2].val1, magn[2].val2);

	/* 3. TPS65132 display bias PMIC over i2c_emul + gpio_emul (VPOS +5.5V / VENG -4.5V) */
	const struct device *vpos_dev = DEVICE_DT_GET(DT_NODELABEL(vpos_emul));
	const struct device *veng_dev = DEVICE_DT_GET(DT_NODELABEL(veng_emul));
	__ASSERT(device_is_ready(vpos_dev) && device_is_ready(veng_dev), "tps65132 rails not ready");
	__ASSERT(regulator_enable(vpos_dev) == 0, "tps65132 vpos enable failed");
	__ASSERT(regulator_enable(veng_dev) == 0, "tps65132 veng enable failed");
	int32_t vpos_uv = 0, veng_uv = 0;
	__ASSERT(regulator_get_voltage(vpos_dev, &vpos_uv) == 0, "vpos get voltage failed");
	__ASSERT(regulator_get_voltage(veng_dev, &veng_uv) == 0, "veng get voltage failed");
	__ASSERT(vpos_uv == 5500000 && veng_uv == 4500000, "unexpected tps65132 voltages");
	(void)regulator_disable(vpos_dev);
	(void)regulator_disable(veng_dev);
	printk("PASS: tps65132 over i2c_emul + gpio_emul (VPOS=+%d mV, VENG=-%d mV)\n",
	       vpos_uv / 1000, veng_uv / 1000);

	/* 4. PAG7982 640x480 optic camera sensor probe/init over i2c_emul + gpio_emul */
	const struct device *cam_dev = DEVICE_DT_GET(DT_NODELABEL(pag7982_emul));
	__ASSERT(device_is_ready(cam_dev), "pag7982 not ready");
	__ASSERT(pm_device_action_run(cam_dev, PM_DEVICE_ACTION_RESUME) == 0, "pag7982 resume failed");
	struct video_format vfmt = { 0 };
	__ASSERT(video_get_format(cam_dev, VIDEO_EP_OUT, &vfmt) == 0, "pag7982 get_format failed");
	__ASSERT(vfmt.width == 640U && vfmt.height == 480U &&
		 vfmt.pixelformat == VIDEO_PIX_FMT_BGGR8, "unexpected pag7982 format");
	__ASSERT(video_stream_start(cam_dev) == 0, "pag7982 stream_start failed");
	__ASSERT(video_stream_stop(cam_dev) == 0, "pag7982 stream_stop failed");
	printk("PASS: pag7982 optic sensor probe/init (%ux%u BGGR8 over i2c_emul + reset GPIO)\n",
	       vfmt.width, vfmt.height);

	/* 5. Display controller dummy_dc at Halo VGA020 256x256 resolution */
	const struct device *disp_dev = DEVICE_DT_GET(DT_NODELABEL(dummy_dc));
	__ASSERT(device_is_ready(disp_dev), "dummy_dc not ready");
	struct display_capabilities dcaps = { 0 };
	display_get_capabilities(disp_dev, &dcaps);
	__ASSERT(dcaps.x_resolution == 256U && dcaps.y_resolution == 256U, "unexpected display res");
	__ASSERT(display_blanking_off(disp_dev) == 0, "display blanking_off failed");
	__ASSERT(display_blanking_on(disp_dev) == 0, "display blanking_on failed");
	printk("PASS: display dummy_dc (%ux%u VGA020 geometry)\n",
	       dcaps.x_resolution, dcaps.y_resolution);

	/* 6. MAX98357A speaker current-protection DSP (real drivers/audio/max98357a/speaker_protect.c) */
	static struct spk_protect spk;
	static int16_t spk_pcm[320];
	const struct spk_protect_params sp_params = {
		.sample_rate = 16000,
		.channels = 1,
		.hpf_cutoff_hz = 120,
		.budget_percent = 80,
		.env_ms = 20,
		.hold_ms = 50,
		.release_ms = 200,
		.ramp_ms = 10,
		.bass_drive_percent = 0,
		.peak_cap_percent = 95,
	};
	__ASSERT(spk_protect_init(&spk, &sp_params) == 0, "spk_protect_init failed");
	for (int chunk = 0; chunk < 5; chunk++) {
		for (int i = 0; i < 320; i++) {
			spk_pcm[i] = (((chunk * 320 + i) / 8) & 1) ? 30000 : -30000;
		}
		spk_protect_process(&spk, spk_pcm, 320U);
	}
	struct spk_protect_stats sp_stats = { 0 };
	spk_protect_stats_read(&spk, &sp_stats, false);
	__ASSERT(sp_stats.frames == 1600U && sp_stats.limited_frames > 0U &&
		 sp_stats.min_gain_q15 < SPK_PROTECT_Q15_ONE && sp_stats.peak_out < 30000,
		 "speaker_protect limiter did not clamp");
	printk("PASS: speaker_protect DSP (%u frames, %u limited, min_gain=%d/32768, peak=%d)\n",
	       sp_stats.frames, sp_stats.limited_frames, sp_stats.min_gain_q15, sp_stats.peak_out);

	/* 7. Always-on 'hello duvi' DS-CNN Wake Word via TFLite Micro + CMSIS-DSP */
	__ASSERT(duvi_wake_init() == 0, "duvi_wake_init failed");
	struct duvi_wake_scores sc_pos = { 0 };
	struct duvi_wake_scores sc_neg = { 0 };
	__ASSERT(duvi_wake_eval_window(g_test_pcm_hello_duvi, DUVI_WAKE_WINDOW_SAMPLES, &sc_pos) == 0,
		 "wake eval pos failed");
	__ASSERT(sc_pos.triggered && sc_pos.hello_duvi >= 0.65f,
		 "wake word missed unseen 'hello duvi' clip");
	__ASSERT(duvi_wake_eval_window(g_test_pcm_negative, DUVI_WAKE_WINDOW_SAMPLES, &sc_neg) == 0,
		 "wake eval neg failed");
	__ASSERT(!sc_neg.triggered && sc_neg.hello_duvi < 0.25f,
		 "wake word false-triggered on negative 'hello' clip");
	printk("PASS: TFLM wake word 'hello duvi' (pos=%.3f -> WAKE, neg='hello' %.3f -> IGNORE)\n",
	       (double)sc_pos.hello_duvi, (double)sc_neg.hello_duvi);
}

static void send_and_expect(uint8_t tx_type, uint16_t seq, const uint8_t *payload,
			    size_t payload_len, uint8_t want_type, uint16_t want_seq,
			    const char *label)
{
	static struct sim_msg msg;
	static struct sim_tx_item tx;

	memset(&msg, 0, sizeof(msg));
	msg.kind = SIM_EVT_RX;
	int n = duvi_frame_encode(tx_type, seq, payload, payload_len,
				  msg.data, sizeof(msg.data));
	__ASSERT(n > 0, "encode failed");
	msg.len = (size_t)n;

	__ASSERT(k_msgq_put(&duvi_sim_rxq, &msg, K_MSEC(100)) == 0, "msgq put failed");
	__ASSERT(k_msgq_get(&duvi_sim_txq, &tx, K_MSEC(500)) == 0, "TX timeout");

	uint8_t got_kind = 0U;
	uint16_t got_seq = 0U;
	const uint8_t *got_payload = NULL;
	size_t got_len = 0U;
	int rc = duvi_frame_decode(tx.data, tx.len, &got_kind, &got_seq,
				   &got_payload, &got_len);
	__ASSERT(rc == 0, "TX decode failed");
	__ASSERT(got_kind == want_type, "unexpected reply type");
	__ASSERT(got_seq == want_seq, "unexpected reply seq");
	printk("PASS: %s (type=0x%02x seq=%u len=%zu)\n", label, got_kind, got_seq, tx.len);
}

void duvi_hal_run_sim(void)
{
#if DT_HAS_COMPAT_STATUS_OKAY(zephyr_sim_flash)
	__ASSERT(lfs_ready, "LittleFS on sim-flash not mounted");
	struct fs_file_t f;
	uint32_t cnt = 0U;
	fs_file_t_init(&f);
	__ASSERT(fs_open(&f, "/lfs/boot_cnt.bin", FS_O_READ) == 0, "LittleFS open failed");
	__ASSERT(fs_read(&f, &cnt, sizeof(cnt)) == (ssize_t)sizeof(cnt) && cnt >= 1U,
		 "LittleFS readback failed");
	(void)fs_close(&f);
	printk("PASS: sim-flash + LittleFS /lfs verified (boot_cnt=%u)\n", cnt);
#endif

	uint16_t vbat_mv = 0U;
	uint8_t vbat_pct = 0U;
	__ASSERT(duvi_hal_battery_read(&vbat_mv, &vbat_pct) == 0, "ADC battery read failed");
	__ASSERT(vbat_mv > 3900U && vbat_pct >= 75U, "unexpected ADC battery reading");
	printk("PASS: adc_emul battery read (%u mV, %u%%)\n", vbat_mv, vbat_pct);

	const uint8_t hello_payload[14] = {
		0x01, 0x07, 'D', 'U', 'V', 'I', '0', '0', '0', '1', 0, 0, 0, 0
	};

	send_and_expect(DUVI_MSG_HELLO, 1U, hello_payload, sizeof(hello_payload),
			DUVI_MSG_HELLO_ACK, 1U, "HELLO -> HELLO_ACK");

	/* HELLO also emits BATTERY (0x42) from adc_emul */
	static struct sim_tx_item rx_tx_tmp;
	static struct sim_msg rx_msg_tmp;
	uint8_t got_kind = 0U;
	uint16_t got_seq = 0U;
	const uint8_t *got_payload = NULL;
	size_t got_len = 0U;
	__ASSERT(k_msgq_get(&duvi_sim_txq, &rx_tx_tmp, K_MSEC(500)) == 0, "BATTERY TX timeout");
	__ASSERT(duvi_frame_decode(rx_tx_tmp.data, rx_tx_tmp.len, &got_kind, &got_seq,
				   &got_payload, &got_len) == 0, "BATTERY decode failed");
	__ASSERT(got_kind == DUVI_MSG_BATTERY && got_len == 1U, "expected BATTERY frame");
	printk("PASS: HELLO emitted BATTERY from adc_emul (%u%%)\n", got_payload[0]);

	send_and_expect(DUVI_MSG_START_MIC, 2U, NULL, 0U,
			DUVI_MSG_ACK, 2U, "START_MIC -> ACK (mode=MIC)");
	__ASSERT(duvi_proto_mode() == DUVI_MODE_MIC, "mode not MIC");

	send_and_expect(DUVI_MSG_PLAY_START, 3U, NULL, 0U,
			DUVI_MSG_ACK, 3U, "PLAY_START -> ACK (mode=PLAY)");
	__ASSERT(duvi_proto_mode() == DUVI_MODE_PLAY, "mode not PLAY");

	send_and_expect(DUVI_MSG_PLAY_CLEAR, 4U, NULL, 0U,
			DUVI_MSG_ACK, 4U, "PLAY_CLEAR -> ACK (mode=IDLE)");
	__ASSERT(duvi_proto_mode() == DUVI_MODE_IDLE, "mode not IDLE");

	send_and_expect(DUVI_MSG_CAPTURE, 5U, NULL, 0U,
			DUVI_MSG_ACK, 5U, "CAPTURE -> ACK (mode=CAPTURE)");
	__ASSERT(duvi_proto_mode() == DUVI_MODE_CAPTURE, "mode not CAPTURE");

	const uint8_t ping_data[] = { 'd', 'u', 'v', 'i' };
	send_and_expect(DUVI_MSG_PING, 6U, ping_data, sizeof(ping_data),
			DUVI_MSG_PONG, 6U, "PING -> PONG");

	memset(&rx_msg_tmp, 0, sizeof(rx_msg_tmp));
	rx_msg_tmp.kind = SIM_EVT_RX;
	int n = duvi_frame_encode(DUVI_MSG_START_MIC, 7U, NULL, 0U,
				  rx_msg_tmp.data, sizeof(rx_msg_tmp.data));
	rx_msg_tmp.len = (size_t)n;
	rx_msg_tmp.data[n - 1] ^= 0xFFU;
	__ASSERT(k_msgq_put(&duvi_sim_rxq, &rx_msg_tmp, K_MSEC(100)) == 0, "msgq put failed");

	__ASSERT(k_msgq_get(&duvi_sim_txq, &rx_tx_tmp, K_MSEC(500)) == 0, "TX timeout");
	__ASSERT(duvi_frame_decode(rx_tx_tmp.data, rx_tx_tmp.len, &got_kind, &got_seq,
				   &got_payload, &got_len) == 0, "ERROR decode failed");
	__ASSERT(got_kind == DUVI_MSG_ERROR && got_seq == 7U, "expected ERROR");
	__ASSERT(got_len >= 1U && got_payload[0] == DUVI_ERR_BAD_CRC, "expected BAD_CRC code");
	printk("PASS: bad CRC -> ERROR (code=0x%02x seq=%u)\n", got_payload[0], got_seq);

	/* Test real Halo button driver + gpio_emul edge IRQ -> EVENT_BUTTON */
	const struct device *btn_dev = DEVICE_DT_GET(DT_NODELABEL(wake_button));
	const struct device *gpio_emul_dev = DEVICE_DT_GET(DT_NODELABEL(gpio_emul0));
	__ASSERT(device_is_ready(btn_dev) && device_is_ready(gpio_emul_dev), "button/gpio_emul not ready");
	/* Idle high before registering IRQ (GPIO_ACTIVE_LOW button) */
	__ASSERT(gpio_pin_configure(gpio_emul_dev, 0U, GPIO_INPUT) == 0, "gpio_emul input cfg failed");
	__ASSERT(gpio_emul_input_set(gpio_emul_dev, 0U, 1) == 0, "gpio_emul idle set failed");
	__ASSERT(button_callback_register(btn_dev, sim_button_cb) == 0, "button_callback_register failed");
	__ASSERT(gpio_emul_input_set(gpio_emul_dev, 0U, 0) == 0, "gpio_emul press failed");
	k_msleep(40);
	__ASSERT(gpio_emul_input_set(gpio_emul_dev, 0U, 1) == 0, "gpio_emul release failed");
	__ASSERT(k_sem_take(&sim_btn_sem, K_MSEC(1000)) == 0, "gpio_button single click timeout");
	__ASSERT(k_msgq_get(&duvi_sim_txq, &rx_tx_tmp, K_MSEC(500)) == 0, "TX timeout");
	__ASSERT(duvi_frame_decode(rx_tx_tmp.data, rx_tx_tmp.len, &got_kind, &got_seq,
				   &got_payload, &got_len) == 0, "btn decode failed");
	__ASSERT(got_kind == DUVI_MSG_EVENT_BUTTON, "expected EVENT_BUTTON");
	printk("PASS: gpio_emul IRQ -> input_gpio_button -> EVENT_BUTTON\n");

	run_halo_hw_emul_tests();

	memset(&rx_msg_tmp, 0, sizeof(rx_msg_tmp));
	rx_msg_tmp.kind = SIM_EVT_TAP;
	rx_msg_tmp.len = 7U;
	memcpy(rx_msg_tmp.data, "double", 7);
	__ASSERT(k_msgq_put(&duvi_sim_rxq, &rx_msg_tmp, K_MSEC(100)) == 0, "msgq put failed");
	__ASSERT(k_msgq_get(&duvi_sim_txq, &rx_tx_tmp, K_MSEC(500)) == 0, "TX timeout");
	__ASSERT(duvi_frame_decode(rx_tx_tmp.data, rx_tx_tmp.len, &got_kind, &got_seq,
				   &got_payload, &got_len) == 0, "tap decode failed");
	__ASSERT(got_kind == DUVI_MSG_EVENT_TAP, "expected EVENT_TAP");
	printk("PASS: simulated tap -> EVENT_TAP\n");

	printk("\nALL DUVI OS VIRTUAL TESTS PASSED\n");

	/* Reset protocol state and switch to live external GATT bridge */
	duvi_proto_init();
	bridge_live = true;
	uart_bridge_loop();
}
