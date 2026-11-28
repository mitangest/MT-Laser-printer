/**
  ******************************************************************************
  * @file    esp_link.h
  * @brief   ESP32-B 反向控制指令协议解析器（$CMD,...*CS 校验 + 路由表分发）
  ******************************************************************************
  */

#ifndef __ESP_LINK_H
#define __ESP_LINK_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include <stddef.h>
#include <stdint.h>

typedef struct
{
    DemoShape_t (*get_demo_cursor)(void);
    void        (*set_demo_cursor)(DemoShape_t shape);
    void        (*switch_menu)(int8_t menu_or_next); /* -1=NEXT, 0..2=指定菜单页 */
} EspLinkUiHooks_t;

/* 初始化 ESP32-B 指令接收器并注册 UI 协作回调 */
void EspLink_Init(const EspLinkUiHooks_t *ui_hooks);

/* 排空 USART2 环形缓冲并按行/超时断帧解析指令 */
void EspLink_ProcessRx(uint32_t now);

/* 共享辅助：计算 NMEA 风格异或校验和 */
uint8_t EspLink_CalcXor(const char *s, size_t len);

#ifdef __cplusplus
}
#endif

#endif /* __ESP_LINK_H */
