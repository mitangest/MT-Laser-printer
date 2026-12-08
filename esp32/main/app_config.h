#pragma once

#include "driver/gpio.h"
#include "driver/uart.h"

#ifdef __cplusplus
extern "C" {
#endif

/* ==================== 固件版本信息 ==================== */

#define APP_ESP32_FW_VERSION            "2.1.0-ble"

/* ==================== BLE 蓝牙配置（广播名 / RDK 主机名 / UUID / 性能参数） ==================== */

/** ESP32 本机 BLE 广播名称（RDK X5 扫描连接此名称，长度建议 <= 20 字节） */
#define BLE_DEVICE_NAME                 "CoreXY_ESP32_B"

/**
 * RDK X5 目标蓝牙名称（留空 "" 表示允许任意 BLE Central 主机接入；
 * 如需绑定仅允许指定 RDK 主机控制，请在此填入您的 RDK X5 蓝牙名称，
 * ESP32 将在连接建立后通过 GATT 读取对端 GAP Device Name (0x2A00) 校验，不匹配时主动断开）
 */
#define BLE_RDK_HOST_NAME               ""

/** RDK 蓝牙名称核验超时（毫秒，仅当 BLE_RDK_HOST_NAME 非空时生效） */
#define BLE_RDK_NAME_CHECK_TIMEOUT_MS   3000U

/** BLE 期望协商 MTU（字节，目标 247..512 B，确保单包发完完整 $TEL 与 $ACK） */
#define BLE_PREFERRED_MTU               512U

/**
 * BLE 低延迟连接参数（单位见蓝牙规范）：
 * - itvl_min / itvl_max: 单位 1.25 ms（6 = 7.5 ms, 12 = 15 ms）
 * - latency: 0（无从机跳帧延迟，保证点动与急停响应）
 * - supervision_timeout: 单位 10 ms（300 = 3000 ms，处于 2000..4000 ms 范围）
 */
#define BLE_CONN_ITVL_MIN               6U
#define BLE_CONN_ITVL_MAX               12U
#define BLE_CONN_SLAVE_LATENCY          0U
#define BLE_CONN_SUPERVISION_TIMEOUT    300U

/*
 * 主透传服务 UUID（兼容 Nordic UART Service / NUS）
 * - Service: 6E400001-B5A3-F393-E0A9-E50E24DCCA9E
 * - CMD/RX : 6E400002-B5A3-F393-E0A9-E50E24DCCA9E (WRITE | WRITE_NO_RSP)
 * - TEL/TX : 6E400003-B5A3-F393-E0A9-E50E24DCCA9E (NOTIFY)
 *
 * 注意：NimBLE BLE_UUID128_INIT 使用小端（LSB 在前）字节序。
 */
#define BLE_UUID_NUS_SERVICE_BYTES \
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0, 0x93, 0xf3, 0xa3, 0xb5, 0x01, 0x00, 0x40, 0x6e
#define BLE_UUID_NUS_RX_CHR_BYTES \
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0, 0x93, 0xf3, 0xa3, 0xb5, 0x02, 0x00, 0x40, 0x6e
#define BLE_UUID_NUS_TX_CHR_BYTES \
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0, 0x93, 0xf3, 0xa3, 0xb5, 0x03, 0x00, 0x40, 0x6e

/*
 * STM32 远程 OTA 专用服务 UUID（与 NUS 独立隔离，不干扰常规串口工具）
 * - OTA Service : 6E400101-B5A3-F393-E0A9-E50E24DCCA9E
 * - OTA_CTRL    : 6E400102-B5A3-F393-E0A9-E50E24DCCA9E (WRITE | NOTIFY)
 * - OTA_DATA    : 6E400103-B5A3-F393-E0A9-E50E24DCCA9E (WRITE_NO_RSP | WRITE)
 */
#define BLE_UUID_OTA_SERVICE_BYTES \
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0, 0x93, 0xf3, 0xa3, 0xb5, 0x01, 0x01, 0x40, 0x6e
#define BLE_UUID_OTA_CTRL_CHR_BYTES \
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0, 0x93, 0xf3, 0xa3, 0xb5, 0x02, 0x01, 0x40, 0x6e
#define BLE_UUID_OTA_DATA_CHR_BYTES \
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0, 0x93, 0xf3, 0xa3, 0xb5, 0x03, 0x01, 0x40, 0x6e

/** BLE 上行高优先级可靠 FIFO 深度（专供 $ACK / $NAK / $EVT，绝不丢弃） */
#define BLE_REL_TX_QUEUE_DEPTH          24U

/** BLE OTA_CTRL 通知队列深度 */
#define BLE_OTA_CTRL_TX_QUEUE_DEPTH     16U

/** BLE 上行发送任务配置 */
#define BLE_TX_TASK_STACK_SIZE          4096U
#define BLE_TX_TASK_PRIORITY            9U

/* ==================== UART2 与 STM32 硬件配置（3.3V TTL，禁止接 5V，必须共地） ==================== */

/** 与 STM32 USART2 (PD5 TX / PD6 RX) 通信使用的 ESP32 UART2（UART0 仅留作调试日志） */
#define STM32_UART_PORT                 UART_NUM_2

/**
 * UART2 引脚配置（按接线规范默认：RX=GPIO26 <- STM32 PD5, TX=GPIO27 -> STM32 PD6）
 * 如您当前杜邦线接在其他引脚，只需修改以下两行宏即可。
 */
#define STM32_UART_RX_GPIO              GPIO_NUM_13
#define STM32_UART_TX_GPIO              GPIO_NUM_25

/** 默认串口参数（115200 bps, 8N1, 无流控）与 OTA 提速默认波特率 */
#define STM32_UART_DEFAULT_BAUDRATE     115200U
#define STM32_UART_OTA_DEFAULT_BAUDRATE 460800U

/** UART2 驱动环形缓冲区大小（要求 RX >= 2048 B，此处配置 4096 B） */
#define STM32_UART_RX_BUF_SIZE          4096
#define STM32_UART_TX_BUF_SIZE          2048

/** 串口接收任务配置 */
#define STM32_RX_TASK_STACK_SIZE        4096U
#define STM32_RX_TASK_PRIORITY          11U

/* ==================== 板载状态 LED 配置 ==================== */

/** 状态 LED 引脚（常见 ESP32 DevKit 为 GPIO2；设为 -1 可禁用 LED 控制） */
#define APP_STATUS_LED_GPIO             GPIO_NUM_2
/** 点亮电平（1=高电平亮，0=低电平亮） */
#define APP_STATUS_LED_ACTIVE_LEVEL     1
/** 慢闪半周期（BLE 广播等待连接）与快闪半周期（OTA 或 STM32 救砖态），单位毫秒 */
#define APP_LED_SLOW_BLINK_MS           500U
#define APP_LED_FAST_BLINK_MS           100U

/* ==================== STM32 OTA 暂存分区与超时参数 ==================== */

/** Flash 原始暂存分区标签（见 partitions.csv：0x190000, 1MB） */
#define APP_STM32_OTA_PART_LABEL        "stm32_ota"

/** BLE OTA_DATA RAM 聚页窗口大小（每满 4 KB 写一次 Flash 并向 RDK 推送 RX_ACK） */
#define APP_OTA_BLE_WINDOW_SIZE         4096U

/** STM32 OTA 后台任务栈与优先级 */
#define STM32_OTA_TASK_STACK_SIZE       6144U
#define STM32_OTA_TASK_PRIORITY         8U

/** STM32 Bootloader OTA v1 协议超时与重试参数 */
#define OTA_WAIT_READY_TIMEOUT_MS       3000U
#define OTA_HELLO_TIMEOUT_MS            500U
#define OTA_HELLO_MAX_RETRIES           5U
#define OTA_SET_BAUD_TIMEOUT_MS         500U
#define OTA_SET_BAUD_MAX_RETRIES        2U
#define OTA_BEGIN_TIMEOUT_MS            15000U /**< STM32F4 擦扇区较慢，必须 >= 15 s */
#define OTA_BEGIN_MAX_RETRIES           1U
#define OTA_DATA_TIMEOUT_MS             1000U
#define OTA_DATA_MAX_RETRIES            5U
#define OTA_DATA_MAX_OFFSET_JUMPS       32U
#define OTA_VERIFY_TIMEOUT_MS           3000U
#define OTA_VERIFY_MAX_RETRIES          2U
#define OTA_REBOOT_TIMEOUT_MS           1000U
#define OTA_REBOOT_MAX_RETRIES          2U
#define OTA_BOOT_APP_TIMEOUT_MS         5000U
#define OTA_RESCUE_POLL_PERIOD_MS       30U    /**< 上电 250 ms 窗口抢占发送 HELLO 间隔 */
#define OTA_RESCUE_DEFAULT_DURATION_MS  6000U

#ifdef __cplusplus
}
#endif
