// SPDX-License-Identifier: MIT
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#define S31_REQUEST_MAX 20
#define S31_LINE_MAX 128
#define S31_BOARD "espressif.s31-korvo-1.1_1"
#define S31_PROTOCOL "vp3.s31-bench.v2"
#define S31_VERSION "0.2.0"
// Parse REQ|<request_id>|<command> with strict lengths/ASCII. The request ID is
// for response correlation only, not authorization or device authentication.
bool s31_parse_request(const char *input, char request_id[S31_REQUEST_MAX+1], char command[32]);
// Returns number of bytes written (excluding NUL), or -1 on invalid input/space.
int s31_format_event(char *dst, size_t capacity, const char *request_id, const char *event,
                     uint32_t sequence, const char *result);
bool s31_command_known(const char *command);
