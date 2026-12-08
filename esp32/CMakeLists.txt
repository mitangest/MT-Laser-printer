# 以下模板代码需按顺序保留，以确保 CMake 正确加载 ESP-IDF 构建系统
cmake_minimum_required(VERSION 3.22)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(esp32_app)
