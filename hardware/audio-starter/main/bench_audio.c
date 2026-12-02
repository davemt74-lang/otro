#include "bench_audio.h"
#include "bench_protocol.h"

#include <math.h>
#include <string.h>
#include "board.h"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "es7243.h"
#include "es8311.h"
#include "esp_heap_caps.h"
#include "esp_psram.h"
#include "i2c_bus.h"

static i2s_chan_handle_t rx_channel;
static i2s_chan_handle_t tx_channel;
static i2c_bus_handle_t diagnostic_bus;
static bool rx_enabled;
static bool tx_enabled;
static bool adc_initialized;
static bool dac_initialized;
static volatile bool rx_overflow;

static bool on_rx_overflow(i2s_chan_handle_t handle, i2s_event_data_t *event, void *context)
{
    (void)handle;
    (void)event;
    (void)context;
    rx_overflow = true;
    return false;
}

/* These addresses/registers are from the pinned official ES8311/ES7243
 * drivers. ADF register transfers use 8-bit addresses; probe uses 7-bit. */
#define ES8311_ADDRESS 0x30
#define ES7243_ADDRESS 0x26
#define ES7243_MUTE_REGISTER 0x05
#define ES7243_MUTED_VALUE 0x1b
#define ES7243_UNMUTED_VALUE 0x13

static esp_err_t read_register(uint8_t address, uint8_t reg, uint8_t *value)
{
    if (!diagnostic_bus) return ESP_ERR_INVALID_STATE;
    return i2c_bus_read_bytes(diagnostic_bus, address, &reg, 1, value, 1);
}

static esp_err_t adc_mute(bool mute)
{
    if (!adc_initialized) return ESP_ERR_INVALID_STATE;
    /* Upstream mute helpers discard transport errors; verify the actual read. */
    es7243_adc_set_voice_mute(mute);
    uint8_t value = 0;
    esp_err_t result = read_register(ES7243_ADDRESS, ES7243_MUTE_REGISTER, &value);
    if (result != ESP_OK) return result;
    return value == (mute ? ES7243_MUTED_VALUE : ES7243_UNMUTED_VALUE) ? ESP_OK : ESP_FAIL;
}

static esp_err_t dac_mute(bool mute)
{
    if (!dac_initialized) return ESP_ERR_INVALID_STATE;
    es8311_set_voice_mute(mute);
    uint8_t value = 0;
    esp_err_t result = read_register(ES8311_ADDRESS, ES8311_DAC_REG31, &value);
    if (result != ESP_OK) return result;
    return (value & 0x60) == (mute ? 0x60 : 0) ? ESP_OK : ESP_FAIL;
}

static esp_err_t create_channel(bool receive)
{
    board_i2s_pin_t pins;
    esp_err_t result = get_i2s_pins(receive ? 1 : 0, &pins);
    if (result != ESP_OK) return result;
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(receive ? I2S_NUM_1 : I2S_NUM_0, I2S_ROLE_MASTER);
    channel.dma_desc_num = 3;
    channel.dma_frame_num = BENCH_AUDIO_CHUNK_SAMPLES;
    channel.auto_clear = true;
    i2s_chan_handle_t *handle = receive ? &rx_channel : &tx_channel;
    result = i2s_new_channel(&channel, receive ? NULL : handle, receive ? handle : NULL);
    if (result != ESP_OK) return result;
    i2s_std_config_t config = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(BENCH_SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = pins.mck_io_num,
            .bclk = pins.bck_io_num,
            .ws = pins.ws_io_num,
            .dout = receive ? I2S_GPIO_UNUSED : pins.data_out_num,
            .din = receive ? pins.data_in_num : I2S_GPIO_UNUSED,
            .invert_flags = {0}
        }
    };
    config.clk_cfg.mclk_multiple = I2S_MCLK_MULTIPLE_256;
    result = i2s_channel_init_std_mode(*handle, &config);
    if (result == ESP_OK && receive) {
        i2s_event_callbacks_t callbacks = {.on_recv_q_ovf = on_rx_overflow};
        result = i2s_channel_register_event_callback(*handle, &callbacks, NULL);
    }
    if (result != ESP_OK) { i2s_del_channel(*handle); *handle = NULL; }
    return result;
}

int16_t *bench_audio_init(bench_audio_diagnostics_t *d)
{
    memset(d, 0, sizeof(*d));
    gpio_config_t pa = {.pin_bit_mask = 1ULL << get_pa_enable_gpio(), .mode = GPIO_MODE_OUTPUT};
    if (gpio_config(&pa) != ESP_OK || gpio_set_level(get_pa_enable_gpio(), 0) != ESP_OK) return NULL;
    /* The pinned ADF allocators use PSRAM. Fail closed before invoking their
     * drivers if PSRAM is absent; UART diagnostics remain usable. */
    if (!esp_psram_is_initialized()) return NULL;
    int16_t *clip = heap_caps_calloc(BENCH_SAMPLE_CAPACITY, sizeof(int16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    d->ram = clip != NULL;
    if (!clip) return NULL;
    i2c_config_t i2c = {.mode = I2C_MODE_MASTER, .sda_pullup_en = GPIO_PULLUP_ENABLE,
                       .scl_pullup_en = GPIO_PULLUP_ENABLE, .master.clk_speed = 100000};
    if (get_i2c_pins(I2C_NUM_0, &i2c) != ESP_OK) return clip;
    diagnostic_bus = i2c_bus_create(I2C_NUM_0, &i2c);
    if (!diagnostic_bus) return clip;

    audio_hal_codec_config_t codec = AUDIO_CODEC_DEFAULT_CONFIG();
    codec.i2s_iface.samples = AUDIO_HAL_16K_SAMPLES;
    codec.codec_mode = AUDIO_HAL_CODEC_MODE_DECODE;
    d->dac_attempted = true;
    if (es8311_codec_init(&codec) == ESP_OK) {
        dac_initialized = true;
        /* Official initialization enables PA. No I2S stream exists yet; turn
         * PA off immediately and keep it off until an explicit play/tone. */
        gpio_set_level(get_pa_enable_gpio(), 0);
        d->dac = es8311_codec_config_i2s(codec.codec_mode, &codec.i2s_iface) == ESP_OK &&
                 es8311_codec_set_voice_volume(40) == ESP_OK &&
                 es8311_codec_ctrl_state(AUDIO_HAL_CODEC_MODE_DECODE, AUDIO_HAL_CTRL_START) == ESP_OK &&
                 dac_mute(false) == ESP_OK;
    }
    gpio_set_level(get_pa_enable_gpio(), 0);
    codec.codec_mode = AUDIO_HAL_CODEC_MODE_ENCODE;
    d->adc_attempted = true;
    if (es7243_adc_init(&codec) == ESP_OK) {
        adc_initialized = true;
        d->adc = adc_mute(false) == ESP_OK;
    }
    d->rx_attempted = true;
    d->i2s_rx = create_channel(true) == ESP_OK;
    d->tx_attempted = true;
    d->i2s_tx = create_channel(false) == ESP_OK;
    return clip;
}

esp_err_t bench_audio_record_begin(void)
{
    if (!rx_channel || rx_enabled || tx_enabled) return ESP_ERR_INVALID_STATE;
    rx_overflow = false;
    esp_err_t result = i2s_channel_enable(rx_channel);
    if (result == ESP_OK) rx_enabled = true;
    return result;
}

esp_err_t bench_audio_play_begin(void)
{
    if (!tx_channel || tx_enabled || rx_enabled) return ESP_ERR_INVALID_STATE;
    /* Preload zeros while READY, so a previous operation's DMA content cannot
     * be emitted when the channel is enabled again. The DMA pool is 3 chunks. */
    int16_t silence[BENCH_AUDIO_CHUNK_SAMPLES * 2 * 3] = {0};
    size_t loaded = 0;
    esp_err_t result = i2s_channel_preload_data(tx_channel, silence, sizeof(silence), &loaded);
    if (result != ESP_OK || loaded != sizeof(silence)) return result == ESP_OK ? ESP_FAIL : result;
    result = i2s_channel_enable(tx_channel);
    if (result != ESP_OK) return result;
    tx_enabled = true;
    return gpio_set_level(get_pa_enable_gpio(), 1);
}

esp_err_t bench_audio_read(int16_t *mono, size_t capacity, size_t *samples)
{
    *samples = 0;
    if (!rx_enabled || capacity > BENCH_AUDIO_CHUNK_SAMPLES) return ESP_ERR_INVALID_ARG;
    if (rx_overflow) return ESP_ERR_INVALID_STATE;
    int16_t stereo[BENCH_AUDIO_CHUNK_SAMPLES * 2];
    size_t bytes = 0;
    esp_err_t result = i2s_channel_read(rx_channel, stereo, capacity * 2 * sizeof(int16_t), &bytes, 20);
    if (rx_overflow) return ESP_ERR_INVALID_STATE;
    if (bytes % (2 * sizeof(int16_t)) != 0) return ESP_FAIL;
    *samples = bytes / (2 * sizeof(int16_t));
    /* The board-specific ADF recorder selects RIGHT. Its algorithm example
     * swaps channels to put this microphone before the AEC reference. */
    for (size_t i = 0; i < *samples; ++i) mono[i] = stereo[2 * i + 1];
    return result;
}

esp_err_t bench_audio_write(const int16_t *mono, size_t samples, size_t *written)
{
    *written = 0;
    if (!tx_enabled || samples > BENCH_AUDIO_CHUNK_SAMPLES) return ESP_ERR_INVALID_ARG;
    int16_t stereo[BENCH_AUDIO_CHUNK_SAMPLES * 2];
    /* Duplicate to both slots: ES8311 is mono; stereo avoids ESP32 mono DMA
     * sample ordering quirks. This does not mix the AEC reference into speech. */
    for (size_t i = 0; i < samples; ++i) stereo[2 * i] = stereo[2 * i + 1] = mono[i];
    size_t bytes = 0;
    esp_err_t result = i2s_channel_write(tx_channel, stereo, samples * 2 * sizeof(int16_t), &bytes, 20);
    if (bytes % (2 * sizeof(int16_t)) != 0) return ESP_FAIL;
    *written = bytes / (2 * sizeof(int16_t));
    return result;
}

esp_err_t bench_audio_quiesce(void)
{
    /* GPIO first: even a codec/I2C failure cannot defer amplifier shutdown. */
    esp_err_t result = gpio_set_level(get_pa_enable_gpio(), 0);
    if (rx_enabled) {
        esp_err_t stopped = i2s_channel_disable(rx_channel);
        if (stopped == ESP_OK) rx_enabled = false;
        else result = stopped;
    }
    if (tx_enabled) {
        esp_err_t stopped = i2s_channel_disable(tx_channel);
        if (stopped == ESP_OK) tx_enabled = false;
        else result = stopped;
    }
    /* No codec transactions here. A wedged I2C peripheral cannot delay Stop.
     * Codecs stay configured; inactive means I2S disabled and speaker PA off,
     * never a claim of a physical microphone supply disconnect. */
    return result;
}

void bench_audio_tone(int16_t *mono, size_t samples, size_t offset)
{
    for (size_t i = 0; i < samples; ++i) {
        size_t position = offset + i;
        float ramp = 1.0f;
        if (position < 160) ramp = (float)position / 160.0f;
        else if (position > BENCH_TONE_SAMPLES - 160) ramp = (float)(BENCH_TONE_SAMPLES - position) / 160.0f;
        mono[i] = (int16_t)(2048.0f * ramp * sinf(2.0f * 3.14159265358979323846f * 440.0f * position / BENCH_SAMPLE_RATE));
    }
}
