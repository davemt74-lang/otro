#define VP3_BENCH_HOST_TEST 1
/* Including the controller allows testing its real static state machine without
 * adding a test command or export to the device firmware. */
#include "../main/bench_main.c"
#include <assert.h>

static int64_t fake_time;
static unsigned record_starts, play_starts, shutdowns;
static esp_err_t shutdown_result, read_result, nvs_result;
static int16_t ram[BENCH_SAMPLE_CAPACITY];
static int16_t first_sample_at_shutdown;
static char wire[131072];
static size_t wire_length;
static const char *incoming;
static int uart_fault;
static uint8_t nvs_bytes[16];
static bool nvs_exists;
static unsigned random_counter;
static unsigned assertions;
static bool emit_wire;

#define CHECK(condition) do { ++assertions; assert(condition); } while (0)

static void reset_controller(void)
{
    state = STATE_IDLE;
    identity_ready = true;
    fatal_error = false;
    operation_started = false;
    defer_start = false;
    cancel_requested = false;
    memset(&diagnostics, 1, sizeof(diagnostics));
    strcpy(boot_id, "00112233445566778899aabbccddeeff");
    strcpy(device_id, "audio-00112233445566778899aabbccddeeff");
    operation_id[0] = 0;
    last_sequence = 0;
    clip = ram;
    clear_clip();
    target_samples = play_position = drain_samples = 0;
    last_error_code = last_error_message = NULL;
    wire[0] = 0;
    wire_length = 0;
    incoming = "";
    uart_fault = 0;
    fake_time = 0;
    record_starts = play_starts = shutdowns = 0;
    shutdown_result = read_result = ESP_OK;
}

static void request(const char *id, const char *command, unsigned sequence, unsigned duration)
{
    char line[1025];
    if (!strcmp(command, "hello"))
        snprintf(line, sizeof(line), "{\"protocol\":\"%s\",\"id\":\"%s\",\"command\":\"hello\"}", BENCH_PROTOCOL, id);
    else if (!strcmp(command, "status"))
        snprintf(line, sizeof(line), "{\"protocol\":\"%s\",\"id\":\"%s\",\"command\":\"status\",\"boot_id\":\"%s\"}", BENCH_PROTOCOL, id, boot_id);
    else if (!strcmp(command, "record"))
        snprintf(line, sizeof(line), "{\"protocol\":\"%s\",\"id\":\"%s\",\"command\":\"record\",\"boot_id\":\"%s\",\"command_sequence\":%u,\"duration_ms\":%u}", BENCH_PROTOCOL, id, boot_id, sequence, duration);
    else
        snprintf(line, sizeof(line), "{\"protocol\":\"%s\",\"id\":\"%s\",\"command\":\"%s\",\"boot_id\":\"%s\",\"command_sequence\":%u}", BENCH_PROTOCOL, id, command, boot_id, sequence);
    handle_request(line, strlen(line));
}

static cJSON *last_message(void)
{
    CHECK(wire_length > 1 && wire[wire_length - 1] == '\n');
    size_t start = wire_length - 1;
    while (start && wire[start - 1] != '\n') --start;
    cJSON *message = cJSON_Parse(wire + start);
    CHECK(message != NULL);
    return message;
}

static void check_last_event(const char *name, const char *id)
{
    cJSON *message = last_message();
    CHECK(strcmp(cJSON_GetObjectItemCaseSensitive(message, "event")->valuestring, name) == 0);
    CHECK(strcmp(cJSON_GetObjectItemCaseSensitive(message, "operation_id")->valuestring, id) == 0);
    CHECK(cJSON_IsNull(cJSON_GetObjectItemCaseSensitive(cJSON_GetObjectItemCaseSensitive(message, "status"), "operation_id")));
    cJSON_Delete(message);
}

static void check_last_error(const char *code)
{
    cJSON *message = last_message();
    CHECK(cJSON_IsFalse(cJSON_GetObjectItemCaseSensitive(message, "ok")));
    CHECK(strcmp(cJSON_GetObjectItemCaseSensitive(cJSON_GetObjectItemCaseSensitive(message, "error"), "code")->valuestring, code) == 0);
    cJSON_Delete(message);
}

static void test_parser(void)
{
    const char *invalid[] = {
        "", "null", "[]", "{}", "{\"protocol\":{}}", "{\"protocol\":[0]}",
        "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"a\",\"command\":\"hello\",\"command\":\"hello\"}",
        "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"a\\u0000b\",\"command\":\"hello\"}",
        "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"a\",\"command\":\"hello\",\"boot_id\":\"00112233445566778899aabbccddeeff\"}",
        "{\"protocol\":\"vp3-hw-v1\",\"id\":\"a\",\"command\":\"hello\"}",
        "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"a\",\"command\":\"hello\"} {}",
        "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"a\",\"command\":\"hello\",\"duration_ms\":1}",
        "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"a\",\"command\":\"cancel\"}",
        "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"a\",\"command\":\"status\",\"boot_id\":\"AABBCCDDEEFF00112233445566778899\"}"
    };
    bench_request_t parsed;
    for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i)
        CHECK(!bench_parse_request(invalid[i], strlen(invalid[i]), &parsed));
    const char *hello = "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"hello-1\",\"command\":\"hello\"}";
    CHECK(bench_parse_request(hello, strlen(hello), &parsed));
    uint32_t sequence = 0;
    CHECK(bench_fence_request(&parsed, boot_id, &sequence) && sequence == 0);
    char excessive[1026];
    memset(excessive, ' ', sizeof(excessive)); excessive[1025] = 0;
    CHECK(!bench_parse_request(excessive, 1025, &parsed));
    const char *numbers[] = {"0", "-1", "2147483648", "1.5", "true", "null", "1e999"};
    for (size_t i = 0; i < sizeof(numbers) / sizeof(numbers[0]); ++i) {
        char line[512];
        snprintf(line, sizeof(line), "{\"protocol\":\"%s\",\"id\":\"a\",\"command\":\"cancel\",\"boot_id\":\"%s\",\"command_sequence\":%s}", BENCH_PROTOCOL, boot_id, numbers[i]);
        CHECK(!bench_parse_request(line, strlen(line), &parsed));
    }
    for (unsigned duration = 99; duration <= 5001; duration += duration == 99 ? 1 : duration == 100 ? 4900 : 1) {
        reset_controller();
        request("capture", "record", 1, duration);
        CHECK((state == STATE_RECORDING) == (duration >= 100 && duration <= 5000));
        CHECK(last_sequence == (duration >= 100 && duration <= 5000 ? 1u : 0u));
    }
}

static void test_readonly_and_fences(void)
{
    reset_controller();
    request("discover", "hello", 0, 0);
    request("observe", "status", 0, 0);
    audio_step();
    CHECK(state == STATE_IDLE && record_starts == 0 && play_starts == 0 && last_sequence == 0);
    request("missing", "play", 1, 0);
    check_last_error("NO_RECORDING");
    CHECK(last_sequence == 1);
    request("replay", "tone", 1, 0);
    check_last_error("SEQUENCE_MISMATCH");
    CHECK(state == STATE_IDLE);
    const char *stale = "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"old\",\"command\":\"tone\",\"boot_id\":\"ffffffffffffffffffffffffffffffff\",\"command_sequence\":2}";
    handle_request(stale, strlen(stale));
    check_last_error("STALE_BOOT");
    CHECK(last_sequence == 1 && play_starts == 0);
}

static void test_stop_cancel_and_no_delayed_audio(void)
{
    reset_controller();
    request("capture", "record", 1, 5000);
    CHECK(state == STATE_RECORDING && record_starts == 0);
    audio_step(); /* defer */
    audio_step(); /* one chunk */
    CHECK(record_starts == 1 && recorded_samples == BENCH_AUDIO_CHUNK_SAMPLES);
    request("busy", "play", 2, 0);
    check_last_error("BUSY");
    CHECK(last_sequence == 2);
    request("stop", "stop", 3, 0);
    CHECK(state == STATE_STOPPING && shutdowns == 0);
    audio_step();
    CHECK(state == STATE_IDLE && recorded_samples == BENCH_AUDIO_CHUNK_SAMPLES);
    CHECK(first_sample_at_shutdown == 1234);
    check_last_event("stopped", "capture");
    request("playback", "play", 4, 0);
    audio_step(); audio_step();
    CHECK(play_starts == 1);
    request("cancel", "cancel", 5, 0);
    CHECK(state == STATE_STOPPING && recorded_samples > 0);
    audio_step();
    CHECK(state == STATE_IDLE && recorded_samples == 0 && ram[0] == 0);
    CHECK(first_sample_at_shutdown == 1234);
    check_last_event("cancelled", "playback");
    for (unsigned i = 0; i < 20; ++i) audio_step();
    CHECK(play_starts == 1 && record_starts == 1);

    reset_controller();
    request("queued", "record", 1, 5000);
    request("abort", "cancel", 2, 0);
    audio_step();
    CHECK(record_starts == 0 && state == STATE_IDLE);
    check_last_event("cancelled", "queued");
}

static void test_limits_faults_and_drain(void)
{
    reset_controller();
    request("short", "record", 1, 100);
    while (state == STATE_RECORDING) audio_step();
    CHECK(recorded_samples == 1600 && state == STATE_IDLE);
    check_last_event("completed", "short");
    request("play", "play", 2, 0);
    while (state == STATE_PLAYING) audio_step();
    CHECK(play_position == 1600 && drain_samples == 480 && state == STATE_IDLE);
    check_last_event("completed", "play");

    reset_controller();
    request("bounded", "record", 1, 5000);
    while (state == STATE_RECORDING) audio_step();
    CHECK(recorded_samples == 80000 && state == STATE_IDLE);
    CHECK(fake_time == 5000000);

    reset_controller();
    request("hang", "record", 1, 100);
    audio_step(); audio_step();
    fake_time = operation_deadline_us + 1;
    audio_step();
    CHECK(state == STATE_ERROR && recorded_samples == 0 && shutdowns == 1);
    check_last_event("error", "hang");
    request("restart", "tone", 2, 0);
    check_last_error("NOT_READY");

    reset_controller();
    shutdown_result = ESP_FAIL;
    request("cancel-idle", "cancel", 1, 0);
    check_last_error("QUIESCE_FAILED");
    CHECK(state == STATE_ERROR);

    reset_controller();
    request("overflow", "record", 1, 100);
    read_result = ESP_FAIL;
    audio_step(); audio_step();
    CHECK(state == STATE_ERROR && recorded_samples == 0);
    check_last_event("error", "overflow");
}

static void test_serial_framing_and_identity(void)
{
    reset_controller();
    incoming = "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"uart\",\"command\":\"hello\"}\r\n";
    serial_step();
    CHECK(strstr(wire, "\"id\":\"uart\"") != NULL && record_starts == 0);
    char long_line[1100];
    memset(long_line, 'x', sizeof(long_line)); long_line[1098] = '\n'; long_line[1099] = 0;
    incoming = long_line;
    while (*incoming) serial_step();
    check_last_error("INVALID_FRAME");
    incoming = "{\"protocol\":\"vp3.audio-bench.v1\",\"id\":\"resync\",\"command\":\"hello\"}\n";
    serial_step();
    CHECK(strstr(wire, "\"id\":\"resync\"") != NULL);

    nvs_exists = false;
    nvs_result = ESP_OK;
    CHECK(init_identity());
    char prior_device[sizeof(device_id)], prior_boot[sizeof(boot_id)];
    strcpy(prior_device, device_id); strcpy(prior_boot, boot_id);
    CHECK(init_identity());
    CHECK(strcmp(device_id, prior_device) == 0 && strcmp(boot_id, prior_boot) != 0);
    CHECK(strlen(device_id) == 38 && !strncmp(device_id, "audio-", 6));
    nvs_result = ESP_FAIL;
    CHECK(!init_identity());
}

int main(int argc, char **argv)
{
    emit_wire = argc == 2 && strcmp(argv[1], "--emit-wire") == 0;
    reset_controller();
    test_parser();
    test_readonly_and_fences();
    test_stop_cancel_and_no_delayed_audio();
    test_limits_faults_and_drain();
    test_serial_framing_and_identity();
    fprintf(emit_wire ? stderr : stdout, "Firmware controller/protocol tests: %u assertions passed\n", assertions);
    return 0;
}

int uart_write_bytes(int port, const void *data, size_t length)
{
    (void)port;
    assert(wire_length + length < sizeof(wire));
    memcpy(wire + wire_length, data, length); wire_length += length; wire[wire_length] = 0;
    if (emit_wire) assert(fwrite(data, 1, length, stdout) == length);
    return (int)length;
}
int uart_read_bytes(int port, void *data, size_t length, int timeout)
{ (void)port; (void)length; (void)timeout; if (!*incoming) return 0; *(char *)data = *incoming++; return 1; }
esp_err_t uart_flush_input(int port) { (void)port; incoming = ""; return ESP_OK; }
esp_err_t uart_param_config(int port, const uart_config_t *config) { (void)port; (void)config; return ESP_OK; }
esp_err_t uart_driver_install(int port, int rx, int tx, int q, QueueHandle_t *queue, int flags)
{ (void)port; (void)rx; (void)tx; (void)q; (void)queue; (void)flags; return ESP_OK; }
int xQueueReceive(QueueHandle_t queue, void *event, int timeout)
{ (void)queue; (void)timeout; if (!uart_fault) return 0; ((uart_event_t *)event)->type = uart_fault; uart_fault = 0; return pdTRUE; }
void vTaskDelay(unsigned ticks) { fake_time += ticks * 1000; }
void esp_log_level_set(const char *tag, int level) { (void)tag; (void)level; }
int64_t esp_timer_get_time(void) { return fake_time; }
void bootloader_random_enable(void) {}
void bootloader_random_disable(void) {}
void esp_fill_random(void *buffer, size_t length)
{ for (size_t i = 0; i < length; ++i) ((uint8_t *)buffer)[i] = (uint8_t)++random_counter; }
esp_err_t nvs_flash_init(void) { return nvs_result; }
esp_err_t nvs_open(const char *name, int mode, nvs_handle_t *handle) { (void)name; (void)mode; *handle = 1; return nvs_result; }
esp_err_t nvs_get_blob(nvs_handle_t handle, const char *key, void *value, size_t *length)
{ (void)handle; (void)key; if (!nvs_exists) return ESP_ERR_NVS_NOT_FOUND; memcpy(value, nvs_bytes, 16); *length = 16; return nvs_result; }
esp_err_t nvs_set_blob(nvs_handle_t handle, const char *key, const void *value, size_t length)
{ (void)handle; (void)key; assert(length == 16); memcpy(nvs_bytes, value, 16); nvs_exists = true; return nvs_result; }
esp_err_t nvs_commit(nvs_handle_t handle) { (void)handle; return nvs_result; }
void nvs_close(nvs_handle_t handle) { (void)handle; }
int16_t *bench_audio_init(bench_audio_diagnostics_t *d) { memset(d, 1, sizeof(*d)); return ram; }
esp_err_t bench_audio_record_begin(void) { ++record_starts; return ESP_OK; }
esp_err_t bench_audio_play_begin(void) { ++play_starts; return ESP_OK; }
esp_err_t bench_audio_read(int16_t *mono, size_t count, size_t *samples)
{ for (size_t i = 0; i < count; ++i) mono[i] = 1234; *samples = count; fake_time += (int64_t)count * 1000000 / BENCH_SAMPLE_RATE; return read_result; }
esp_err_t bench_audio_write(const int16_t *mono, size_t count, size_t *written)
{ (void)mono; *written = count; fake_time += (int64_t)count * 1000000 / BENCH_SAMPLE_RATE; return ESP_OK; }
esp_err_t bench_audio_quiesce(void) { ++shutdowns; first_sample_at_shutdown = ram[0]; return shutdown_result; }
void bench_audio_tone(int16_t *mono, size_t count, size_t offset) { (void)offset; memset(mono, 0, count * sizeof(*mono)); }
