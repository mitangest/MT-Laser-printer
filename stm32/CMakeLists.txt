cmake_minimum_required(VERSION 3.22)

# Setup compiler settings
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS ON)

# Define the build type
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE "Debug")
endif()

# 固定工程目标名为 MT-Laser-printer（位于 stm32/ 子目录时仍稳定输出 MT-Laser-printer.bin / _full.hex）
set(CMAKE_PROJECT_NAME "stm32") #MT-Laser-printer

# Enable compile command to ease indexing with e.g. clangd
set(CMAKE_EXPORT_COMPILE_COMMANDS TRUE)

# Core project settings
project(${CMAKE_PROJECT_NAME})
message("Build type: " ${CMAKE_BUILD_TYPE})

# Enable CMake support for ASM and C languages
enable_language(C ASM)

# ==============================================================================
# 1. App 主固件目标 (Flash: 0x08010000, 448 KB — OTA 升级直接推送本目标生成的 .bin)
# ==============================================================================
add_executable(${CMAKE_PROJECT_NAME})

# Add STM32CubeMX generated sources (构建 STM32_Drivers 公共 OBJECT 库并挂载至 App)
add_subdirectory(cmake/stm32cubemx)

target_sources(${CMAKE_PROJECT_NAME} PRIVATE
    # 共享分区、CRC 与 OTA 协议层 (Shared)
    Shared/crc_util.c
    Shared/boot_shared.c
    Shared/usb_phy_util.c

    # 板级驱动层 (BSP)
    BSP/bsp_led.c
    BSP/bsp_uart_bus.c
    BSP/bsp_usb_cdc.c

    # 器件驱动层 (Components)
    Components/emm42_proto.c
    Components/emm42_motor.c

    # 运动控制与状态机层 (App/motion)
    App/motion/corexy_kinematics.c
    App/motion/z_axis_ctrl.c
    App/motion/motion_traj.c
    App/motion/motion_manager.c

    # 通信与遥测层 (App/comm)
    App/comm/host_link.c
    Shared/host_protocol.c
    App/comm/telemetry.c

    # 调度器与应用装配层 (App)
    App/scheduler.c
    App/app_main.c
)

target_include_directories(${CMAKE_PROJECT_NAME} PRIVATE
    Shared
    BSP
    Components
    App
    App/motion
    App/comm
)

target_compile_definitions(${CMAKE_PROJECT_NAME} PRIVATE
    HSE_STARTUP_TIMEOUT=2000U
)

target_link_options(${CMAKE_PROJECT_NAME} PRIVATE
    "-T${CMAKE_SOURCE_DIR}/STM32F407xx_FLASH.ld"
    "-Wl,-Map=${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}.map"
)

# Remove wrong libob.a library dependency when using cpp files
list(REMOVE_ITEM CMAKE_C_IMPLICIT_LINK_LIBRARIES ob)

target_link_libraries(${CMAKE_PROJECT_NAME}
    stm32cubemx
    m
)

# 生成 App .hex / .bin / .list 产物（.bin 为 USB OTA 远程升级固件包）
add_custom_command(TARGET ${CMAKE_PROJECT_NAME} POST_BUILD
    COMMAND ${CMAKE_OBJCOPY} -O ihex $<TARGET_FILE:${CMAKE_PROJECT_NAME}> "${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}.hex"
    COMMAND ${CMAKE_OBJCOPY} -I ihex -O binary --gap-fill 0xFF "${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}.hex" "${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}.bin"
    COMMAND ${CMAKE_OBJDUMP} -h -S $<TARGET_FILE:${CMAKE_PROJECT_NAME}> > "${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}.list"
    COMMENT "Generating App firmware (.hex/.bin/.list) @ 0x08010000"
)

# ==============================================================================
# 2. Bootloader 引导固件目标 (Flash: 0x08000000, 48 KB — 输出至 bootloader/ 子目录)
# ==============================================================================
set(BOOT_TARGET "${CMAKE_PROJECT_NAME}_boot")
set(BOOT_OUT_DIR "${CMAKE_BINARY_DIR}/bootloader")

add_executable(${BOOT_TARGET}
    Bootloader/Src/boot_main.c
    Bootloader/Src/boot_it.c
    Bootloader/Src/boot_usb.c
    Bootloader/Src/boot_usb_desc.c
    USB_DEVICE/Target/usbd_conf.c
    Bootloader/Src/boot_flash.c
    Bootloader/Src/boot_ota.c
    Shared/crc_util.c
    Shared/boot_shared.c
    Shared/usb_phy_util.c
    Core/Src/syscalls.c
    Core/Src/sysmem.c
    startup_stm32f407xx.s
)

set_target_properties(${BOOT_TARGET} PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${BOOT_OUT_DIR}"
    ADDITIONAL_CLEAN_FILES "${BOOT_OUT_DIR}/${BOOT_TARGET}.map"
)

target_include_directories(${BOOT_TARGET} PRIVATE
    Bootloader/Src
    Shared
)

target_compile_definitions(${BOOT_TARGET} PRIVATE
    HSE_STARTUP_TIMEOUT=2000U
)

target_link_options(${BOOT_TARGET} PRIVATE
    "-T${CMAKE_SOURCE_DIR}/Bootloader/STM32F407xx_BOOT.ld"
    "-Wl,-Map=${BOOT_OUT_DIR}/${BOOT_TARGET}.map"
)

target_link_libraries(${BOOT_TARGET}
    STM32_Drivers
    USB_Device_Library
    stm32cubemx
)

add_custom_command(TARGET ${BOOT_TARGET} POST_BUILD
    COMMAND ${CMAKE_OBJCOPY} -O ihex $<TARGET_FILE:${BOOT_TARGET}> "${BOOT_OUT_DIR}/${BOOT_TARGET}.hex"
    COMMAND ${CMAKE_OBJCOPY} -I ihex -O binary --gap-fill 0xFF "${BOOT_OUT_DIR}/${BOOT_TARGET}.hex" "${BOOT_OUT_DIR}/${BOOT_TARGET}.bin"
    COMMAND ${CMAKE_OBJDUMP} -h -S $<TARGET_FILE:${BOOT_TARGET}> > "${BOOT_OUT_DIR}/${BOOT_TARGET}.list"
    COMMENT "Generating Bootloader firmware (.hex/.bin/.list) @ 0x08000000"
)

# ==============================================================================
# 3. 合并完整烧录镜像目标 (*_full.hex / *_full.bin = Bootloader + App)
# ==============================================================================
add_custom_target(${CMAKE_PROJECT_NAME}_full ALL
    COMMAND ${CMAKE_COMMAND}
        -DBOOT_HEX=${BOOT_OUT_DIR}/${BOOT_TARGET}.hex
        -DAPP_HEX=${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}.hex
        -DOUT_HEX=${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}_full.hex
        -DOUT_BIN=${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}_full.bin
        -DOBJCOPY=${CMAKE_OBJCOPY}
        -P "${CMAKE_SOURCE_DIR}/cmake/merge_firmware.cmake"
    DEPENDS ${BOOT_TARGET} ${CMAKE_PROJECT_NAME}
    COMMENT "Merging Bootloader + App -> ${CMAKE_PROJECT_NAME}_full.hex/.bin"
)

# Custom target: flash merged firmware via OpenOCD (CMSIS-DAP / ST-Link)
find_program(OPENOCD_EXECUTABLE openocd
    HINTS "$ENV{LOCALAPPDATA}/Microsoft/WinGet/Packages/xpack-dev-tools.openocd-xpack_Microsoft.Winget.Source_8wekyb3d8bbwe/xpack-openocd-0.12.0-7/bin"
)
if(OPENOCD_EXECUTABLE)
    add_custom_target(flash
        COMMAND "${OPENOCD_EXECUTABLE}" -f openocd.cfg -c "program build/${CMAKE_BUILD_TYPE}/${CMAKE_PROJECT_NAME}_full.hex verify reset exit"
        WORKING_DIRECTORY "${CMAKE_SOURCE_DIR}"
        DEPENDS ${CMAKE_PROJECT_NAME}_full
        COMMENT "Flashing merged ${CMAKE_PROJECT_NAME}_full.hex via OpenOCD..."
        USES_TERMINAL
    )
endif()
