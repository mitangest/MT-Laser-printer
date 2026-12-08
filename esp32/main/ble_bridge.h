#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "protocol_crc.h"

#ifdef __cplusplus
extern "C" {
#endif

/** BLE 连接状态变更回调（供主程序联动状态 LED） */
typedef void (*ble_bridge_conn_cb_t)(bool connected, void *user_ctx);

typedef struct {
    ble_bridge_conn_cb_t on_conn_change;
    void *user_ctx;
} ble_bridge_config_t;

/** 初始化 NimBLE 外设协议栈、GATT 服务（NUS + STM32 OTA）与背压发送任务 */
esp_err_t ble_bridge_init(const ble_bridge_config_t *cfg);

/**
 * @brief 将 STM32 上行文本帧投入 BLE 发送调度器：
 *        - $ACK / $NAK / $EVT 进高优先级可靠 FIFO，严禁丢弃；
 *        - $TEL 进入单槽最新帧覆盖缓冲（Latest-Value Coalescing），绝不积压。
 */
void ble_bridge_enqueue_stm32_text(stm32_msg_type_t type, const char *raw_frame, size_t len);

/** 将 STM32 OTA 状态文本投入 OTA_CTRL Notify 队列 */
void ble_bridge_notify_ota_ctrl(const char *text);

/** 查询 BLE 连接与当前协商 MTU 状态 */
bool     ble_bridge_is_connected(void);
uint16_t ble_bridge_get_mtu(void);

#ifdef __cplusplus
}
#endif
