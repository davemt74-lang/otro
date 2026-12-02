#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define BENCH_PROTOCOL "vp3.audio-bench.v1"
#define BENCH_BOARD_ID "espressif.lyrat-mini.1_2"
#define BENCH_FIRMWARE_VERSION "0.1.0"
#define BENCH_LINE_MAX 1024u
#define BENCH_OUTPUT_MAX 4096u
#define BENCH_ID_MAX 64u
#define BENCH_RECORD_MAX_MS 5000u
#define BENCH_SAMPLE_RATE 16000u
#define BENCH_SAMPLE_CAPACITY (BENCH_SAMPLE_RATE * BENCH_RECORD_MAX_MS / 1000u)

typedef enum {
    BENCH_CMD_INVALID, BENCH_CMD_HELLO, BENCH_CMD_STATUS, BENCH_CMD_RECORD,
    BENCH_CMD_STOP, BENCH_CMD_PLAY, BENCH_CMD_TONE, BENCH_CMD_CANCEL, BENCH_CMD_CLEAR
} bench_command_t;

typedef struct {
    char id[BENCH_ID_MAX + 1];
    char command_name[16];
    char boot_id[33];
    bench_command_t command;
    uint32_t sequence;
    uint32_t duration_ms;
    const char *error_code;
    const char *error_message;
} bench_request_t;

/* Only flat, printable-ASCII JSON is accepted; no nested parser stack growth. */
bool bench_parse_request(const char *line, size_t length, bench_request_t *request);
bool bench_command_mutates(bench_command_t command);
/* Consumes one valid sequence, including requests later rejected by audio state. */
bool bench_fence_request(bench_request_t *request, const char *boot_id, uint32_t *last_sequence);
