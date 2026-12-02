// SPDX-License-Identifier: MIT
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#define S31_REQUEST_MAX 20
#define S31_LINE_MAX 128
#define S31_BOARD "espressif.s31-korvo-1.1_1"
#define S31_PROTOCOL "vp3.s31-bench.v3"
#define S31_VERSION "0.3.1"
#define S31_BOOT_LEN 32

typedef struct {
    char id[S31_REQUEST_MAX+1];
    char command[32];
    char boot[S31_BOOT_LEN+1];
    uint32_t sequence;
} s31_request_t;
// HELLO is read-only and unfenced. All other requests carry the current boot
// and sequence (zero for read-only STATUS/HELP). No field authenticates a kit.
bool s31_parse_request(const char *input, s31_request_t *request);
bool s31_fence_request(const s31_request_t *request, const char *boot, uint32_t *last);
bool s31_command_mutates(const char *command);
bool s31_command_known(const char *command);
int s31_format_event(char *dst,size_t capacity,const char *boot,const char *request_id,
                     const char *event,uint32_t sequence,const char *result);
typedef enum { S31_RGB565, S31_RGB565_SWAPPED, S31_UYVY } s31_pixel_format_t;
// Validate actual payload length, dimensions and row stride before touching
// pixels. Output is always native little-endian RGB565, independent of sensor.
bool s31_preview_rgb565(const uint8_t *src,size_t mapped,size_t used,uint32_t width,
                       uint32_t height,uint32_t stride,s31_pixel_format_t format,
                       uint8_t *dst,size_t capacity,uint32_t out_width,uint32_t out_height);
