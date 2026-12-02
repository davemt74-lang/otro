cmake_minimum_required(VERSION 3.16)

# The board/codec ABI and I2S implementation are audited against these commits.
# An explicit checkout is required; this project never downloads a moving branch.
set(VP3_ADF_COMMIT "9cf556de500019bb79f3bb84c821fda37668c052")
set(VP3_IDF_COMMIT "c8fc5f643b7a7b0d3b182d3df610844e3dc9bd74")
foreach(sdk ADF IDF)
    if(NOT DEFINED ENV{${sdk}_PATH})
        message(FATAL_ERROR "${sdk}_PATH must point to the pinned SDK checkout; see toolchain.lock.json")
    endif()
    execute_process(COMMAND git -C "$ENV{${sdk}_PATH}" rev-parse HEAD
                    OUTPUT_VARIABLE sdk_commit OUTPUT_STRIP_TRAILING_WHITESPACE
                    RESULT_VARIABLE sdk_result)
    if(NOT sdk_result EQUAL 0 OR NOT sdk_commit STREQUAL VP3_${sdk}_COMMIT)
        message(FATAL_ERROR "${sdk}_PATH is not the audited commit ${VP3_${sdk}_COMMIT}")
    endif()
endforeach()

set(PROJECT_VER "0.1.0")
set(COMPONENTS main)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(vp3_audio_bench)
if(NOT IDF_TARGET STREQUAL "esp32")
    message(FATAL_ERROR "Audio Starter requires ESP32 / LyraT-Mini V1.2, not ESP32-S3")
endif()
