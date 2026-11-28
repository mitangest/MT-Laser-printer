/**
  ******************************************************************************
  * @file    oled_ssd1306.h
  * @brief   江协科技同款 0.96寸 4针 SSD1306 OLED 软件 I2C 驱动 (PB12=SCL, PB13=SDA)
  *          内置 8x16 ASCII 与 16x16 点阵宋体中文字库，支持未接屏幕防卡死与热插拔重连
  ******************************************************************************
  */

#ifndef __OLED_SSD1306_H
#define __OLED_SSD1306_H

#ifdef __cplusplus
extern "C" {
#endif

#include "main.h"
#include <stdint.h>

/* 初始化 SSD1306 屏幕并清空显存 */
void OLED_Init(void);

/* 清空本地显存缓冲区 */
void OLED_ClearBuffer(void);

/* 在第 row 行 (0..3，每行高 16px，宽 128px) 绘制 UTF-8 中英文混合字符串并自动擦除行尾残影 */
void OLED_DrawRow(uint8_t row, const char *utf8_str, uint8_t invert);

/* 将显存缓冲区刷新到屏幕（若屏幕暂未接线则快速跳过不阻塞，接上后自动重连初始化） */
void OLED_Refresh(void);

/* 查询当前是否检测到 OLED 应答 */
uint8_t OLED_IsOnline(void);

#ifdef __cplusplus
}
#endif

#endif /* __OLED_SSD1306_H */
