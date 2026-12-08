#pragma once

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 板载状态 LED 显示模式 */
typedef enum {
    STATUS_LED_SLOW_BLINK = 0, /**< 慢闪：BLE 广播等待 RDK X5 连接 */
    STATUS_LED_SOLID_ON,       /**< 常亮：BLE 已连接且处于正常中继状态 */
    STATUS_LED_FAST_BLINK,     /**< 快闪：正在执行 STM32 OTA 或检测到 STM32 处于 Bootloader 救砖态 */
} status_led_mode_t;

esp_err_t status_led_init(void);
void      status_led_set_mode(status_led_mode_t mode);

#ifdef __cplusplus
}
#endif
