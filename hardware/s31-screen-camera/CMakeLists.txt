cmake_minimum_required(VERSION 3.16)
file(STRINGS "${CMAKE_CURRENT_LIST_DIR}/main/s31_core.h" VP3_VERSION_LINE
     REGEX "^#define S31_VERSION \"[0-9]+\\.[0-9]+\\.[0-9]+\"$")
if(NOT VP3_VERSION_LINE)
  message(FATAL_ERROR "Missing canonical S31 bench firmware version")
endif()
string(REGEX REPLACE "^#define S31_VERSION \"([^\"]+)\"$" "\\1" PROJECT_VER "${VP3_VERSION_LINE}")
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(vp3_s31_screen_camera_bench)
