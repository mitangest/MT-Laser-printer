/**
  ******************************************************************************
  * @file    bsp_oled_ssd1306.h
  * @brief   0.96寸 4针 SSD1306 OLED 硬件 I2C1 驱动 (PB8=SCL, PB9=SDA, 400kHz)
  *          支持差分页刷新、单页非阻塞步进刷新、I2C BUSY 自愈与热插拔自动重连
  ******************************************************************************
  */

#ifndef __BSP_OLED_SSD1306_H
#define __BSP_OLED_SSD1306_H

#ifdef __cplusplus
extern "C" {
#endif

#include "main.h"
#include <stdint.h>

/* 初始化硬件 I2C1 (PB8/PB9) 与 SSD1306 屏幕并清空显存 */
void OLED_Init(void);

/* 清空本地显存缓冲区 */
void OLED_ClearBuffer(void);

/* 在第 row 行 (0..3，每行高 16px，宽 128px) 绘制 UTF-8 中英文混合字符串并自动擦除行尾残影 */
void OLED_DrawRow(uint8_t row, const char *utf8_str, uint8_t invert);

/* 将所有变更页一次性同步刷新到屏幕（用于初始化或空闲全量刷新） */
void OLED_Refresh(void);

/* 单页步进非阻塞刷新：每次调用最多刷新 1 个变更页（400kHz 下约 3.0 ms），返回 1 表示仍有待刷页 */
uint8_t OLED_RefreshStep(void);

/* 查询当前是否存在待同步到屏幕的脏页 */
uint8_t OLED_HasDirtyPages(void);

/* 查询当前是否检测到 OLED 应答 */
uint8_t OLED_IsOnline(void);

#ifdef __cplusplus
}
#endif

#endif /* __BSP_OLED_SSD1306_H */
