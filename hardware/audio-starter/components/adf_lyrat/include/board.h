#pragma once

/* Narrow include adapter for the unmodified Espressif board/codec sources.
 * Pin numbers and codec definitions come from the pinned upstream board files.
 * The application does not initialize the ADF peripheral/display framework. */
#include "audio_hal.h"
#include "board_def.h"
#include "board_pins_config.h"
