idf_component_register(SRCS "bench_main.c" "bench_audio.c" "bench_protocol.c"
                       INCLUDE_DIRS "."
                       REQUIRES adf_lyrat
                                driver esp_psram esp_timer nvs_flash json esp_app_format
                                bootloader_support)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Werror)
