/* SPDX-License-Identifier: Apache-2.0 */
#ifndef DUVI_WAKE_WORD_H_
#define DUVI_WAKE_WORD_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define DUVI_WAKE_WINDOW_SAMPLES 16000U

struct duvi_wake_scores {
	float silence;
	float other;
	float hello_duvi;
	bool triggered;
};

int duvi_wake_init(void);

/* Evaluate a 1.0 s (16000-sample @ 16 kHz) mono int16 PCM window on TFLite Micro. */
int duvi_wake_eval_window(const int16_t *pcm, size_t num_samples,
			  struct duvi_wake_scores *out_scores);

/* Feed streaming audio into rolling 1.0 s buffer; sets out_scores when a stride fires. */
int duvi_wake_feed_pcm(const int16_t *pcm, size_t num_samples,
		       bool *out_evaluated, struct duvi_wake_scores *out_scores);

void duvi_wake_reset(void);

#ifdef __cplusplus
}
#endif

#endif /* DUVI_WAKE_WORD_H_ */
