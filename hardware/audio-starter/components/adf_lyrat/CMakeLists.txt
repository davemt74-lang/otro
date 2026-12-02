# Compile a small set of unmodified, pinned Espressif drivers. No binary codecs,
# speech models, peripheral manager, radio, filesystem, or ADF pipelines link in.
set(adf "$ENV{ADF_PATH}/components")
# A source-local board.h otherwise imports the full ADF peripheral framework.
# COPYONLY preserves every byte and the upstream copyright/license notice.
configure_file("${adf}/audio_board/lyrat_mini_v1_1/board_pins_config.c"
               "${CMAKE_CURRENT_BINARY_DIR}/lyrat_board_pins.c" COPYONLY)
idf_component_register(
    SRCS "${CMAKE_CURRENT_BINARY_DIR}/lyrat_board_pins.c"
         "${adf}/audio_hal/driver/es8311/es8311.c"
         "${adf}/audio_hal/driver/es7243/es7243.c"
         "${adf}/audio_hal/audio_volume.c"
         "${adf}/audio_sal/audio_mem.c"
         "${adf}/audio_sal/audio_mutex.c"
         "${adf}/esp_peripherals/driver/i2c_bus/i2c_bus_v2.c"
    INCLUDE_DIRS "include"
         "${adf}/audio_board/lyrat_mini_v1_1"
         "${adf}/audio_board/include"
         "${adf}/audio_hal/include"
         "${adf}/audio_hal/driver/include"
         "${adf}/audio_hal/driver/es8311"
         "${adf}/audio_hal/driver/es7243"
         "${adf}/audio_sal/include"
         "${adf}/esp_peripherals/driver/i2c_bus"
    REQUIRES driver esp_driver_i2c esp_driver_gpio efuse)
