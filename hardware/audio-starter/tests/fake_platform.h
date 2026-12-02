#pragma once

/* Host-only boundary doubles. The tested parser and controller are the exact
 * production C sources; this header is never part of an ESP32 build. */
#include <stddef.h>
#include <stdint.h>

typedef int esp_err_t;
typedef void *QueueHandle_t;
typedef int nvs_handle_t;
typedef struct {
    int baud_rate, data_bits, parity, stop_bits, flow_ctrl, source_clk;
} uart_config_t;
typedef struct { int type; } uart_event_t;

#define ESP_OK 0
#define ESP_FAIL (-1)
#define ESP_ERR_TIMEOUT 0x107
#define ESP_ERR_NVS_NOT_FOUND 0x1102
#define UART_NUM_0 0
#define UART_DATA_8_BITS 8
#define UART_PARITY_DISABLE 0
#define UART_STOP_BITS_1 1
#define UART_HW_FLOWCTRL_DISABLE 0
#define UART_SCLK_DEFAULT 0
#define UART_FIFO_OVF 1
#define UART_BUFFER_FULL 2
#define UART_FRAME_ERR 3
#define UART_PARITY_ERR 4
#define ESP_LOG_NONE 0
#define NVS_READWRITE 1
#define pdTRUE 1
#define pdMS_TO_TICKS(ms) (ms)

int uart_write_bytes(int port, const void *data, size_t length);
int uart_read_bytes(int port, void *data, size_t length, int timeout);
esp_err_t uart_flush_input(int port);
esp_err_t uart_param_config(int port, const uart_config_t *config);
esp_err_t uart_driver_install(int port, int rx, int tx, int queue_length, QueueHandle_t *queue, int flags);
int xQueueReceive(QueueHandle_t queue, void *event, int timeout);
void vTaskDelay(unsigned ticks);
void esp_log_level_set(const char *tag, int level);
int64_t esp_timer_get_time(void);
void bootloader_random_enable(void);
void bootloader_random_disable(void);
void esp_fill_random(void *buffer, size_t length);
esp_err_t nvs_flash_init(void);
esp_err_t nvs_open(const char *name, int mode, nvs_handle_t *handle);
esp_err_t nvs_get_blob(nvs_handle_t handle, const char *key, void *value, size_t *length);
esp_err_t nvs_set_blob(nvs_handle_t handle, const char *key, const void *value, size_t length);
esp_err_t nvs_commit(nvs_handle_t handle);
void nvs_close(nvs_handle_t handle);
