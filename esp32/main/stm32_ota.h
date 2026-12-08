#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "protocol_crc.h"

#ifdef __cplusplus
extern "C" {
#endif

/** ESP32 STM32-OTA 代理状态 */
typedef enum {
    STM32_OTA_STATE_IDLE = 0,
    STM32_OTA_STATE_ERASING_STAGE,
    STM32_OTA_STATE_RECEIVING,
    STM32_OTA_STATE_VERIFYING,
    STM32_OTA_STATE_FLASHING,
    STM32_OTA_STATE_RESCUING,
} stm32_ota_state_t;

/** 向 BLE OTA_CTRL 特征发送上行状态文本通知的回调 */
typedef void (*stm32_ota_notify_cb_t)(const char *text, void *user_ctx);

/** OTA 活跃态变更回调（供主程序联动状态 LED 快闪） */
typedef void (*stm32_ota_activity_cb_t)(bool active, void *user_ctx);

typedef struct {
    stm32_ota_notify_cb_t on_notify;
    stm32_ota_activity_cb_t on_activity;
    void *user_ctx;
} stm32_ota_config_t;

/** 初始化 stm32_ota Flash 暂存分区与后台烧录任务 */
esp_err_t stm32_ota_init(const stm32_ota_config_t *cfg);

/** 处理 BLE OTA_CTRL 写入的控制命令（START / COMMIT / ABORT / QUERY / RESCUE） */
void stm32_ota_handle_ctrl_cmd(const char *cmd_str, uint16_t ble_mtu);

/** 处理 BLE OTA_DATA 写入的二进制分片（前 4 字节小端 u32 偏移 + 固件数据） */
void stm32_ota_handle_data_chunk(const uint8_t *data, size_t len);

/** BLE 断开时调用：若仅在接收暂存阶段则安全重置；若已在串口烧录 STM32 则保持本地完成防变砖 */
void stm32_ota_on_ble_disconnect(void);

/** UART2 后台检测到 STM32 Bootloader OTA_EVT_READY 时调用，通过 OTA_CTRL 主动上报救砖告警 */
void stm32_ota_on_bl_ready(const ota_info_payload_t *info, bool rescue_needed);

/** 查询当前是否正在暂存/烧录/救砖 */
bool stm32_ota_is_active(void);

/** 查询当前 OTA 状态枚举与字符串 */
stm32_ota_state_t stm32_ota_get_state(void);
const char *stm32_ota_state_to_str(stm32_ota_state_t st);

#ifdef __cplusplus
}
#endif
