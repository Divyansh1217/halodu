/* SPDX-License-Identifier: Apache-2.0 */
#include "wake_word.h"
#include "wake_word_model.h"

#include <math.h>
#include <string.h>

#include <arm_math.h>
#include <zephyr/sys/printk.h>

#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/schema/schema_generated.h"

namespace {

constexpr uint32_t kSampleRate = 16000U;
constexpr uint32_t kFrameLen = 512U;
constexpr uint32_t kFrameStep = 320U;
constexpr uint32_t kNumFrames = 49U;
constexpr uint32_t kNumFftBins = 257U; /* kFrameLen / 2 + 1 */
constexpr uint32_t kNumMelBins = 32U;
constexpr uint32_t kStreamStrideSamples = 480U; /* 30 ms step */
constexpr size_t kSlidingWindowSize = 7U; /* 210 ms moving average */
constexpr size_t kWakeCooldownSamples = 24000U; /* 1.5 s refractory cooldown */
constexpr float kWakeThreshold = 0.60f;
constexpr float kNormMean = -3.9999f;
constexpr float kNormStd = 4.9875f;
constexpr float kRmsGate = 35.0f;
constexpr float kPi = 3.14159265358979323846f;

constexpr size_t kTensorArenaSize = 48U * 1024U;
uint8_t tensor_arena[kTensorArenaSize] __aligned(16);

float hann_window[kFrameLen];
float mel_fb[kNumMelBins][kNumFftBins];
float fft_in[kFrameLen];
float fft_out[kFrameLen];
float log_mel[kNumFrames * kNumMelBins];

int16_t ring_pcm[DUVI_WAKE_WINDOW_SAMPLES];
size_t ring_fill = 0U;
size_t since_eval = 0U;
size_t cooldown_samples = 0U;
float prob_history[kSlidingWindowSize];
size_t prob_fill = 0U;
size_t prob_cursor = 0U;
float prob_sum = 0.0f;

arm_rfft_fast_instance_f32 rfft_inst;

tflite::MicroMutableOpResolver<6> *resolver_ptr = nullptr;
tflite::MicroInterpreter *interpreter_ptr = nullptr;
TfLiteTensor *input_tensor = nullptr;
TfLiteTensor *output_tensor = nullptr;
bool wake_ready = false;

static float hz_to_mel(float hz)
{
	return 2595.0f * log10f(1.0f + hz / 700.0f);
}

static float mel_to_hz(float mel)
{
	return 700.0f * (powf(10.0f, mel / 2595.0f) - 1.0f);
}

static void init_dsp_tables(void)
{
	for (uint32_t n = 0; n < kFrameLen; n++) {
		hann_window[n] = 0.5f * (1.0f - cosf((2.0f * kPi * (float)n) / (float)kFrameLen));
	}

	const float mel_min = hz_to_mel(80.0f);
	const float mel_max = hz_to_mel(7600.0f);
	int bins[kNumMelBins + 2];
	for (uint32_t i = 0; i < kNumMelBins + 2; i++) {
		float mel = mel_min + ((mel_max - mel_min) * (float)i) / (float)(kNumMelBins + 1U);
		float hz = mel_to_hz(mel);
		bins[i] = (int)floorf(((float)(kFrameLen + 1U) * hz) / (float)kSampleRate);
	}

	memset(mel_fb, 0, sizeof(mel_fb));
	for (uint32_t m = 0; m < kNumMelBins; m++) {
		int left = bins[m];
		int center = bins[m + 1];
		int right = bins[m + 2];
		if (center <= left) {
			center = left + 1;
		}
		if (right <= center) {
			right = center + 1;
		}
		for (int k = left; k < center; k++) {
			if (k >= 0 && k < (int)kNumFftBins) {
				mel_fb[m][k] = (float)(k - left) / (float)(center - left);
			}
		}
		for (int k = center; k < right; k++) {
			if (k >= 0 && k < (int)kNumFftBins) {
				mel_fb[m][k] = (float)(right - k) / (float)(right - center);
			}
		}
	}

	arm_rfft_fast_init_f32(&rfft_inst, kFrameLen);
}

} /* namespace */

int duvi_wake_init(void)
{
	if (wake_ready) {
		return 0;
	}

	init_dsp_tables();
	duvi_wake_reset();

	const tflite::Model *model = tflite::GetModel(g_hello_duvi_model);
	if (model->version() != TFLITE_SCHEMA_VERSION) {
		printk("[WAKE] TFLite schema mismatch (%lu != %d)\n",
		       (unsigned long)model->version(), TFLITE_SCHEMA_VERSION);
		return -1;
	}

	static tflite::MicroMutableOpResolver<6> op_resolver;
#ifdef CONFIG_ARM_ETHOS_U
	op_resolver.AddEthosU();
#endif
	op_resolver.AddConv2D();
	op_resolver.AddDepthwiseConv2D();
	op_resolver.AddAveragePool2D();
	op_resolver.AddFullyConnected();
	op_resolver.AddSoftmax();
	resolver_ptr = &op_resolver;

	static tflite::MicroInterpreter static_interpreter(
		model, *resolver_ptr, tensor_arena, kTensorArenaSize);
	interpreter_ptr = &static_interpreter;

	if (interpreter_ptr->AllocateTensors() != kTfLiteOk) {
		printk("[WAKE] AllocateTensors failed\n");
		return -1;
	}

	input_tensor = interpreter_ptr->input(0);
	output_tensor = interpreter_ptr->output(0);
	if (!input_tensor || !output_tensor) {
		return -1;
	}

	wake_ready = true;
	printk("[WAKE] Initialized 'hello duvi' DS-CNN (%u bytes, arena=%zu/%zu B)\n",
	       g_hello_duvi_model_len, interpreter_ptr->arena_used_bytes(), kTensorArenaSize);
	return 0;
}

void duvi_wake_reset(void)
{
	memset(ring_pcm, 0, sizeof(ring_pcm));
	ring_fill = 0U;
	since_eval = 0U;
	cooldown_samples = 0U;
	memset(prob_history, 0, sizeof(prob_history));
	prob_fill = 0U;
	prob_cursor = 0U;
	prob_sum = 0.0f;
}

int duvi_wake_eval_window(const int16_t *pcm, size_t num_samples,
			  struct duvi_wake_scores *out_scores)
{
	if (!wake_ready || !pcm || !out_scores || num_samples == 0U) {
		return -1;
	}

	/* Fast DSP silence/VAD gate: reject pure silence or dead-quiet room floor
	 * before normalizing or burning CPU/NPU cycles. */
	double dc_sum = 0.0;
	for (size_t i = 0U; i < num_samples; i++) {
		dc_sum += (double)pcm[i];
	}
	float dc_mean = (float)(dc_sum / (double)num_samples);
	double ac_sq = 0.0;
	float peak_dev = 0.0f;
	for (size_t i = 0U; i < num_samples; i++) {
		float d = fabsf((float)pcm[i] - dc_mean);
		ac_sq += (double)(d * d);
		if (d > peak_dev) {
			peak_dev = d;
		}
	}
	float ac_rms = sqrtf((float)(ac_sq / (double)num_samples));
	if (ac_rms < kRmsGate || peak_dev < 120.0f) {
		out_scores->silence = 1.0f;
		out_scores->other = 0.0f;
		out_scores->hello_duvi = 0.0f;
		out_scores->triggered = false;
		return 0;
	}

	/* Compute 49x32 log-mel spectrogram with per-frame DC removal */
	for (uint32_t f = 0; f < kNumFrames; f++) {
		uint32_t start = f * kFrameStep;
		float fmean = 0.0f;
		for (uint32_t n = 0; n < kFrameLen; n++) {
			size_t idx = start + n;
			float raw = (idx < num_samples) ? ((float)pcm[idx] / 32768.0f) : 0.0f;
			fft_in[n] = raw;
			fmean += raw;
		}
		fmean /= (float)kFrameLen;
		for (uint32_t n = 0; n < kFrameLen; n++) {
			fft_in[n] = (fft_in[n] - fmean) * hann_window[n];
		}

		arm_rfft_fast_f32(&rfft_inst, fft_in, fft_out, 0);

		for (uint32_t m = 0; m < kNumMelBins; m++) {
			/* Bin 0 (DC) at fft_out[0], Nyquist (256) at fft_out[1] */
			float energy = (fft_out[0] * fft_out[0]) * mel_fb[m][0] +
				       (fft_out[1] * fft_out[1]) * mel_fb[m][256];
			for (uint32_t k = 1; k < 256U; k++) {
				float re = fft_out[2U * k];
				float im = fft_out[2U * k + 1U];
				energy += (re * re + im * im) * mel_fb[m][k];
			}
			log_mel[f * kNumMelBins + m] = logf(energy + 1e-6f);
		}
	}

	const uint32_t total = kNumFrames * kNumMelBins;
	const float in_scale = input_tensor->params.scale;
	const int32_t in_zp = input_tensor->params.zero_point;
	int8_t *in_q = input_tensor->data.int8;

	for (uint32_t i = 0; i < total; i++) {
		float norm = (log_mel[i] - kNormMean) / (kNormStd + 1e-5f);
		int32_t q = (int32_t)lroundf(norm / in_scale) + in_zp;
		if (q < -128) {
			q = -128;
		} else if (q > 127) {
			q = 127;
		}
		in_q[i] = (int8_t)q;
	}

	if (interpreter_ptr->Invoke() != kTfLiteOk) {
		return -1;
	}

	const float out_scale = output_tensor->params.scale;
	const int32_t out_zp = output_tensor->params.zero_point;
	const int8_t *out_q = output_tensor->data.int8;

	out_scores->silence = (float)(out_q[0] - out_zp) * out_scale;
	out_scores->other = (float)(out_q[1] - out_zp) * out_scale;
	out_scores->hello_duvi = (float)(out_q[2] - out_zp) * out_scale;
	out_scores->triggered = (out_scores->hello_duvi >= kWakeThreshold);
	return 0;
}

int duvi_wake_feed_pcm(const int16_t *pcm, size_t num_samples,
		       bool *out_evaluated, struct duvi_wake_scores *out_scores)
{
	if (!wake_ready || !pcm) {
		return -1;
	}
	if (out_evaluated) {
		*out_evaluated = false;
	}

	size_t pos = 0U;
	while (pos < num_samples) {
		size_t take = num_samples - pos;
		if (take > DUVI_WAKE_WINDOW_SAMPLES) {
			take = DUVI_WAKE_WINDOW_SAMPLES;
		}
		if (ring_fill + take <= DUVI_WAKE_WINDOW_SAMPLES) {
			memcpy(&ring_pcm[ring_fill], &pcm[pos], take * sizeof(int16_t));
			ring_fill += take;
		} else {
			size_t drop = (ring_fill + take) - DUVI_WAKE_WINDOW_SAMPLES;
			memmove(ring_pcm, &ring_pcm[drop],
				(ring_fill - drop) * sizeof(int16_t));
			ring_fill -= drop;
			memcpy(&ring_pcm[ring_fill], &pcm[pos], take * sizeof(int16_t));
			ring_fill += take;
		}
		pos += take;
		if (cooldown_samples > 0U) {
			cooldown_samples = (take >= cooldown_samples) ? 0U : (cooldown_samples - take);
			continue;
		}
		since_eval += take;

		if (ring_fill == DUVI_WAKE_WINDOW_SAMPLES && since_eval >= kStreamStrideSamples) {
			struct duvi_wake_scores sc = { 0 };
			since_eval = 0U;
			if (duvi_wake_eval_window(ring_pcm, DUVI_WAKE_WINDOW_SAMPLES, &sc) == 0) {
				if (prob_fill < kSlidingWindowSize) {
					prob_history[prob_cursor] = sc.hello_duvi;
					prob_sum += sc.hello_duvi;
					prob_fill++;
				} else {
					prob_sum -= prob_history[prob_cursor];
					prob_history[prob_cursor] = sc.hello_duvi;
					prob_sum += sc.hello_duvi;
				}
				prob_cursor = (prob_cursor + 1U) % kSlidingWindowSize;
				float avg_prob = (prob_fill == kSlidingWindowSize) ?
					(prob_sum / (float)kSlidingWindowSize) : 0.0f;
				bool triggered = (prob_fill == kSlidingWindowSize) &&
					(avg_prob >= kWakeThreshold) &&
					(sc.hello_duvi > sc.other);
				if (out_evaluated) {
					*out_evaluated = true;
				}
				if (out_scores) {
					*out_scores = sc;
					out_scores->triggered = triggered;
				}
				if (triggered) {
					/* Clear sliding window + hold 1.5s cooldown so one utterance triggers once */
					memset(ring_pcm, 0, sizeof(ring_pcm));
					ring_fill = 0U;
					since_eval = 0U;
					memset(prob_history, 0, sizeof(prob_history));
					prob_fill = 0U;
					prob_cursor = 0U;
					prob_sum = 0.0f;
					cooldown_samples = kWakeCooldownSamples;
				}
			}
		}
	}
	return 0;
}
