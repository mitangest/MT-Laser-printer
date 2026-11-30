cmake_minimum_required(VERSION 3.22)

#
# This file is generated only once,
# and is not re-generated if converter is called multiple times.
#
# User is free to modify the file as much as necessary
#

# Setup compiler settings
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS ON)


# Define the build type
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE "Debug")
endif()

# 设置工程名：工作区目录名不含空格时自动同名，否则回退为安全目标名 MT_Laser_printer（兼容 STM32Cube Build Analyzer 与 CMake 目标约束）
get_filename_component(WORKSPACE_DIR_NAME "${CMAKE_SOURCE_DIR}" NAME)
if(WORKSPACE_DIR_NAME MATCHES "^[A-Za-z0-9._-]+$")
    set(CMAKE_PROJECT_NAME "${WORKSPACE_DIR_NAME}")
else()
    set(CMAKE_PROJECT_NAME MT_Laser_printer)
endif()

# Enable compile command to ease indexing with e.g. clangd
set(CMAKE_EXPORT_COMPILE_COMMANDS TRUE)

# Core project settings
project(${CMAKE_PROJECT_NAME})
message("Build type: " ${CMAKE_BUILD_TYPE})

# Enable CMake support for ASM and C languages
enable_language(C ASM)

# Create an executable object type
add_executable(${CMAKE_PROJECT_NAME})

# Add STM32CubeMX generated sources
add_subdirectory(cmake/stm32cubemx)

# Link directories setup
target_link_directories(${CMAKE_PROJECT_NAME} PRIVATE
    # Add user defined library search paths
)

# Add sources to executable
target_sources(${CMAKE_PROJECT_NAME} PRIVATE
    # 板级驱动层 (BSP)
    BSP/bsp_led.c
    BSP/bsp_uart_bus.c
    BSP/bsp_input.c
    BSP/bsp_oled_ssd1306.c

    # 器件驱动层 (Components)
    Components/emm42_proto.c
    Components/emm42_motor.c

    # 运动控制与状态机层 (App/motion)
    App/motion/corexy_kinematics.c
    App/motion/z_axis_ctrl.c
    App/motion/motion_homing.c
    App/motion/motion_traj.c
    App/motion/motion_manager.c

    # 通信与遥测层 (App/comm)
    App/comm/esp_link.c
    App/comm/telemetry.c

    # 人机交互层 (App/ui)
    App/ui/oled_menu.c

    # 任务调度与应用装配层 (App)
    App/scheduler.c
    App/app_main.c
)

# Add include paths
target_include_directories(${CMAKE_PROJECT_NAME} PRIVATE
    BSP
    Components
    App
    App/motion
    App/comm
    App/ui
)

# Add project symbols (macros)
target_compile_definitions(${CMAKE_PROJECT_NAME} PRIVATE
    # Add user defined symbols
    HSE_STARTUP_TIMEOUT=2000U
)

# Remove wrong libob.a library dependency when using cpp files
list(REMOVE_ITEM CMAKE_C_IMPLICIT_LINK_LIBRARIES ob)

# Add linked libraries
target_link_libraries(${CMAKE_PROJECT_NAME}
    stm32cubemx
    m

    # Add user defined libraries
)

# Custom target: flash firmware via OpenOCD (CMSIS-DAP)
find_program(OPENOCD_EXECUTABLE openocd
    HINTS "$ENV{LOCALAPPDATA}/Microsoft/WinGet/Packages/xpack-dev-tools.openocd-xpack_Microsoft.Winget.Source_8wekyb3d8bbwe/xpack-openocd-0.12.0-7/bin"
)
if(OPENOCD_EXECUTABLE)
    add_custom_target(flash
        COMMAND "${OPENOCD_EXECUTABLE}" -f openocd.cfg -c "program build/${CMAKE_BUILD_TYPE}/$<TARGET_FILE_NAME:${CMAKE_PROJECT_NAME}> verify reset exit"
        WORKING_DIRECTORY "${CMAKE_SOURCE_DIR}"
        DEPENDS ${CMAKE_PROJECT_NAME}
        COMMENT "Flashing $<TARGET_FILE_NAME:${CMAKE_PROJECT_NAME}> via OpenOCD (CMSIS-DAP)..."
        USES_TERMINAL
    )
endif()

# 生成Hex文件
add_custom_command(TARGET ${CMAKE_PROJECT_NAME} POST_BUILD
    COMMAND ${CMAKE_OBJCOPY} -O ihex $<TARGET_FILE_NAME:${CMAKE_PROJECT_NAME}> ${CMAKE_PROJECT_NAME}.hex
    COMMENT "Building ${CMAKE_PROJECT_NAME}.hex"
)
# 生成Bin文件
add_custom_command(TARGET ${CMAKE_PROJECT_NAME} POST_BUILD
    COMMAND ${CMAKE_OBJCOPY} -O binary -S $<TARGET_FILE_NAME:${CMAKE_PROJECT_NAME}> ${CMAKE_PROJECT_NAME}.bin
    COMMENT "Building ${CMAKE_PROJECT_NAME}.bin"
)
# 生成List文件
add_custom_command(TARGET ${CMAKE_PROJECT_NAME} POST_BUILD
    COMMAND ${CMAKE_OBJDUMP} -h -S $<TARGET_FILE_NAME:${CMAKE_PROJECT_NAME}> > ${CMAKE_PROJECT_NAME}.list
    COMMENT "Building ${CMAKE_PROJECT_NAME}.list"
)