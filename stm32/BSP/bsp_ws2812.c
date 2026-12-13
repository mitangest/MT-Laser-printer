/**
  ******************************************************************************
  * @file    bsp_ws2812.c
  * @brief   STM32F407 PB4 (TIM3_CH1 + DMA1_Stream4 Ch5) WS2812B 底层驱动实现
  ******************************************************************************
  */

#include "bsp_ws2812.h"
#include <string.h>

static TIM_HandleTypeDef s_htim3;
static DMA_HandleTypeDef s_hdma_tim3_ch1;

static BspWs2812Color_t s_pixels[BSP_WS2812_LED_COUNT];
static uint8_t          s_brightness = 255U;
static uint8_t          s_ready      = 0U;
static volatile uint8_t s_dma_busy   = 0U;

/* 4 字节对齐以满足 HAL_TIM_PWM_Start_DMA 的 uint32_t* 参数对齐要求 */
static uint16_t s_dma_buf[BSP_WS2812_DMA_BUF_LEN] __attribute__((aligned(4)));

static uint8_t ScaleChannel(uint8_t value, uint8_t brightness)
{
    if ((value == 0U) || (brightness == 0U))
    {
        return 0U;
    }
    if (brightness == 255U)
    {
        return value;
    }
    return (uint8_t)(((uint16_t)value * (uint16_t)brightness + 127U) / 255U);
}

static void EncodeByteMsbFirst(uint16_t *dst, uint8_t byte_val)
{
    for (uint8_t bit = 0U; bit < 8U; bit++)
    {
        dst[bit] = ((byte_val & (uint8_t)(0x80U >> bit)) != 0U)
                       ? BSP_WS2812_BIT1_CCR
                       : BSP_WS2812_BIT0_CCR;
    }
}

void BspWs2812_EncodeFrame(uint16_t *dma_buf, size_t buf_len)
{
    if ((dma_buf == NULL) || (buf_len < BSP_WS2812_DMA_BUF_LEN))
    {
        return;
    }

    /* 1. 前导低电平槽：确保首周期无高电平毛刺 */
    for (size_t i = 0U; i < BSP_WS2812_LEAD_ZERO_SLOTS; i++)
    {
        dma_buf[i] = 0U;
    }

    /* 2. 像素数据：WS2812B 固定 GRB 顺序，每通道高位在前 */
    size_t pos = BSP_WS2812_LEAD_ZERO_SLOTS;
    for (uint16_t led = 0U; led < BSP_WS2812_LED_COUNT; led++)
    {
        uint8_t g = ScaleChannel(s_pixels[led].g, s_brightness);
        uint8_t r = ScaleChannel(s_pixels[led].r, s_brightness);
        uint8_t b = ScaleChannel(s_pixels[led].b, s_brightness);

        EncodeByteMsbFirst(&dma_buf[pos], g);
        pos += 8U;
        EncodeByteMsbFirst(&dma_buf[pos], r);
        pos += 8U;
        EncodeByteMsbFirst(&dma_buf[pos], b);
        pos += 8U;
    }

    /* 3. 尾部复位低电平槽：300 us 连续低电平，满足 WS2812B-V5 >280 us 锁存要求 */
    for (size_t i = 0U; i < BSP_WS2812_RESET_SLOTS; i++)
    {
        dma_buf[pos + i] = 0U;
    }
}

static HAL_StatusTypeDef InitHardware(void)
{
    __HAL_RCC_GPIOB_CLK_ENABLE();
    __HAL_RCC_TIM3_CLK_ENABLE();
    __HAL_RCC_DMA1_CLK_ENABLE();

    /* 配置 PB4 为 TIM3_CH1 (AF2)：摆脱复位态 NJTRST 上拉，开启内部下拉确保空闲时稳态低电平 */
    GPIO_InitTypeDef gpio = {0};
    gpio.Pin       = BSP_WS2812_PIN;
    gpio.Mode      = GPIO_MODE_AF_PP;
    gpio.Pull      = GPIO_PULLDOWN;
    gpio.Speed     = GPIO_SPEED_FREQ_VERY_HIGH;
    gpio.Alternate = GPIO_AF2_TIM3;
    HAL_GPIO_Init(BSP_WS2812_GPIO_PORT, &gpio);

    /* 配置 DMA1_Stream4 Channel 5 -> TIM3_CH1 (Memory -> Peripheral, 16-bit HalfWord) */
    memset(&s_hdma_tim3_ch1, 0, sizeof(s_hdma_tim3_ch1));
    s_hdma_tim3_ch1.Instance                 = DMA1_Stream4;
    s_hdma_tim3_ch1.Init.Channel             = DMA_CHANNEL_5;
    s_hdma_tim3_ch1.Init.Direction           = DMA_MEMORY_TO_PERIPH;
    s_hdma_tim3_ch1.Init.PeriphInc           = DMA_PINC_DISABLE;
    s_hdma_tim3_ch1.Init.MemInc              = DMA_MINC_ENABLE;
    s_hdma_tim3_ch1.Init.PeriphDataAlignment = DMA_PDATAALIGN_HALFWORD;
    s_hdma_tim3_ch1.Init.MemDataAlignment    = DMA_MDATAALIGN_HALFWORD;
    s_hdma_tim3_ch1.Init.Mode                = DMA_NORMAL;
    s_hdma_tim3_ch1.Init.Priority            = DMA_PRIORITY_HIGH;
    s_hdma_tim3_ch1.Init.FIFOMode            = DMA_FIFOMODE_DISABLE;
    if (HAL_DMA_Init(&s_hdma_tim3_ch1) != HAL_OK)
    {
        return HAL_ERROR;
    }

    /* 配置 TIM3：84 MHz / 105 = 800 kHz，向上计数，开启 ARR/CCR 预装载防切周期撕裂 */
    memset(&s_htim3, 0, sizeof(s_htim3));
    s_htim3.Instance               = TIM3;
    s_htim3.Init.Prescaler         = 0U;
    s_htim3.Init.CounterMode       = TIM_COUNTERMODE_UP;
    s_htim3.Init.Period            = BSP_WS2812_TIM_PERIOD;
    s_htim3.Init.ClockDivision     = TIM_CLOCKDIVISION_DIV1;
    s_htim3.Init.AutoReloadPreload = TIM_AUTORELOAD_PRELOAD_ENABLE;
    if (HAL_TIM_Base_Init(&s_htim3) != HAL_OK)
    {
        return HAL_ERROR;
    }

    TIM_ClockConfigTypeDef clk_cfg = {0};
    clk_cfg.ClockSource = TIM_CLOCKSOURCE_INTERNAL;
    if (HAL_TIM_ConfigClockSource(&s_htim3, &clk_cfg) != HAL_OK)
    {
        return HAL_ERROR;
    }

    if (HAL_TIM_PWM_Init(&s_htim3) != HAL_OK)
    {
        return HAL_ERROR;
    }

    TIM_OC_InitTypeDef oc_cfg = {0};
    oc_cfg.OCMode     = TIM_OCMODE_PWM1;
    oc_cfg.Pulse      = 0U;
    oc_cfg.OCPolarity = TIM_OCPOLARITY_HIGH;
    oc_cfg.OCFastMode = TIM_OCFAST_DISABLE;
    if (HAL_TIM_PWM_ConfigChannel(&s_htim3, &oc_cfg, TIM_CHANNEL_1) != HAL_OK)
    {
        return HAL_ERROR;
    }

    __HAL_LINKDMA(&s_htim3, hdma[TIM_DMA_ID_CC1], s_hdma_tim3_ch1);

    /* 中断优先级 6：与现有串口 DMA 一致，不高于 USB_OTG_FS(5) 与 FreeRTOS 系统调用上限(5) */
    HAL_NVIC_SetPriority(DMA1_Stream4_IRQn, 6U, 0U);
    HAL_NVIC_EnableIRQ(DMA1_Stream4_IRQn);

    return HAL_OK;
}

HAL_StatusTypeDef BspWs2812_Init(void)
{
    if (s_ready != 0U)
    {
        return HAL_OK;
    }

    memset(s_pixels, 0, sizeof(s_pixels));
    s_brightness = 255U;
    s_dma_busy   = 0U;

    if (InitHardware() != HAL_OK)
    {
        s_ready = 0U;
        return HAL_ERROR;
    }

    s_ready = 1U;

    /* 上电先发送一帧全灭数据，确保 WS2812B 脱离上电不确定状态 */
    HAL_StatusTypeDef st = BspWs2812_Show();
    if (st != HAL_OK)
    {
        s_ready = 0U;
        return st;
    }
    return HAL_OK;
}

HAL_StatusTypeDef BspWs2812_SetPixel(uint16_t index, uint8_t r, uint8_t g, uint8_t b)
{
    if ((s_ready == 0U) || (index >= BSP_WS2812_LED_COUNT))
    {
        return HAL_ERROR;
    }
    s_pixels[index].r = r;
    s_pixels[index].g = g;
    s_pixels[index].b = b;
    return HAL_OK;
}

HAL_StatusTypeDef BspWs2812_SetAll(uint8_t r, uint8_t g, uint8_t b)
{
    if (s_ready == 0U)
    {
        return HAL_ERROR;
    }
    for (uint16_t i = 0U; i < BSP_WS2812_LED_COUNT; i++)
    {
        s_pixels[i].r = r;
        s_pixels[i].g = g;
        s_pixels[i].b = b;
    }
    return HAL_OK;
}

HAL_StatusTypeDef BspWs2812_GetPixel(uint16_t index, BspWs2812Color_t *out_color)
{
    if ((out_color == NULL) || (index >= BSP_WS2812_LED_COUNT))
    {
        return HAL_ERROR;
    }
    *out_color = s_pixels[index];
    return HAL_OK;
}

void BspWs2812_SetBrightness(uint8_t brightness)
{
    s_brightness = brightness;
}

uint8_t BspWs2812_GetBrightness(void)
{
    return s_brightness;
}

HAL_StatusTypeDef BspWs2812_Clear(void)
{
    HAL_StatusTypeDef st = BspWs2812_SetAll(0U, 0U, 0U);
    if (st != HAL_OK)
    {
        return st;
    }
    return BspWs2812_Show();
}

HAL_StatusTypeDef BspWs2812_Show(void)
{
    if (s_ready == 0U)
    {
        return HAL_ERROR;
    }
    if (s_dma_busy != 0U)
    {
        return HAL_BUSY;
    }

    BspWs2812_EncodeFrame(s_dma_buf, BSP_WS2812_DMA_BUF_LEN);

    /* 清零计数器与比较寄存器并触发一次软件更新，确保 DMA 启动瞬间输出稳态低电平 */
    __HAL_TIM_SET_COUNTER(&s_htim3, 0U);
    __HAL_TIM_SET_COMPARE(&s_htim3, TIM_CHANNEL_1, 0U);
    s_htim3.Instance->EGR = TIM_EGR_UG;
    __HAL_TIM_CLEAR_FLAG(&s_htim3, TIM_FLAG_UPDATE | TIM_FLAG_CC1);

    s_dma_busy = 1U;
    HAL_StatusTypeDef st = HAL_TIM_PWM_Start_DMA(
        &s_htim3,
        TIM_CHANNEL_1,
        (const uint32_t *)(const void *)s_dma_buf,
        (uint16_t)BSP_WS2812_DMA_BUF_LEN
    );
    if (st != HAL_OK)
    {
        s_dma_busy = 0U;
        return st;
    }
    return HAL_OK;
}

HAL_StatusTypeDef BspWs2812_ShowBlocking(uint32_t timeout_ms)
{
    if (s_ready == 0U)
    {
        return HAL_ERROR;
    }

    uint32_t start = HAL_GetTick();
    while (s_dma_busy != 0U)
    {
        if ((uint32_t)(HAL_GetTick() - start) >= timeout_ms)
        {
            return HAL_TIMEOUT;
        }
    }
    return BspWs2812_Show();
}

uint8_t BspWs2812_IsBusy(void)
{
    return s_dma_busy;
}

uint8_t BspWs2812_IsReady(void)
{
    return s_ready;
}

void BspWs2812_DmaIrqHandler(void)
{
    HAL_DMA_IRQHandler(&s_hdma_tim3_ch1);
}

void BspWs2812_OnPwmPulseFinished(TIM_HandleTypeDef *htim)
{
    if ((htim != NULL) && (htim->Instance == TIM3))
    {
        (void)HAL_TIM_PWM_Stop_DMA(htim, TIM_CHANNEL_1);
        __HAL_TIM_SET_COMPARE(htim, TIM_CHANNEL_1, 0U);
        s_dma_busy = 0U;
    }
}

void BspWs2812_OnPwmError(TIM_HandleTypeDef *htim)
{
    if ((htim != NULL) && (htim->Instance == TIM3))
    {
        (void)HAL_TIM_PWM_Stop_DMA(htim, TIM_CHANNEL_1);
        __HAL_TIM_SET_COMPARE(htim, TIM_CHANNEL_1, 0U);
        s_dma_busy = 0U;
    }
}

void HAL_TIM_PWM_PulseFinishedCallback(TIM_HandleTypeDef *htim)
{
    BspWs2812_OnPwmPulseFinished(htim);
}

void HAL_TIM_ErrorCallback(TIM_HandleTypeDef *htim)
{
    BspWs2812_OnPwmError(htim);
}
