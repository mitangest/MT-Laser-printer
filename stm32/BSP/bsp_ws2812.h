/**
  ******************************************************************************
  * @file    bsp_ws2812.h
  * @brief   STM32F407 PB4 (TIM3_CH1 + DMA1_Stream4 Ch5) WS2812B 单总线底层驱动
  *
  * 硬件与时序说明（兼容 WS2812B-V5 与经典 WS2812B）：
  *   - 数据引脚：PB4（LQFP100 脚 90，GPIO_AF2_TIM3，推挽输出 + 内部下拉，极高速）
  *   - 定时器：TIM3（APB1 定时器时钟 84 MHz，PSC=0，ARR=104 -> 800 kHz / 1.25 us）
  *   - DMA 通道：DMA1_Stream4 Channel 5（TIM3_CH1，16 位半字，Normal，高优先级）
  *   - 码元时序：0 码 CCR=28（333 ns 高 / 917 ns 低），1 码 CCR=58（690 ns 高 / 560 ns 低）
  *   - 帧格式：2 槽前导低电平（消首脉冲毛刺）+ 24×N 位 GRB MSB-first + 240 槽复位低电平（300 us > 280 us）
  *   - FreeRTOS 友好：全程硬件 PWM+DMA 非阻塞发送，无需关闭全局中断，不影响 USB 与三路电机串口
  ******************************************************************************
  */
#ifndef BSP_WS2812_H
#define BSP_WS2812_H

#include "main.h"
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 默认驱动 64 颗接在 PB4 的 WS2812B，支持通过编译宏调整灯珠数量 */
#ifndef BSP_WS2812_LED_COUNT
#define BSP_WS2812_LED_COUNT         64U
#endif

#define BSP_WS2812_TIM_PERIOD        104U  /* 84 MHz / (104 + 1) = 800 kHz (1.25 us/bit) */
#define BSP_WS2812_BIT0_CCR          28U   /* 28 / 84 MHz = 333.3 ns (满足 V5 220..380 ns 与旧版 250..550 ns) */
#define BSP_WS2812_BIT1_CCR          58U   /* 58 / 84 MHz = 690.5 ns (满足 V5 580..1000 ns 与旧版 650..950 ns) */
#define BSP_WS2812_LEAD_ZERO_SLOTS   2U    /* 2.5 us 前导低电平，吸收 OC1PE 影子寄存器首周期 */
#define BSP_WS2812_RESET_SLOTS       240U  /* 240 * 1.25 us = 300 us 低电平锁存（满足 WS2812B-V5 >280 us） */
#define BSP_WS2812_BITS_PER_LED      24U

#define BSP_WS2812_DMA_BUF_LEN       (BSP_WS2812_LEAD_ZERO_SLOTS + \
                                      (BSP_WS2812_LED_COUNT * BSP_WS2812_BITS_PER_LED) + \
                                      BSP_WS2812_RESET_SLOTS)

#define BSP_WS2812_PIN               GPIO_PIN_4
#define BSP_WS2812_GPIO_PORT         GPIOB

typedef struct
{
    uint8_t r;
    uint8_t g;
    uint8_t b;
} BspWs2812Color_t;

/**
 * @brief 初始化 PB4 (TIM3_CH1) 与 DMA1_Stream4，并发送一帧全灭数据确保上电暗态。
 * @note  幂等设计，须在 HAL_Init / SystemClock_Config / MX_DMA_Init 之后调用。
 */
HAL_StatusTypeDef BspWs2812_Init(void);

/**
 * @brief 设置指定序号灯珠的逻辑 RGB 值（仅更新帧缓冲，需调用 Show 才输出）。
 */
HAL_StatusTypeDef BspWs2812_SetPixel(uint16_t index, uint8_t r, uint8_t g, uint8_t b);

/**
 * @brief 将所有灯珠设置为同一逻辑 RGB 值（仅更新帧缓冲，需调用 Show 才输出）。
 */
HAL_StatusTypeDef BspWs2812_SetAll(uint8_t r, uint8_t g, uint8_t b);

/**
 * @brief 读取指定序号灯珠当前保存的逻辑 RGB 值（不受全局亮度缩放损毁）。
 */
HAL_StatusTypeDef BspWs2812_GetPixel(uint16_t index, BspWs2812Color_t *out_color);

/**
 * @brief 设置全局亮度缩放因子（0=全灭，255=100% 原值，保留各灯珠原始色相）。
 */
void BspWs2812_SetBrightness(uint8_t brightness);

/**
 * @brief 获取当前全局亮度缩放因子（0..255）。
 */
uint8_t BspWs2812_GetBrightness(void);

/**
 * @brief 清空所有灯珠为 (0, 0, 0) 并立即发起一次 DMA 刷新。
 */
HAL_StatusTypeDef BspWs2812_Clear(void);

/**
 * @brief 将当前像素缓冲与全局亮度按 GRB MSB-first 编码为 PWM CCR 序列（便于测试与复用）。
 */
void BspWs2812_EncodeFrame(uint16_t *dma_buf, size_t buf_len);

/**
 * @brief 非阻塞发起一次 PWM+DMA 帧刷新；若上一帧尚未发完返回 HAL_BUSY。
 */
HAL_StatusTypeDef BspWs2812_Show(void);

/**
 * @brief 等待上一帧 DMA 完成后发起新刷新；超时返回 HAL_TIMEOUT。
 */
HAL_StatusTypeDef BspWs2812_ShowBlocking(uint32_t timeout_ms);

/**
 * @brief 查询 DMA 当前是否正在发送帧数据（1=忙，0=空闲）。
 */
uint8_t BspWs2812_IsBusy(void);

/**
 * @brief 查询驱动是否已成功初始化（1=就绪，0=未就绪）。
 */
uint8_t BspWs2812_IsReady(void);

/**
 * @brief DMA1_Stream4 中断分发入口，由 stm32f4xx_it.c 的 DMA1_Stream4_IRQHandler 调用。
 */
void BspWs2812_DmaIrqHandler(void);

/**
 * @brief TIM3 PWM DMA 传输完成 / 错误回调处理函数（内部已绑定 HAL 弱回调）。
 */
void BspWs2812_OnPwmPulseFinished(TIM_HandleTypeDef *htim);
void BspWs2812_OnPwmError(TIM_HandleTypeDef *htim);

#ifdef __cplusplus
}
#endif

#endif /* BSP_WS2812_H */
