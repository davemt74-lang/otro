#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#ifdef VP3_BENCH_HOST_TEST
#include "fake_platform.h"
#else
#include "esp_err.h"
#endif

#define BENCH_AUDIO_CHUNK_SAMPLES 160u
#define BENCH_TONE_SAMPLES 8000u

typedef struct {
    bool ram;
    bool adc;
    bool dac;
    bool i2s_rx;
    bool i2s_tx;
    bool adc_attempted;
    bool dac_attempted;
    bool rx_attempted;
    bool tx_attempted;
} bench_audio_diagnostics_t;

/* Never starts an I2S channel or records/plays samples during initialization. */
int16_t *bench_audio_init(bench_audio_diagnostics_t *diagnostics);
esp_err_t bench_audio_record_begin(void);
esp_err_t bench_audio_play_begin(void);
/* Calls block for at most 20 ms per I2S transaction. */
esp_err_t bench_audio_read(int16_t *mono, size_t capacity, size_t *samples);
esp_err_t bench_audio_write(const int16_t *mono, size_t samples, size_t *written);
/* Amplifier off first, then RX/TX disable; no drain that could replay later. */
esp_err_t bench_audio_quiesce(void);
void bench_audio_tone(int16_t *mono, size_t samples, size_t offset);
