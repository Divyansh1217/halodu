/* SPDX-License-Identifier: Apache-2.0 */
#include "duvi_proto.h"
#include "duvi_hal.h"

#include <string.h>

#define DUVI_MIC_SILENCE_TIMEOUT_SAMPLES (16000U * 5U) /* 5.0 s at 16 kHz */
#define DUVI_MIC_VAD_PEAK_THRESH 80

static enum duvi_mode current_mode = DUVI_MODE_IDLE;
static size_t mic_silence_samples = 0U;

uint16_t duvi_crc16(const uint8_t *data, size_t len)
{
	uint16_t crc = 0xFFFFU;

	for (size_t i = 0; i < len; i++) {
		crc ^= (uint16_t)data[i] << 8;
		for (int b = 0; b < 8; b++) {
			if ((crc & 0x8000U) != 0U) {
				crc = (uint16_t)((crc << 1) ^ 0x1021U);
			} else {
				crc = (uint16_t)(crc << 1);
			}
		}
	}
	return crc;
}

int duvi_frame_encode(uint8_t kind, uint16_t seq, const uint8_t *payload,
		      size_t payload_len, uint8_t *out, size_t out_cap)
{
	size_t total = DUVI_FRAME_MIN_LEN + payload_len;

	if (total > out_cap || total > DUVI_MAX_FRAME_LEN) {
		return -1;
	}

	out[0] = DUVI_PROTO_VERSION;
	out[1] = kind;
	out[2] = (uint8_t)(seq & 0xFFU);
	out[3] = (uint8_t)((seq >> 8) & 0xFFU);
	out[4] = (uint8_t)(payload_len & 0xFFU);
	out[5] = (uint8_t)((payload_len >> 8) & 0xFFU);

	if (payload_len > 0U && payload != NULL) {
		memcpy(&out[6], payload, payload_len);
	}

	uint16_t crc = duvi_crc16(out, DUVI_FRAME_HEADER_LEN + payload_len);
	out[6 + payload_len] = (uint8_t)(crc & 0xFFU);
	out[7 + payload_len] = (uint8_t)((crc >> 8) & 0xFFU);

	return (int)total;
}

int duvi_frame_decode(const uint8_t *raw, size_t raw_len, uint8_t *out_kind,
		      uint16_t *out_seq, const uint8_t **out_payload,
		      size_t *out_payload_len)
{
	if (raw == NULL || raw_len < DUVI_FRAME_MIN_LEN) {
		return -1;
	}

	uint8_t ver = raw[0];
	uint8_t kind = raw[1];
	uint16_t seq = (uint16_t)raw[2] | ((uint16_t)raw[3] << 8);
	uint16_t len = (uint16_t)raw[4] | ((uint16_t)raw[5] << 8);

	if (ver != DUVI_PROTO_VERSION) {
		return -(int)DUVI_ERR_BAD_VERSION;
	}
	if (raw_len != DUVI_FRAME_MIN_LEN + (size_t)len) {
		return -1;
	}

	uint16_t got_crc = (uint16_t)raw[6 + len] | ((uint16_t)raw[7 + len] << 8);
	uint16_t want_crc = duvi_crc16(raw, DUVI_FRAME_HEADER_LEN + (size_t)len);
	if (got_crc != want_crc) {
		*out_seq = seq;
		return -(int)DUVI_ERR_BAD_CRC;
	}

	*out_kind = kind;
	*out_seq = seq;
	*out_payload = &raw[6];
	*out_payload_len = len;
	return 0;
}

static void send_reply(uint8_t kind, uint16_t seq, const uint8_t *payload, size_t len)
{
	uint8_t buf[DUVI_MAX_FRAME_LEN];
	int frame_len = duvi_frame_encode(kind, seq, payload, len, buf, sizeof(buf));

	if (frame_len > 0) {
		(void)duvi_hal_ble_send(buf, (size_t)frame_len);
	}
}

static void send_error(uint16_t seq, uint8_t code, const char *msg)
{
	uint8_t buf[96];
	size_t msg_len = strlen(msg);

	if (1U + msg_len > sizeof(buf)) {
		msg_len = sizeof(buf) - 1U;
	}
	buf[0] = code;
	memcpy(&buf[1], msg, msg_len);
	send_reply(DUVI_MSG_ERROR, seq, buf, 1U + msg_len);
}

void duvi_proto_init(void)
{
	current_mode = DUVI_MODE_IDLE;
	mic_silence_samples = 0U;
}

enum duvi_mode duvi_proto_mode(void)
{
	return current_mode;
}

void duvi_proto_feed_mic_pcm(const int16_t *pcm, size_t num_samples)
{
	if (current_mode != DUVI_MODE_MIC || pcm == NULL || num_samples == 0U) {
		return;
	}

	int32_t sum = 0;
	for (size_t i = 0U; i < num_samples; i++) {
		sum += pcm[i];
	}
	int32_t mean = sum / (int32_t)num_samples;
	int32_t peak_dev = 0;
	for (size_t i = 0U; i < num_samples; i++) {
		int32_t d = pcm[i] - mean;
		if (d < 0) {
			d = -d;
		}
		if (d > peak_dev) {
			peak_dev = d;
		}
	}

	if (peak_dev >= DUVI_MIC_VAD_PEAK_THRESH) {
		mic_silence_samples = 0U;
		return;
	}

	mic_silence_samples += num_samples;
	if (mic_silence_samples >= DUVI_MIC_SILENCE_TIMEOUT_SAMPLES) {
		uint8_t idle_state = (uint8_t)DUVI_MODE_IDLE;
		mic_silence_samples = 0U;
		(void)duvi_hal_mic_stop();
		duvi_hal_led_set(false);
		current_mode = DUVI_MODE_IDLE;
		send_reply(DUVI_MSG_STATE, 0U, &idle_state, 1U);
	}
}

void duvi_proto_handle_rx(const uint8_t *raw, size_t len)
{
	uint8_t kind = 0U;
	uint16_t seq = 0U;
	const uint8_t *payload = NULL;
	size_t payload_len = 0U;

	int rc = duvi_frame_decode(raw, len, &kind, &seq, &payload, &payload_len);
	if (rc == -(int)DUVI_ERR_BAD_VERSION) {
		send_error(0U, DUVI_ERR_BAD_VERSION, "unsupported version");
		return;
	}
	if (rc == -(int)DUVI_ERR_BAD_CRC) {
		send_error(seq, DUVI_ERR_BAD_CRC, "bad CRC");
		return;
	}
	if (rc < 0) {
		return;
	}

	switch (kind) {
	case DUVI_MSG_HELLO: {
		uint8_t ack_payload[16];
		size_t copy_len = payload_len;
		uint16_t mv = 0U;
		uint8_t pct = 0U;

		if (1U + copy_len > sizeof(ack_payload)) {
			copy_len = sizeof(ack_payload) - 1U;
		}
		ack_payload[0] = DUVI_PROTO_VERSION;
		if (copy_len > 0U) {
			memcpy(&ack_payload[1], payload, copy_len);
		}
		send_reply(DUVI_MSG_HELLO_ACK, seq, ack_payload, 1U + copy_len);
		if (duvi_hal_battery_read(&mv, &pct) == 0) {
			duvi_proto_emit_battery(pct);
		}
		break;
	}
	case DUVI_MSG_START_MIC:
		mic_silence_samples = 0U;
		(void)duvi_hal_mic_start();
		duvi_hal_led_set(true);
		current_mode = DUVI_MODE_MIC;
		send_reply(DUVI_MSG_ACK, seq, NULL, 0U);
		break;
	case DUVI_MSG_STOP_MIC:
		mic_silence_samples = 0U;
		(void)duvi_hal_mic_stop();
		duvi_hal_led_set(false);
		current_mode = DUVI_MODE_IDLE;
		send_reply(DUVI_MSG_ACK, seq, NULL, 0U);
		break;
	case DUVI_MSG_PLAY_START:
		(void)duvi_hal_speaker_start();
		current_mode = DUVI_MODE_PLAY;
		send_reply(DUVI_MSG_ACK, seq, NULL, 0U);
		break;
	case DUVI_MSG_AUDIO_DATA:
		(void)duvi_hal_speaker_write(payload, payload_len);
		break;
	case DUVI_MSG_PLAY_STOP:
		(void)duvi_hal_speaker_stop();
		current_mode = DUVI_MODE_IDLE;
		send_reply(DUVI_MSG_ACK, seq, NULL, 0U);
		break;
	case DUVI_MSG_PLAY_CLEAR:
		(void)duvi_hal_speaker_clear();
		current_mode = DUVI_MODE_IDLE;
		send_reply(DUVI_MSG_ACK, seq, NULL, 0U);
		break;
	case DUVI_MSG_CAPTURE:
		(void)duvi_hal_camera_capture();
		current_mode = DUVI_MODE_CAPTURE;
		send_reply(DUVI_MSG_ACK, seq, NULL, 0U);
		break;
	case DUVI_MSG_PING:
		send_reply(DUVI_MSG_PONG, seq, payload, payload_len);
		break;
	default:
		send_error(seq, DUVI_ERR_UNKNOWN_TYPE, "unknown type");
		break;
	}
}

void duvi_proto_emit_button(const char *kind)
{
	send_reply(DUVI_MSG_EVENT_BUTTON, 0U, (const uint8_t *)kind, strlen(kind));
}

void duvi_proto_emit_tap(const char *kind)
{
	send_reply(DUVI_MSG_EVENT_TAP, 0U, (const uint8_t *)kind, strlen(kind));
}

void duvi_proto_emit_battery(uint8_t pct)
{
	send_reply(DUVI_MSG_BATTERY, 0U, &pct, 1U);
}
