# Audio Starter firmware source notices

## Espressif ESP-ADF

Repository: <https://github.com/espressif/esp-adf>

Audited commit: `9cf556de500019bb79f3bb84c821fda37668c052` (v2.7).

The `adf_lyrat` component compiles these upstream files without changing their
contents:

- `components/audio_board/lyrat_mini_v1_1/board_pins_config.c`
- `components/audio_hal/driver/es8311/es8311.c`
- `components/audio_hal/driver/es7243/es7243.c`
- `components/audio_hal/audio_volume.c`
- `components/audio_sal/audio_mem.c`
- `components/audio_sal/audio_mutex.c`
- `components/esp_peripherals/driver/i2c_bus/i2c_bus_v2.c`

The files and their corresponding upstream headers carry Espressif copyright
notices and the **ESPRESSIF MIT License**, whose permission is restricted to use
on Espressif Systems products. This firmware targets an Espressif ESP32. Preserve
the complete upstream notices with source and binary distributions; do not
describe this vendor-specific permission as an unrestricted general MIT grant.
The release includes the upstream ADF license and source notices.

The board-pin source is copied byte-for-byte into the build directory solely so
its `board.h` include resolves to the small declaration adapter in this project.
The adapter imports the official `board_def.h`, `board_pins_config.h`, and
`audio_hal.h`. It does not replace pin definitions or invent codec register
sequences. The application checks ES8311 mute register `ES8311_DAC_REG31` and
ES7243 register `0x05` using the register/value definitions in these pinned
drivers, because the upstream mute helper functions do not propagate every
I2C failure.

No ADF binary codec, ZL38063 firmware blob, speech-recognition library, wake-word
model, or ADF submodule is needed by this build.

## Espressif ESP-IDF

Repository: <https://github.com/espressif/esp-idf>

Audited commit: `c8fc5f643b7a7b0d3b182d3df610844e3dc9bd74` (v5.3.1).

ESP-IDF is primarily Apache-2.0 and includes components with their own licenses,
including FreeRTOS and cJSON. Keep ESP-IDF's `LICENSE` and the applicable
component notices in the release. The native test runner uses IDF's pinned cJSON
source so parser behavior matches the device build.

## Tool separation

The pinned IDF Python environment generates the firmware images. The release's
separate host flashing environment uses its locked esptool dependency. These
tools are not linked into the ESP32 application and retain their own notices in
the host distribution.
