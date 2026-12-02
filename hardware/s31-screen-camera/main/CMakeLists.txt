idf_component_register(SRCS "main.c" "s31_core.c" INCLUDE_DIRS "."
  REQUIRES esp_system esp_timer nvs_flash esp_driver_i2s esp_driver_uart
  PRIV_REQUIRES esp32_s31_korvo_1 esp_codec_dev esp_video)
