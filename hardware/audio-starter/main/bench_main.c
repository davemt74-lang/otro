#include "bench_audio.h"
#include "bench_protocol.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "cJSON.h"
#ifdef VP3_BENCH_HOST_TEST
#include "fake_platform.h"
#else
#include "bootloader_random.h"
#include "driver/uart.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"
#include "nvs_flash.h"
#endif

typedef enum { STATE_IDLE, STATE_RECORDING, STATE_PLAYING, STATE_TONE, STATE_STOPPING, STATE_ERROR } bench_state_t;

/* One task owns all state, UART responses, and I2S calls. No audio job queue can
 * start a delayed record/play after Stop or Cancel. Each loop reads commands
 * before one bounded audio chunk. ISR only sets the RX overflow flag. */
static bench_state_t state = STATE_ERROR;
static bench_audio_diagnostics_t diagnostics;
static bool identity_ready;
static bool fatal_error;
static bool operation_started;
static bool defer_start;
static bool cancel_requested;
static char device_id[39];
static char boot_id[33];
static char operation_id[BENCH_ID_MAX + 1];
static uint32_t last_sequence;
static int16_t *clip;
static size_t recorded_samples;
static size_t target_samples;
static size_t play_position;
static size_t drain_samples;
static int64_t operation_deadline_us;
static const char *last_error_code;
static const char *last_error_message;
static QueueHandle_t uart_events;

static const char *state_name(void)
{
    static const char *names[] = {"idle", "recording", "playing", "tone", "stopping", "error"};
    return names[state];
}

static void clear_clip(void)
{
    if (clip) memset(clip, 0, BENCH_SAMPLE_CAPACITY * sizeof(int16_t));
    recorded_samples = 0;
}

static void latch_error(const char *code, const char *message)
{
    fatal_error = true;
    last_error_code = code;
    last_error_message = message;
    state = STATE_ERROR;
}

static cJSON *error_json(const char *code, const char *message)
{
    if (!code) return cJSON_CreateNull();
    cJSON *error = cJSON_CreateObject();
    cJSON_AddStringToObject(error, "code", code);
    cJSON_AddStringToObject(error, "message", message);
    return error;
}

static cJSON *status_json(void)
{
    cJSON *status = cJSON_CreateObject();
    cJSON_AddStringToObject(status, "board_id", BENCH_BOARD_ID);
    cJSON_AddStringToObject(status, "firmware_version", BENCH_FIRMWARE_VERSION);
    if (identity_ready) cJSON_AddStringToObject(status, "device_id", device_id);
    else cJSON_AddNullToObject(status, "device_id");
    cJSON_AddStringToObject(status, "boot_id", boot_id);
    cJSON_AddStringToObject(status, "state", state_name());
    if (operation_id[0]) cJSON_AddStringToObject(status, "operation_id", operation_id);
    else cJSON_AddNullToObject(status, "operation_id");
    cJSON_AddNumberToObject(status, "last_command_sequence", last_sequence);
    cJSON_AddNumberToObject(status, "recorded_samples", recorded_samples);
    cJSON_AddNumberToObject(status, "recorded_bytes", recorded_samples * sizeof(int16_t));
    cJSON_AddNumberToObject(status, "sample_rate_hz", BENCH_SAMPLE_RATE);
    cJSON_AddNumberToObject(status, "sample_bits", 16);
    cJSON_AddNumberToObject(status, "channels", 1);
    cJSON_AddNumberToObject(status, "max_record_ms", BENCH_RECORD_MAX_MS);
    cJSON_AddBoolToObject(status, "recording_available", state == STATE_IDLE && recorded_samples > 0);
    cJSON *components = cJSON_AddObjectToObject(status, "components");
    cJSON_AddStringToObject(components, "identity", identity_ready ? "ready" : "error");
    cJSON_AddStringToObject(components, "ram", diagnostics.ram ? "ready" : "error");
    cJSON_AddStringToObject(components, "adc", diagnostics.adc ? "ready" : diagnostics.adc_attempted ? "error" : "unavailable");
    cJSON_AddStringToObject(components, "dac", diagnostics.dac ? "ready" : diagnostics.dac_attempted ? "error" : "unavailable");
    cJSON_AddStringToObject(components, "i2s_rx", diagnostics.i2s_rx ? "ready" : diagnostics.rx_attempted ? "error" : "unavailable");
    cJSON_AddStringToObject(components, "i2s_tx", diagnostics.i2s_tx ? "ready" : diagnostics.tx_attempted ? "error" : "unavailable");
    cJSON_AddItemToObject(status, "last_error", error_json(last_error_code, last_error_message));
    return status;
}

static void emit(cJSON *message)
{
    static char output[BENCH_OUTPUT_MAX + 2];
    bool encoded = message && cJSON_PrintPreallocated(message, output, BENCH_OUTPUT_MAX, false);
    cJSON_Delete(message);
    if (!encoded) {
        bench_audio_quiesce();
        clear_clip();
        operation_id[0] = '\0';
        latch_error("OUTPUT_FAILURE", "Unable to encode diagnostics; reset the board");
        return;
    }
    size_t length = strlen(output);
    output[length++] = '\n';
    if (uart_write_bytes(UART_NUM_0, output, length) != (int)length) {
        bench_audio_quiesce();
        clear_clip();
        operation_id[0] = '\0';
        latch_error("UART_FAILURE", "Serial output failed; reset the board");
    }
}

static void respond(const bench_request_t *request, const char *code, const char *message)
{
    cJSON *response = cJSON_CreateObject();
    cJSON_AddStringToObject(response, "protocol", BENCH_PROTOCOL);
    cJSON_AddStringToObject(response, "type", "response");
    if (request && request->id[0]) cJSON_AddStringToObject(response, "id", request->id);
    else cJSON_AddNullToObject(response, "id");
    if (request && request->command_name[0]) cJSON_AddStringToObject(response, "command", request->command_name);
    else cJSON_AddNullToObject(response, "command");
    cJSON_AddStringToObject(response, "boot_id", boot_id);
    cJSON_AddBoolToObject(response, "ok", code == NULL);
    cJSON_AddItemToObject(response, "error", error_json(code, message));
    cJSON_AddItemToObject(response, "status", status_json());
    emit(response);
}

static void event(const char *name, const char *id)
{
    cJSON *message = cJSON_CreateObject();
    cJSON_AddStringToObject(message, "protocol", BENCH_PROTOCOL);
    cJSON_AddStringToObject(message, "type", "event");
    cJSON_AddStringToObject(message, "event", name);
    cJSON_AddStringToObject(message, "boot_id", boot_id);
    cJSON_AddStringToObject(message, "operation_id", id);
    cJSON_AddItemToObject(message, "status", status_json());
    emit(message);
}

static void finish_operation(const char *reason, const char *error_code, const char *error_message)
{
    char finished_id[sizeof(operation_id)];
    strcpy(finished_id, operation_id);
    esp_err_t quiet = bench_audio_quiesce();
    operation_id[0] = '\0';
    operation_started = false;
    defer_start = true;
    if (error_code || quiet != ESP_OK) {
        clear_clip();
        latch_error(error_code ? error_code : "QUIESCE_FAILED",
                    error_message ? error_message : "Audio shutdown verification failed; reset the board");
        reason = "error";
    } else {
        if (cancel_requested) clear_clip();
        state = fatal_error ? STATE_ERROR : STATE_IDLE;
    }
    cancel_requested = false;
    if (finished_id[0]) event(reason, finished_id);
}

static void handle_request(const char *line, size_t length)
{
    bench_request_t request;
    if (!bench_parse_request(line, length, &request) || !bench_fence_request(&request, boot_id, &last_sequence)) {
        respond(&request, request.error_code, request.error_message);
        return;
    }
    if (request.command == BENCH_CMD_HELLO || request.command == BENCH_CMD_STATUS) {
        respond(&request, NULL, NULL);
        return;
    }
    if (request.command == BENCH_CMD_STOP || request.command == BENCH_CMD_CANCEL) {
        bool cancel = request.command == BENCH_CMD_CANCEL;
        if (operation_id[0]) {
            cancel_requested |= cancel;
            state = STATE_STOPPING;
            /* ACK explicitly does not claim hardware has stopped. The next
             * loop iteration shuts down and emits the terminal operation id. */
            respond(&request, NULL, NULL);
        } else {
            if (cancel) clear_clip();
            if (bench_audio_quiesce() != ESP_OK) {
                latch_error("QUIESCE_FAILED", "Audio shutdown verification failed; reset the board");
                respond(&request, last_error_code, last_error_message);
                return;
            }
            respond(&request, NULL, NULL);
        }
        return;
    }
    if (request.command == BENCH_CMD_CLEAR) {
        if (state != STATE_IDLE && state != STATE_ERROR) {
            respond(&request, "BUSY", "Stop or cancel the active operation before clearing the clip");
            return;
        }
        clear_clip();
        respond(&request, NULL, NULL);
        return;
    }
    if (state == STATE_ERROR) {
        respond(&request, "NOT_READY", "Initialization or audio fault is latched; inspect status and reset the board");
        return;
    }
    if (state != STATE_IDLE) {
        respond(&request, "BUSY", "An audio operation is already active");
        return;
    }
    if (request.command == BENCH_CMD_PLAY && recorded_samples == 0) {
        respond(&request, "NO_RECORDING", "Record a clip before playback");
        return;
    }
    strcpy(operation_id, request.id);
    operation_started = false;
    defer_start = true;
    cancel_requested = false;
    play_position = 0;
    drain_samples = 0;
    if (request.command == BENCH_CMD_RECORD) {
        clear_clip();
        target_samples = BENCH_SAMPLE_RATE * request.duration_ms / 1000u;
        state = STATE_RECORDING;
    } else if (request.command == BENCH_CMD_PLAY) {
        target_samples = recorded_samples;
        state = STATE_PLAYING;
    } else {
        target_samples = BENCH_TONE_SAMPLES;
        state = STATE_TONE;
    }
    /* The accepted operation is scheduled, but audio starts only after UART
     * handling returns. A pending Stop/Cancel can therefore prevent startup. */
    respond(&request, NULL, NULL);
}

static void audio_step(void)
{
    if (state == STATE_STOPPING) {
        finish_operation(cancel_requested ? "cancelled" : "stopped", NULL, NULL);
        return;
    }
    if (state != STATE_RECORDING && state != STATE_PLAYING && state != STATE_TONE) return;
    if (defer_start) { defer_start = false; return; }
    if (!operation_started) {
        esp_err_t result = state == STATE_RECORDING ? bench_audio_record_begin() : bench_audio_play_begin();
        if (result != ESP_OK) {
            finish_operation("error", "AUDIO_START_FAILED", "Codec or I2S start failed; inspect wiring and reset the board");
            return;
        }
        operation_started = true;
        /* Five seconds of PCM at most, plus a bounded setup/drain tolerance.
         * A stuck DMA transfer is never permitted to keep a stream active. */
        operation_deadline_us = esp_timer_get_time() + (int64_t)target_samples * 1000000 / BENCH_SAMPLE_RATE + 150000;
        event("started", operation_id);
    }
    if (esp_timer_get_time() > operation_deadline_us) {
        finish_operation("error", "AUDIO_TIMEOUT", "The bounded audio operation did not finish in time");
        return;
    }
    size_t processed = 0;
    esp_err_t result;
    if (state == STATE_RECORDING) {
        size_t remaining = target_samples - recorded_samples;
        size_t count = remaining < BENCH_AUDIO_CHUNK_SAMPLES ? remaining : BENCH_AUDIO_CHUNK_SAMPLES;
        result = bench_audio_read(clip + recorded_samples, count, &processed);
        if (processed > count) {
            finish_operation("error", "AUDIO_BOUNDS", "Unexpected I2S transfer length");
            return;
        }
        recorded_samples += processed;
        if (result != ESP_OK && result != ESP_ERR_TIMEOUT) {
            finish_operation("error", "AUDIO_READ_FAILED", "Microphone I2S failed or overflowed; the incomplete clip was cleared");
        } else if (recorded_samples == target_samples) finish_operation("completed", NULL, NULL);
    } else {
        int16_t buffer[BENCH_AUDIO_CHUNK_SAMPLES] = {0};
        size_t remaining = target_samples - play_position;
        size_t count = remaining < BENCH_AUDIO_CHUNK_SAMPLES ? remaining : BENCH_AUDIO_CHUNK_SAMPLES;
        if (remaining == 0) {
            count = BENCH_AUDIO_CHUNK_SAMPLES;
        } else if (state == STATE_TONE) {
            bench_audio_tone(buffer, count, play_position);
        } else {
            memcpy(buffer, clip + play_position, count * sizeof(int16_t));
        }
        result = bench_audio_write(buffer, count, &processed);
        if (processed > count) {
            finish_operation("error", "AUDIO_BOUNDS", "Unexpected I2S transfer length");
            return;
        }
        if (remaining) play_position += processed;
        else drain_samples += processed;
        if (result != ESP_OK && result != ESP_ERR_TIMEOUT) {
            finish_operation("error", "AUDIO_WRITE_FAILED", "Speaker I2S output failed; reset the board");
        } else if (drain_samples >= BENCH_AUDIO_CHUNK_SAMPLES * 3) {
            /* Three zero chunks retire the entire DMA pool after the last
             * audio chunk; cancellation is still checked between writes. */
            finish_operation("completed", NULL, NULL);
        }
    }
}

static void hex_encode(const uint8_t *bytes, size_t length, char *output)
{
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < length; ++i) {
        output[2 * i] = digits[bytes[i] >> 4];
        output[2 * i + 1] = digits[bytes[i] & 15];
    }
    output[2 * length] = '\0';
}

static bool init_identity(void)
{
    uint8_t boot_random[16];
    uint8_t candidate[16];
    /* True hardware entropy is enabled only before audio/ADC initialization.
     * Opaque IDs are correlation identifiers, never authentication secrets. */
    bootloader_random_enable();
    esp_fill_random(boot_random, sizeof(boot_random));
    esp_fill_random(candidate, sizeof(candidate));
    bootloader_random_disable();
    hex_encode(boot_random, sizeof(boot_random), boot_id);
    if (nvs_flash_init() != ESP_OK) return false; /* Never erase NVS to recover. */
    nvs_handle_t handle;
    if (nvs_open("vp3_bench", NVS_READWRITE, &handle) != ESP_OK) return false;
    uint8_t stored[16];
    size_t length = sizeof(stored);
    esp_err_t result = nvs_get_blob(handle, "device_uid", stored, &length);
    if (result == ESP_ERR_NVS_NOT_FOUND) {
        result = nvs_set_blob(handle, "device_uid", candidate, sizeof(candidate));
        if (result == ESP_OK) result = nvs_commit(handle);
        length = sizeof(stored);
        if (result == ESP_OK) result = nvs_get_blob(handle, "device_uid", stored, &length);
        if (result == ESP_OK && memcmp(stored, candidate, sizeof(stored)) != 0) result = ESP_FAIL;
    }
    nvs_close(handle);
    if (result != ESP_OK || length != sizeof(stored)) return false;
    memcpy(device_id, "audio-", 6);
    hex_encode(stored, sizeof(stored), device_id + 6);
    return true;
}

static void serial_step(void)
{
    static char line[BENCH_LINE_MAX + 1];
    static size_t length;
    static bool discard;
    static bool saw_cr;
    uart_event_t uart_event;
    while (xQueueReceive(uart_events, &uart_event, 0) == pdTRUE) {
        if (uart_event.type == UART_FIFO_OVF || uart_event.type == UART_BUFFER_FULL ||
            uart_event.type == UART_FRAME_ERR || uart_event.type == UART_PARITY_ERR) {
            uart_flush_input(UART_NUM_0);
            length = 0;
            discard = true; /* Resume only at a complete line boundary. */
            saw_cr = false;
            if (operation_id[0]) finish_operation("error", "UART_INPUT_LOST", "Serial input overflow or framing error; the active operation was stopped");
        }
    }
    /* A bounded amount of command parsing per iteration prevents a request
     * flood from starving the audio deadline or cancellation state machine. */
    for (unsigned i = 0; i < 256; ++i) {
        uint8_t ch;
        if (uart_read_bytes(UART_NUM_0, &ch, 1, 0) != 1) break;
        if (ch == '\n') {
            if (discard) respond(NULL, "INVALID_FRAME", "Oversized or invalid serial line was discarded");
            else if (length) { line[length] = '\0'; handle_request(line, length); }
            length = 0;
            discard = false;
            saw_cr = false;
            /* No more than one response per audio iteration. */
            break;
        }
        if (discard) continue;
        if (ch == '\r' && !saw_cr) { saw_cr = true; continue; }
        if (saw_cr || ch < 32 || ch > 126 || length >= BENCH_LINE_MAX) { discard = true; continue; }
        line[length++] = (char)ch;
    }
}

void app_main(void)
{
    esp_log_level_set("*", ESP_LOG_NONE);
    uart_config_t config = {.baud_rate = 115200, .data_bits = UART_DATA_8_BITS,
                           .parity = UART_PARITY_DISABLE, .stop_bits = UART_STOP_BITS_1,
                           .flow_ctrl = UART_HW_FLOWCTRL_DISABLE, .source_clk = UART_SCLK_DEFAULT};
    if (uart_param_config(UART_NUM_0, &config) != ESP_OK ||
        uart_driver_install(UART_NUM_0, 4096, 8192, 16, &uart_events, 0) != ESP_OK) {
        /* No audio has been initialized or enabled. */
        return;
    }
    identity_ready = init_identity();
    clip = bench_audio_init(&diagnostics);
    bool ready = identity_ready && diagnostics.ram && diagnostics.adc && diagnostics.dac &&
                 diagnostics.i2s_rx && diagnostics.i2s_tx;
    if (!ready) latch_error("INIT_FAILED", "Initialization incomplete; inspect component status and reset after correcting hardware");
    else state = STATE_IDLE;
    for (;;) {
        serial_step();
        audio_step();
        if (state == STATE_IDLE || state == STATE_ERROR) vTaskDelay(pdMS_TO_TICKS(2));
    }
}
