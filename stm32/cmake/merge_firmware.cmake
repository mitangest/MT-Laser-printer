# 合并 Bootloader (.hex @ 0x08000000) 与 App (.hex @ 0x08010000) 为出厂完整烧录包
# 调用示例:
#   cmake -DBOOT_HEX=... -DAPP_HEX=... -DOUT_HEX=... -DOUT_BIN=... -DOBJCOPY=... -P cmake/merge_firmware.cmake
# 注意：必须使用 file(READ) 而非 file(STRINGS)，因为 CMake 的 file(STRINGS) 会自动把 Intel HEX 解码为二进制提取字符串！

if(NOT EXISTS "${BOOT_HEX}")
    message(FATAL_ERROR "Bootloader HEX not found: ${BOOT_HEX}")
endif()
if(NOT EXISTS "${APP_HEX}")
    message(FATAL_ERROR "App HEX not found: ${APP_HEX}")
endif()

file(READ "${BOOT_HEX}" BOOT_RAW)
file(READ "${APP_HEX}"  APP_RAW)

# 统一换行为 LF
string(REPLACE "\r\n" "\n" BOOT_RAW "${BOOT_RAW}")
string(REPLACE "\r\n" "\n" APP_RAW  "${APP_RAW}")

# 去除 Bootloader 末尾的 EOF 记录 (:00000001FF)
string(REGEX REPLACE "\n:00000001FF\n*$" "\n" BOOT_CLEAN "${BOOT_RAW}")

# 去除 App 中的 Start Linear Address 记录 (类型 05)，保留 Bootloader 复位入口
string(REGEX REPLACE "\n:04000005[0-9A-Fa-f]+\n" "\n" APP_CLEAN "${APP_RAW}")

# 拼接为标准合并 Intel HEX
file(WRITE "${OUT_HEX}" "${BOOT_CLEAN}${APP_CLEAN}")

# 同步转换为 0xFF 填充间隙的合并二进制镜像
if(OBJCOPY)
    execute_process(
        COMMAND "${OBJCOPY}" -I ihex -O binary --gap-fill 0xFF "${OUT_HEX}" "${OUT_BIN}"
        RESULT_VARIABLE rc
    )
    if(NOT rc EQUAL 0)
        message(FATAL_ERROR "objcopy failed to build merged binary: ${OUT_BIN}")
    endif()
endif()
