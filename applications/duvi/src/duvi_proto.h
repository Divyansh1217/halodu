/* SPDX-License-Identifier: Apache-2.0 */
#ifndef DUVI_PROTO_H_
#define DUVI_PROTO_H_

#include <stddef.h>
#include <stdint.h>

#define DUVI_PROTO_VERSION 0x01U
#define DUVI_FRAME_HEADER_LEN 6U
#define DUVI_FRAME_CRC_LEN 2U
#define DUVI_FRAME_MIN_LEN (DUVI_FRAME_HEADER_LEN + DUVI_FRAME_CRC_LEN)
#define DUVI_MAX_FRAME_LEN 511U

/* Message types (duvi_eyewear_protocol_v1.md section 4.1) */
#define DUVI_MSG_HELLO        0x01U
#define DUVI_MSG_HELLO_ACK    0x02U
#define DUVI_MSG_ACK          0x03U
#define DUVI_MSG_ERROR        0x04U
#define DUVI_MSG_START_MIC    0x10U
#define DUVI_MSG_STOP_MIC     0x11U
#define DUVI_MSG_MIC_DATA     0x12U
#define DUVI_MSG_PLAY_START   0x20U
#define DUVI_MSG_AUDIO_DATA   0x21U
#define DUVI_MSG_PLAY_STOP    0x22U
#define DUVI_MSG_PLAY_CLEAR   0x23U
#define DUVI_MSG_CAPTURE      0x30U
#define DUVI_MSG_PHOTO_CHUNK  0x31U
#define DUVI_MSG_PHOTO_END    0x32U
#define DUVI_MSG_EVENT_BUTTON 0x40U
#define DUVI_MSG_EVENT_TAP    0x41U
#define DUVI_MSG_BATTERY      0x42U
#define DUVI_MSG_PING         0x50U
#define DUVI_MSG_PONG         0x51U
#define DUVI_MSG_STATE        0x60U

/* Error codes (duvi_eyewear_protocol_v1.md section 11) */
#define DUVI_ERR_BAD_VERSION  0x01U
#define DUVI_ERR_BAD_CRC      0x02U
#define DUVI_ERR_TOO_LARGE    0x03U
#define DUVI_ERR_UNKNOWN_TYPE 0x04U

enum duvi_mode {
	DUVI_MODE_IDLE = 0,
	DUVI_MODE_MIC,
	DUVI_MODE_PLAY,
	DUVI_MODE_CAPTURE,
};

uint16_t duvi_crc16(const uint8_t *data, size_t len);
int duvi_frame_encode(uint8_t kind, uint16_t seq, const uint8_t *payload,
		      size_t payload_len, uint8_t *out, size_t out_cap);
int duvi_frame_decode(const uint8_t *raw, size_t raw_len, uint8_t *out_kind,
		      uint16_t *out_seq, const uint8_t **out_payload,
		      size_t *out_payload_len);

void duvi_proto_init(void);
enum duvi_mode duvi_proto_mode(void);
void duvi_proto_feed_mic_pcm(const int16_t *pcm, size_t num_samples);
void duvi_proto_handle_rx(const uint8_t *raw, size_t len);
void duvi_proto_emit_button(const char *kind);
void duvi_proto_emit_tap(const char *kind);
void duvi_proto_emit_battery(uint8_t pct);

#endif /* DUVI_PROTO_H_ */
