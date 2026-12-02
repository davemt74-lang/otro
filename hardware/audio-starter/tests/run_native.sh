#!/usr/bin/env bash
set -euo pipefail
test_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
: "${IDF_PATH:?Set IDF_PATH to the pinned ESP-IDF checkout with its json/cJSON submodule}"
test_binary="$(mktemp "${TMPDIR:-/tmp}/vp3-audio-bench-test.XXXXXXXX")"
trap 'rm -f -- "$test_binary"' EXIT
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -g \
    -fsanitize=address,undefined -fno-omit-frame-pointer \
    -DVP3_BENCH_HOST_TEST=1 \
    -I"$test_dir" -I"$test_dir/../main" -I"$IDF_PATH/components/json/cJSON" \
    "$test_dir/test_firmware.c" "$test_dir/../main/bench_protocol.c" \
    "$IDF_PATH/components/json/cJSON/cJSON.c" -lm -o "$test_binary"
"$test_binary" "$@"
