/* SPDX-License-Identifier: Apache-2.0 */
#include "duvi_hal.h"
#include "duvi_proto.h"
#include "wake_word.h"

#include <errno.h>
#include <string.h>

#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>

#if defined(CONFIG_AUDIO_DMIC)
#include <zephyr/audio/dmic.h>
#include <zephyr/device.h>
#endif

#if defined(CONFIG_MAX98357A_AUDIO)
#include <max98357a_audio.h>
#include <zephyr/device.h>
#endif

#if defined(CONFIG_VIDEO)
#include <zephyr/device.h>
#include <zephyr/drivers/video.h>
#endif

#if defined(CONFIG_SENSOR)
#include <zephyr/device.h>
#include <zephyr/drivers/sensor.h>
#endif

#if defined(CONFIG_INPUT)
#include <zephyr/input/input.h>
#endif

#if defined(CONFIG_LED_PWM)
#include <zephyr/device.h>
#include <zephyr/drivers/led.h>
#endif

#if defined(CONFIG_BT)
#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/bluetooth/uuid.h>

#define DUVI_BLE_DATA_MARKER 0x01U

/* 7A230001-5475-A6A4-654C-8431F6AD49C4 */
#define BT_UUID_DUVI_SVC_VAL \
	BT_UUID_128_ENCODE(0x7A230001, 0x5475, 0xA6A4, 0x654C, 0x8431F6AD49C4)
#define BT_UUID_DUVI_RX_VAL \
	BT_UUID_128_ENCODE(0x7A230002, 0x5475, 0xA6A4, 0x654C, 0x8431F6AD49C4)
#define BT_UUID_DUVI_TX_VAL \
	BT_UUID_128_ENCODE(0x7A230003, 0x5475, 0xA6A4, 0x654C, 0x8431F6AD49C4)

static struct bt_uuid_128 duvi_svc_uuid = BT_UUID_INIT_128(BT_UUID_DUVI_SVC_VAL);
static struct bt_uuid_128 duvi_rx_uuid = BT_UUID_INIT_128(BT_UUID_DUVI_RX_VAL);
static struct bt_uuid_128 duvi_tx_uuid = BT_UUID_INIT_128(BT_UUID_DUVI_TX_VAL);

struct ble_rx_item {
	uint8_t data[DUVI_MAX_FRAME_LEN];
	size_t len;
};

K_MSGQ_DEFINE(duvi_ble_rxq, sizeof(struct ble_rx_item), 12, 4);

static struct bt_conn *active_conn;
static bool tx_notify_enabled;

static const struct bt_data duvi_ad[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA_BYTES(BT_DATA_UUID128_ALL, BT_UUID_DUVI_SVC_VAL),
};

static const struct bt_data duvi_sd[] = {
	BT_DATA(BT_DATA_NAME_COMPLETE, CONFIG_BT_DEVICE_NAME,
		sizeof(CONFIG_BT_DEVICE_NAME) - 1),
};

static void duvi_adv_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
	int err = bt_le_adv_start(BT_LE_ADV_CONN, duvi_ad, ARRAY_SIZE(duvi_ad),
				  duvi_sd, ARRAY_SIZE(duvi_sd));
	if (err != 0 && err != -EALREADY) {
		printk("[HAL-HALO] BLE adv start failed (%d)\n", err);
	}
}

K_WORK_DEFINE(duvi_adv_work, duvi_adv_work_fn);

static void duvi_tx_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	tx_notify_enabled = (value == BT_GATT_CCC_NOTIFY);
	printk("[HAL-HALO] BLE TX notify %s\n", tx_notify_enabled ? "enabled" : "disabled");
}

static ssize_t duvi_rx_write(struct bt_conn *conn, const struct bt_gatt_attr *attr,
			     const void *buf, uint16_t len, uint16_t offset, uint8_t flags)
{
	ARG_UNUSED(conn);
	ARG_UNUSED(attr);
	ARG_UNUSED(flags);

	if (offset != 0U) {
		return BT_GATT_ERR(BT_ATT_ERR_INVALID_OFFSET);
	}
	if (len == 0U || buf == NULL) {
		return 0;
	}

	const uint8_t *raw = (const uint8_t *)buf;
	if (raw[0] != DUVI_BLE_DATA_MARKER) {
		return len;
	}
	if (len < 2U || (len - 1U) > DUVI_MAX_FRAME_LEN) {
		return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
	}

	struct ble_rx_item item;
	item.len = len - 1U;
	memcpy(item.data, &raw[1], item.len);
	(void)k_msgq_put(&duvi_ble_rxq, &item, K_NO_WAIT);
	return len;
}

BT_GATT_SERVICE_DEFINE(
	duvi_svc,
	BT_GATT_PRIMARY_SERVICE(&duvi_svc_uuid),
	BT_GATT_CHARACTERISTIC(&duvi_rx_uuid.uuid,
			       BT_GATT_CHRC_WRITE | BT_GATT_CHRC_WRITE_WITHOUT_RESP,
			       BT_GATT_PERM_WRITE, NULL, duvi_rx_write, NULL),
	BT_GATT_CHARACTERISTIC(&duvi_tx_uuid.uuid,
			       BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_NONE, NULL, NULL, NULL),
	BT_GATT_CCC(duvi_tx_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE)
);

static void duvi_ble_connected(struct bt_conn *conn, uint8_t err)
{
	if (err != 0U) {
		printk("[HAL-HALO] BLE connect failed (%u)\n", err);
		k_work_submit(&duvi_adv_work);
		return;
	}
	if (active_conn != NULL) {
		bt_conn_unref(active_conn);
	}
	active_conn = bt_conn_ref(conn);
	tx_notify_enabled = false;
	printk("[HAL-HALO] BLE connected\n");
}

static void duvi_ble_disconnected(struct bt_conn *conn, uint8_t reason)
{
	ARG_UNUSED(conn);
	printk("[HAL-HALO] BLE disconnected (reason=%u)\n", reason);
	tx_notify_enabled = false;
	if (active_conn != NULL) {
		bt_conn_unref(active_conn);
		active_conn = NULL;
	}
	k_work_submit(&duvi_adv_work);
}

BT_CONN_CB_DEFINE(duvi_conn_cbs) = {
	.connected = duvi_ble_connected,
	.disconnected = duvi_ble_disconnected,
};

static void duvi_ble_rx_worker(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1);
	ARG_UNUSED(p2);
	ARG_UNUSED(p3);

	struct ble_rx_item item;
	while (true) {
		k_msgq_get(&duvi_ble_rxq, &item, K_FOREVER);
		duvi_proto_handle_rx(item.data, item.len);
	}
}

K_THREAD_DEFINE(duvi_ble_rx_tid, 4096, duvi_ble_rx_worker, NULL, NULL, NULL, 5, 0, 0);
#endif /* CONFIG_BT */

static volatile bool mic_stream_enabled;
static volatile bool speaker_playback_active;

#if defined(CONFIG_AUDIO_DMIC)
#define PDM_NODE DT_CHOSEN(zephyr_micphone)
#define DUVI_PDM_SAMPLE_RATE 16000U
#define DUVI_PDM_BIT_WIDTH 16U
#define DUVI_PDM_CHANNELS 2U
#define DUVI_PDM_INTERVAL_MS 20U
#define DUVI_PDM_SAMPLES_PER_CH ((DUVI_PDM_SAMPLE_RATE * DUVI_PDM_INTERVAL_MS) / 1000U)
#define DUVI_PDM_BLOCK_SIZE \
	(DUVI_PDM_SAMPLES_PER_CH * DUVI_PDM_CHANNELS * (DUVI_PDM_BIT_WIDTH / 8U))
#define DUVI_PDM_SLAB_BLOCKS 8U
#define DUVI_PDM_CHAN_MAP (BIT(2) | BIT(3))

K_MEM_SLAB_DEFINE_STATIC(duvi_pdm_slab, DUVI_PDM_BLOCK_SIZE, DUVI_PDM_SLAB_BLOCKS, 4);

static const struct device *pdm_dev;
static bool pdm_running;

static void beamform_and_dc_block(const int16_t *stereo, size_t frames, int16_t *mono_out)
{
	static int32_t prev_x;
	static int32_t prev_y;

	for (size_t i = 0U; i < frames; i++) {
		int32_t ch0 = stereo[2U * i];
		int32_t ch1 = stereo[2U * i + 1U];
		int32_t x = (ch0 + ch1) / 2;
		int32_t y = x - prev_x + ((prev_y * 255) >> 8);
		prev_x = x;
		prev_y = y;
		if (y > 32767) {
			y = 32767;
		} else if (y < -32768) {
			y = -32768;
		}
		mono_out[i] = (int16_t)y;
	}
}

static int duvi_pdm_start(void)
{
	if (pdm_running) {
		return 0;
	}

	pdm_dev = DEVICE_DT_GET(PDM_NODE);
	if (!device_is_ready(pdm_dev)) {
		printk("[HAL-HALO] PDM device not ready\n");
		return -ENODEV;
	}

	struct pcm_stream_cfg stream = {
		.pcm_rate = DUVI_PDM_SAMPLE_RATE,
		.pcm_width = DUVI_PDM_BIT_WIDTH,
		.block_size = DUVI_PDM_BLOCK_SIZE,
		.mem_slab = &duvi_pdm_slab,
	};
	struct dmic_cfg cfg = {
		.io = {
			.min_pdm_clk_freq = 1000000,
			.max_pdm_clk_freq = 3200000,
			.min_pdm_clk_dc = 40,
			.max_pdm_clk_dc = 60,
		},
		.streams = &stream,
		.channel = {
			.req_num_streams = 1,
			.req_num_chan = DUVI_PDM_CHANNELS,
			.req_chan_map_lo = DUVI_PDM_CHAN_MAP,
			.req_chan_map_hi = 0,
		},
	};

	int rc = dmic_configure(pdm_dev, &cfg);
	if (rc < 0) {
		printk("[HAL-HALO] dmic_configure failed (%d)\n", rc);
		return rc;
	}

	rc = dmic_trigger(pdm_dev, DMIC_TRIGGER_START);
	if (rc < 0) {
		printk("[HAL-HALO] dmic_trigger START failed (%d)\n", rc);
		return rc;
	}

	pdm_running = true;
	printk("[HAL-HALO] PDM mic started (16 kHz, 2ch beamform)\n");
	return 0;
}

static void duvi_mic_worker(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1);
	ARG_UNUSED(p2);
	ARG_UNUSED(p3);

	int16_t mono[DUVI_PDM_SAMPLES_PER_CH];

	while (true) {
		if (!pdm_running || pdm_dev == NULL) {
			k_msleep(50);
			continue;
		}

		void *buf = NULL;
		uint32_t size = 0U;
		int rc = dmic_read(pdm_dev, 0, &buf, &size, 500);
		if (rc < 0 || buf == NULL) {
			continue;
		}

		size_t frames = size / (DUVI_PDM_CHANNELS * sizeof(int16_t));
		if (frames > DUVI_PDM_SAMPLES_PER_CH) {
			frames = DUVI_PDM_SAMPLES_PER_CH;
		}

		beamform_and_dc_block((const int16_t *)buf, frames, mono);
		k_mem_slab_free(&duvi_pdm_slab, buf);

		if (mic_stream_enabled) {
			duvi_proto_feed_mic_pcm(mono, frames);
		} else if (!speaker_playback_active) {
			bool evaluated = false;
			struct duvi_wake_scores sc = { 0 };
			if (duvi_wake_feed_pcm(mono, frames, &evaluated, &sc) == 0 &&
			    evaluated && sc.triggered) {
				printk("[WAKE] Halo PDM triggered 'hello duvi' (%.2f)\n",
				       (double)sc.hello_duvi);
				duvi_proto_emit_tap("wake:hello_duvi");
				duvi_wake_reset();
			}
		}
	}
}

K_THREAD_DEFINE(duvi_mic_tid, 4096, duvi_mic_worker, NULL, NULL, NULL, 6, 0, 0);
#endif /* CONFIG_AUDIO_DMIC */

#if defined(CONFIG_MAX98357A_AUDIO)
static const struct device *const spk_dev = DEVICE_DT_GET(DT_CHOSEN(zephyr_speaker));
static bool spk_configured;
#endif

#if defined(CONFIG_VIDEO)
#define DUVI_PHOTO_CHUNK_BYTES 240U
static const struct device *const cam_dev = DEVICE_DT_GET(DT_CHOSEN(zephyr_camera));

static void duvi_camera_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);

	if (!device_is_ready(cam_dev)) {
		printk("[HAL-HALO] Camera not ready\n");
		return;
	}

	struct video_format fmt;
	if (video_get_format(cam_dev, VIDEO_EP_OUT, &fmt) != 0) {
		printk("[HAL-HALO] video_get_format failed\n");
		return;
	}

	size_t bsize = (size_t)fmt.pitch * (size_t)fmt.height;
	struct video_buffer *vbuf = video_buffer_alloc(bsize);
	if (vbuf == NULL) {
		printk("[HAL-HALO] video_buffer_alloc(%zu) failed\n", bsize);
		return;
	}

	if (video_enqueue(cam_dev, VIDEO_EP_OUT, vbuf) != 0 ||
	    video_stream_start(cam_dev) != 0) {
		video_buffer_release(vbuf);
		printk("[HAL-HALO] video_stream_start failed\n");
		return;
	}

	struct video_buffer *out_buf = NULL;
	int rc = video_dequeue(cam_dev, VIDEO_EP_OUT, &out_buf, K_MSEC(4000));
	(void)video_stream_stop(cam_dev);

	if (rc == 0 && out_buf != NULL) {
		uint8_t tx[DUVI_MAX_FRAME_LEN];
		size_t total = out_buf->bytesused;
		size_t off = 0U;
		uint16_t seq = 1U;

		while (off < total) {
			size_t chunk = total - off;
			if (chunk > DUVI_PHOTO_CHUNK_BYTES) {
				chunk = DUVI_PHOTO_CHUNK_BYTES;
			}
			int n = duvi_frame_encode(DUVI_MSG_PHOTO_CHUNK, seq++,
						  &out_buf->buffer[off], chunk,
						  tx, sizeof(tx));
			if (n > 0) {
				(void)duvi_hal_ble_send(tx, (size_t)n);
			}
			off += chunk;
		}
		int n = duvi_frame_encode(DUVI_MSG_PHOTO_END, seq, NULL, 0U, tx, sizeof(tx));
		if (n > 0) {
			(void)duvi_hal_ble_send(tx, (size_t)n);
		}
		video_buffer_release(out_buf);
	} else {
		video_buffer_release(vbuf);
		printk("[HAL-HALO] video_dequeue failed (%d)\n", rc);
	}
}

K_WORK_DEFINE(duvi_camera_work, duvi_camera_work_fn);
#endif /* CONFIG_VIDEO */

#if defined(CONFIG_INPUT)
static void duvi_button_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
	duvi_proto_emit_button("single");
}

K_WORK_DEFINE(duvi_button_work, duvi_button_work_fn);

static void duvi_button_cb(struct input_event *evt, void *user_data)
{
	ARG_UNUSED(user_data);
	if (evt->type == INPUT_EV_KEY && evt->value == 1) {
		k_work_submit(&duvi_button_work);
	}
}

INPUT_CALLBACK_DEFINE(DEVICE_DT_GET(DT_CHOSEN(sw0)), duvi_button_cb, NULL);
#endif /* CONFIG_INPUT */

#if defined(CONFIG_SENSOR) && DT_NODE_EXISTS(DT_CHOSEN(zephyr_accel))
static const struct device *const accel_dev = DEVICE_DT_GET(DT_CHOSEN(zephyr_accel));

static void duvi_tap_single_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
	duvi_proto_emit_tap("single");
}

static void duvi_tap_double_work_fn(struct k_work *work)
{
	ARG_UNUSED(work);
	duvi_proto_emit_tap("double");
}

K_WORK_DEFINE(duvi_tap_single_work, duvi_tap_single_work_fn);
K_WORK_DEFINE(duvi_tap_double_work, duvi_tap_double_work_fn);

static void duvi_accel_trig_handler(const struct device *dev,
				    const struct sensor_trigger *trig)
{
	ARG_UNUSED(dev);
	if (trig->type == SENSOR_TRIG_TAP) {
		k_work_submit(&duvi_tap_single_work);
	} else if (trig->type == SENSOR_TRIG_DOUBLE_TAP) {
		k_work_submit(&duvi_tap_double_work);
	}
}

static void duvi_accel_init(void)
{
	if (!device_is_ready(accel_dev)) {
		printk("[HAL-HALO] BMA580 accel not ready\n");
		return;
	}

	struct sensor_value odr = { .val1 = 200, .val2 = 0 };
	(void)sensor_attr_set(accel_dev, SENSOR_CHAN_ACCEL_XYZ,
			      SENSOR_ATTR_SAMPLING_FREQUENCY, &odr);

	struct sensor_trigger strig = {
		.type = SENSOR_TRIG_TAP,
		.chan = SENSOR_CHAN_ACCEL_Z,
	};
	struct sensor_trigger dtrig = {
		.type = SENSOR_TRIG_DOUBLE_TAP,
		.chan = SENSOR_CHAN_ACCEL_Z,
	};
	(void)sensor_trigger_set(accel_dev, &strig, duvi_accel_trig_handler);
	(void)sensor_trigger_set(accel_dev, &dtrig, duvi_accel_trig_handler);
}
#endif /* CONFIG_SENSOR && zephyr_accel */

#if defined(CONFIG_LED_PWM)
static const struct device *const led_dev =
	DEVICE_DT_GET(DT_COMPAT_GET_ANY_STATUS_OKAY(pwm_leds));
#endif

int duvi_hal_init(void)
{
	(void)duvi_wake_init();

#if defined(CONFIG_BT)
	int err = bt_enable(NULL);
	if (err != 0) {
		printk("[HAL-HALO] bt_enable failed (%d)\n", err);
		return err;
	}
	k_work_submit(&duvi_adv_work);
	printk("[HAL-HALO] BLE GATT service 7A230001 ready ('%s')\n",
	       CONFIG_BT_DEVICE_NAME);
#endif

#if defined(CONFIG_AUDIO_DMIC)
	(void)duvi_pdm_start();
#endif

#if defined(CONFIG_SENSOR) && DT_NODE_EXISTS(DT_CHOSEN(zephyr_accel))
	duvi_accel_init();
#endif

	printk("[HAL-HALO] Initialized Duvi OS on physical Halo board\n");
	return 0;
}

uint8_t duvi_hal_capabilities(void)
{
	return 0x07U; /* mic + speaker + camera */
}

int duvi_hal_ble_send(const uint8_t *frame, size_t len)
{
#if defined(CONFIG_BT)
	if (frame == NULL || len == 0U || len > DUVI_MAX_FRAME_LEN) {
		return -EINVAL;
	}
	if (active_conn == NULL || !tx_notify_enabled) {
		return -ENOTCONN;
	}

	uint8_t pkt[DUVI_MAX_FRAME_LEN + 1U];
	pkt[0] = DUVI_BLE_DATA_MARKER;
	memcpy(&pkt[1], frame, len);

	/* duvi_svc.attrs[4] is the TX characteristic value attribute */
	return bt_gatt_notify(active_conn, &duvi_svc.attrs[4], pkt, len + 1U);
#else
	ARG_UNUSED(frame);
	ARG_UNUSED(len);
	return 0;
#endif
}

int duvi_hal_mic_start(void)
{
	mic_stream_enabled = true;
#if defined(CONFIG_AUDIO_DMIC)
	if (!pdm_running) {
		return duvi_pdm_start();
	}
#endif
	return 0;
}

int duvi_hal_mic_stop(void)
{
	mic_stream_enabled = false;
	return 0;
}

int duvi_hal_speaker_start(void)
{
	speaker_playback_active = true;
#if defined(CONFIG_MAX98357A_AUDIO)
	if (!device_is_ready(spk_dev)) {
		return -ENODEV;
	}
	if (!spk_configured) {
		struct max98357a_audio_stream_cfg cfg = {
			.sample_rate = 16000U,
			.bits = 16U,
			.mode = MAX98357A_AUDIO_MONO,
			.is_signed = true,
		};
		int rc = max98357a_audio_configure(spk_dev, &cfg);
		if (rc < 0) {
			return rc;
		}
		(void)max98357a_audio_set_volume(spk_dev, 70U);
		spk_configured = true;
	}
	return max98357a_audio_trigger(spk_dev, MAX98357A_AUDIO_TRIGGER_START);
#else
	return 0;
#endif
}

int duvi_hal_speaker_write(const uint8_t *pcm, size_t len)
{
#if defined(CONFIG_MAX98357A_AUDIO)
	if (pcm == NULL || len == 0U) {
		return -EINVAL;
	}
	size_t written = 0U;
	return max98357a_audio_write(spk_dev, pcm, len, &written, K_MSEC(200));
#else
	ARG_UNUSED(pcm);
	ARG_UNUSED(len);
	return 0;
#endif
}

int duvi_hal_speaker_stop(void)
{
	speaker_playback_active = false;
#if defined(CONFIG_MAX98357A_AUDIO)
	if (device_is_ready(spk_dev)) {
		return max98357a_audio_trigger(spk_dev, MAX98357A_AUDIO_TRIGGER_DRAIN);
	}
#endif
	return 0;
}

int duvi_hal_speaker_clear(void)
{
	speaker_playback_active = false;
#if defined(CONFIG_MAX98357A_AUDIO)
	if (device_is_ready(spk_dev)) {
		return max98357a_audio_trigger(spk_dev, MAX98357A_AUDIO_TRIGGER_STOP);
	}
#endif
	return 0;
}

int duvi_hal_camera_capture(void)
{
#if defined(CONFIG_VIDEO)
	k_work_submit(&duvi_camera_work);
#endif
	return 0;
}

int duvi_hal_battery_read(uint16_t *mv_out, uint8_t *pct_out)
{
#if defined(CONFIG_SENSOR) && DT_NODE_EXISTS(DT_CHOSEN(zephyr_vbat))
	const struct device *vbat = DEVICE_DT_GET(DT_CHOSEN(zephyr_vbat));
	if (device_is_ready(vbat) && sensor_sample_fetch(vbat) == 0) {
		struct sensor_value mv = { 0 };
		struct sensor_value soc = { 0 };
		if (sensor_channel_get(vbat, SENSOR_CHAN_GAUGE_VOLTAGE, &mv) == 0 &&
		    mv_out != NULL) {
			*mv_out = (uint16_t)mv.val1;
		}
		if (sensor_channel_get(vbat, SENSOR_CHAN_GAUGE_STATE_OF_CHARGE, &soc) == 0 &&
		    pct_out != NULL) {
			*pct_out = (uint8_t)soc.val1;
		}
		return 0;
	}
#endif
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
#if defined(CONFIG_LED_PWM)
	if (device_is_ready(led_dev)) {
		(void)led_set_brightness(led_dev, 0U, on ? 60U : 0U);
	}
#else
	ARG_UNUSED(on);
#endif
}

void duvi_hal_run_sim(void)
{
	/* No-op on physical Halo hardware */
}
