#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "driver/uart.h"
#include "esp_err.h"
#include "protocol_crc.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 默认同步文本命令等待应答超时（毫秒） */
#define STM32_UART_CMD_TIMEOUT_MS       1000U

/** UART2 双模式链路工作状态 */
typedef enum {
    STM32_MODE_TEXT = 0,          /**< App 文本中继模式（后台同步监听 AA 55 01 80 救砖帧） */
    STM32_MODE_BOOTLOADER_RESCUE, /**< 监测到 STM32 停留在 Bootloader 救援态 */
    STM32_MODE_OTA,               /**< 正在通过本地串口执行 Bootloader OTA v1 二进制刷写 */
} stm32_link_mode_t;

/** 内部同步命令应答（供上电自检 PING/INFO 与 OTA_ENTER 使用） */
typedef struct {
    bool is_ack;
    uint32_t seq;
    char cmd[32];
    char extra[160];
    stm32_nak_err_t err_code;
    char reason[96];
} stm32_cmd_reply_t;

/** 上行已校验完整文本帧回调（供 ble_bridge 按类型路由至高优 FIFO 或单槽覆盖） */
typedef void (*stm32_uart_text_cb_t)(stm32_msg_type_t type,
                                     const char *raw_frame,
                                     size_t raw_len,
                                     const stm32_text_msg_t *parsed,
                                     void *user_ctx);

/** 后台监测到 STM32 Bootloader OTA_EVT_READY (AA 55 01 80) 回调 */
typedef void (*stm32_uart_bl_ready_cb_t)(const ota_info_payload_t *bl_info,
                                         bool rescue_needed,
                                         void *user_ctx);

typedef struct {
    uart_port_t uart_num;
    int tx_gpio;
    int rx_gpio;
    uint32_t baudrate;
    stm32_uart_text_cb_t on_text_frame;
    stm32_uart_bl_ready_cb_t on_bl_ready;
    void *user_ctx;
} stm32_uart_config_t;

/* ==================== 初始化与状态查询 ==================== */

esp_err_t stm32_uart_init(const stm32_uart_config_t *cfg);

stm32_link_mode_t stm32_uart_get_mode(void);
void stm32_uart_set_mode(stm32_link_mode_t mode);

bool stm32_uart_is_rescue_mode(void);
bool stm32_uart_get_bl_info(ota_info_payload_t *out_info);
uint32_t stm32_uart_get_baudrate(void);
esp_err_t stm32_uart_set_baudrate(uint32_t baudrate);

const char *stm32_uart_get_status_str(uint32_t offline_timeout_ms);

/* ==================== 中继透传与安全守护发送接口 ==================== */

/**
 * @brief 将校验通过的 BLE 下行完整文本帧（含 \r\n）转发至 UART2
 * @param is_estop true 时绕过常规命令互斥锁以最高优先级直写 UART2
 */
esp_err_t stm32_uart_relay_text_frame(const char *frame, size_t len, bool is_estop);

/**
 * @brief BLE 断开时强制连续向 STM32 注入两条停止帧（仅文本模式下生效，不干扰本地 OTA 烧录）：
 *        $CMD,0,HOLD=STOP*50\r\n 与 $CMD,0,Z_HOLD=STOP*55\r\n
 */
esp_err_t stm32_uart_inject_disconnect_stop(void);

/**
 * @brief 发送带指定 seq 的同步文本命令并等待对应 $ACK/$NAK（供上电 PING/INFO 及 OTA_ENTER 使用）
 * @param seq 传 0 表示自动分配递增序号；非 0 则使用指定序号（如 1/3/9）
 */
esp_err_t stm32_uart_send_cmd_sync(uint32_t seq, const char *op_and_args,
                                   uint32_t timeout_ms, stm32_cmd_reply_t *out_reply);

/* ==================== 供 stm32_ota 使用的二进制帧与 BOOT 事件原语 ==================== */

esp_err_t stm32_uart_write_binary(const uint8_t *data, size_t len);
void      stm32_uart_flush_input(void);
void      stm32_uart_flush_ota_rx_queue(void);
bool      stm32_uart_recv_ota_frame(ota_frame_t *out_frame, uint32_t timeout_ms);

void      stm32_uart_arm_boot_wait(void);
bool      stm32_uart_wait_boot_evt(uint32_t timeout_ms, char *out_detail, size_t detail_size);

#ifdef __cplusplus
}
#endif
