#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../BSP/bsp_ws2812.c"
#include "app_rgb.h"

GPIO_TypeDef       test_gpiob;
TIM_TypeDef        test_tim3;
DMA_Stream_TypeDef test_dma1_stream4;

static GPIO_TypeDef     *last_gpio_port;
static GPIO_InitTypeDef  last_gpio_cfg;
static DMA_InitTypeDef   last_dma_cfg;
static TIM_Base_InitTypeDef last_tim_cfg;
static int               last_irqn = -1;
static uint32_t          last_irq_prio = 99U;
static unsigned          irq_enabled_cnt;
static unsigned          dma_starts, dma_stops, dma_irq_calls;
static uint16_t          captured_dma[BSP_WS2812_DMA_BUF_LEN];
static uint16_t          captured_len;
static TIM_HandleTypeDef *active_htim;
static int               fail_step;
static uint32_t          fake_tick;

void HAL_GPIO_Init(GPIO_TypeDef *port, GPIO_InitTypeDef *init)
{
    last_gpio_port = port;
    last_gpio_cfg  = *init;
}

HAL_StatusTypeDef HAL_DMA_Init(DMA_HandleTypeDef *hdma)
{
    if (fail_step == 1) return HAL_ERROR;
    last_dma_cfg = hdma->Init;
    return HAL_OK;
}

void HAL_DMA_IRQHandler(DMA_HandleTypeDef *hdma)
{
    (void)hdma;
    dma_irq_calls++;
    if (active_htim != NULL)
    {
        HAL_TIM_PWM_PulseFinishedCallback(active_htim);
    }
}

HAL_StatusTypeDef HAL_TIM_Base_Init(TIM_HandleTypeDef *htim)
{
    if (fail_step == 2) return HAL_ERROR;
    last_tim_cfg = htim->Init;
    return HAL_OK;
}

HAL_StatusTypeDef HAL_TIM_ConfigClockSource(TIM_HandleTypeDef *htim, TIM_ClockConfigTypeDef *cfg)
{
    (void)htim;
    (void)cfg;
    return (fail_step == 3) ? HAL_ERROR : HAL_OK;
}

HAL_StatusTypeDef HAL_TIM_PWM_Init(TIM_HandleTypeDef *htim)
{
    (void)htim;
    return (fail_step == 4) ? HAL_ERROR : HAL_OK;
}

HAL_StatusTypeDef HAL_TIM_PWM_ConfigChannel(TIM_HandleTypeDef *htim, TIM_OC_InitTypeDef *cfg, uint32_t channel)
{
    (void)htim;
    assert(channel == TIM_CHANNEL_1);
    assert(cfg->OCMode == TIM_OCMODE_PWM1);
    assert(cfg->Pulse == 0U);
    return (fail_step == 5) ? HAL_ERROR : HAL_OK;
}

HAL_StatusTypeDef HAL_TIM_PWM_Start_DMA(TIM_HandleTypeDef *htim, uint32_t channel, const uint32_t *pData, uint16_t length)
{
    assert(htim->Instance == TIM3);
    assert(channel == TIM_CHANNEL_1);
    if (fail_step == 6) return HAL_ERROR;
    assert(length == BSP_WS2812_DMA_BUF_LEN);
    memcpy(captured_dma, pData, (size_t)length * sizeof(uint16_t));
    captured_len = length;
    active_htim  = htim;
    dma_starts++;
    return HAL_OK;
}

HAL_StatusTypeDef HAL_TIM_PWM_Stop_DMA(TIM_HandleTypeDef *htim, uint32_t channel)
{
    assert(htim->Instance == TIM3);
    assert(channel == TIM_CHANNEL_1);
    dma_stops++;
    active_htim = NULL;
    return HAL_OK;
}

void HAL_NVIC_SetPriority(int irqn, uint32_t preempt, uint32_t sub)
{
    (void)sub;
    last_irqn     = irqn;
    last_irq_prio = preempt;
}

void HAL_NVIC_EnableIRQ(int irqn)
{
    assert(irqn == DMA1_Stream4_IRQn);
    irq_enabled_cnt++;
}

uint32_t HAL_GetTick(void)
{
    return fake_tick++;
}

static void assert_byte_bits(const uint16_t *slots, uint8_t expected)
{
    for (uint8_t b = 0U; b < 8U; b++)
    {
        uint16_t want = ((expected & (uint8_t)(0x80U >> b)) != 0U)
                            ? BSP_WS2812_BIT1_CCR
                            : BSP_WS2812_BIT0_CCR;
        assert(slots[b] == want);
    }
}

int main(void)
{
    /* 1. 未初始化时所有操作必须拒绝 */
    assert(BspWs2812_IsReady() == 0U);
    assert(BspWs2812_SetPixel(0U, 255U, 0U, 0U) == HAL_ERROR);
    assert(BspWs2812_SetAll(10U, 20U, 30U) == HAL_ERROR);
    assert(BspWs2812_Show() == HAL_ERROR);
    assert(BspWs2812_ShowBlocking(10U) == HAL_ERROR);

    /* 2. 初始化失败回滚 */
    fail_step = 1;
    assert(BspWs2812_Init() == HAL_ERROR);
    assert(BspWs2812_IsReady() == 0U);
    fail_step = 6;
    assert(BspWs2812_Init() == HAL_ERROR);
    assert(BspWs2812_IsReady() == 0U);
    assert(BspWs2812_IsBusy() == 0U);

    /* 3. 正常初始化：核对 PB4 / TIM3 / DMA1_Stream4 参数及上电全灭帧 */
    fail_step = 0;
    irq_enabled_cnt = 0U;
    assert(BspWs2812_Init() == HAL_OK);
    assert(BspWs2812_IsReady() == 1U);
    assert(BspWs2812_IsBusy() == 1U);
    assert(last_gpio_port == GPIOB);
    assert(last_gpio_cfg.Pin == GPIO_PIN_4);
    assert(last_gpio_cfg.Mode == GPIO_MODE_AF_PP);
    assert(last_gpio_cfg.Pull == GPIO_PULLDOWN);
    assert(last_gpio_cfg.Speed == GPIO_SPEED_FREQ_VERY_HIGH);
    assert(last_gpio_cfg.Alternate == GPIO_AF2_TIM3);
    assert(last_tim_cfg.Prescaler == 0U);
    assert(last_tim_cfg.Period == 104U);
    assert(last_dma_cfg.Channel == DMA_CHANNEL_5);
    assert(last_dma_cfg.Direction == DMA_MEMORY_TO_PERIPH);
    assert(last_dma_cfg.PeriphDataAlignment == DMA_PDATAALIGN_HALFWORD);
    assert(last_dma_cfg.MemDataAlignment == DMA_MDATAALIGN_HALFWORD);
    assert(last_dma_cfg.Mode == DMA_NORMAL);
    assert(last_dma_cfg.Priority == DMA_PRIORITY_HIGH);
    assert(last_irqn == DMA1_Stream4_IRQn);
    assert(last_irq_prio == 6U);
    assert(irq_enabled_cnt == 1U);
    assert(dma_starts == 1U);
    assert(captured_len == BSP_WS2812_DMA_BUF_LEN);

    /* 验证上电首帧为 64 颗全灭：前导 0 + 64×24 位 BIT0 + 240 槽 0 (300 us reset) */
    assert(BSP_WS2812_LED_COUNT == 64U);
    for (size_t i = 0U; i < BSP_WS2812_LEAD_ZERO_SLOTS; i++)
    {
        assert(captured_dma[i] == 0U);
    }
    for (size_t led = 0U; led < BSP_WS2812_LED_COUNT; led++)
    {
        size_t base = BSP_WS2812_LEAD_ZERO_SLOTS + (led * 24U);
        assert_byte_bits(&captured_dma[base + 0U], 0U);
        assert_byte_bits(&captured_dma[base + 8U], 0U);
        assert_byte_bits(&captured_dma[base + 16U], 0U);
    }
    for (size_t i = 0U; i < BSP_WS2812_RESET_SLOTS; i++)
    {
        assert(captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + (BSP_WS2812_LED_COUNT * 24U) + i] == 0U);
    }

    /* 4. 忙锁与超时保护 */
    assert(BspWs2812_Show() == HAL_BUSY);
    assert(BspWs2812_ShowBlocking(3U) == HAL_TIMEOUT);

    /* 模拟 DMA1_Stream4 中断完成回调，释放忙锁并停止 PWM DMA */
    BspWs2812_DmaIrqHandler();
    assert(dma_irq_calls == 1U);
    assert(dma_stops == 1U);
    assert(BspWs2812_IsBusy() == 0U);
    assert(test_tim3.CCR1 == 0U);

    /* 5. 幂等初始化不会重复下发或清空当前像素；验证 64 颗首/中/尾索引及越界拦截 */
    assert(BspWs2812_SetPixel(0U, 0xA5U, 0x5AU, 0xF0U) == HAL_OK);
    assert(BspWs2812_SetPixel(31U, 0x11U, 0x22U, 0x33U) == HAL_OK);
    assert(BspWs2812_SetPixel(63U, 0xF1U, 0x0FU, 0x88U) == HAL_OK);
    assert(BspWs2812_SetPixel(BSP_WS2812_LED_COUNT, 1U, 2U, 3U) == HAL_ERROR);
    assert(BspWs2812_Init() == HAL_OK);
    assert(dma_starts == 1U);

    BspWs2812Color_t c = {0};
    assert(BspWs2812_GetPixel(0U, &c) == HAL_OK);
    assert(c.r == 0xA5U && c.g == 0x5AU && c.b == 0xF0U);
    assert(BspWs2812_GetPixel(63U, &c) == HAL_OK);
    assert(c.r == 0xF1U && c.g == 0x0FU && c.b == 0x88U);
    assert(BspWs2812_GetPixel(0U, NULL) == HAL_ERROR);

    /* 6. 验证严格 GRB MSB-first 编码（100% 亮度，含第 0、31、63 颗灯珠） */
    assert(BspWs2812_Show() == HAL_OK);
    assert(dma_starts == 2U);
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 0U],  0x5AU); /* LED0 G */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 8U],  0xA5U); /* LED0 R */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 16U], 0xF0U); /* LED0 B */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + (31U * 24U) + 0U],  0x22U); /* LED31 G */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + (31U * 24U) + 8U],  0x11U); /* LED31 R */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + (31U * 24U) + 16U], 0x33U); /* LED31 B */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + (63U * 24U) + 0U],  0x0FU); /* LED63 G */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + (63U * 24U) + 8U],  0xF1U); /* LED63 R */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + (63U * 24U) + 16U], 0x88U); /* LED63 B */

    /* 模拟 DMA 错误回调也能安全释放忙锁 */
    HAL_TIM_ErrorCallback(active_htim);
    assert(dma_stops == 2U);
    assert(BspWs2812_IsBusy() == 0U);

    /* 7. 全局亮度缩放：50% 与 0% 不损毁逻辑 RGB */
    BspWs2812_SetBrightness(128U);
    assert(BspWs2812_GetBrightness() == 128U);
    assert(BspWs2812_Show() == HAL_OK);
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 0U],  45U);  /* round(90*128/255)=45 */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 8U],  83U);  /* round(165*128/255)=83 */
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 16U], 120U); /* round(240*128/255)=120 */
    BspWs2812_DmaIrqHandler();

    BspWs2812_SetBrightness(0U);
    assert(BspWs2812_Show() == HAL_OK);
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 0U],  0U);
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 8U],  0U);
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 16U], 0U);
    BspWs2812_DmaIrqHandler();

    /* 原始 RGB 完好无损 */
    assert(BspWs2812_GetPixel(0U, &c) == HAL_OK);
    assert(c.r == 0xA5U && c.g == 0x5AU && c.b == 0xF0U);

    /* 8. Clear 清空像素并下发全灭帧 */
    BspWs2812_SetBrightness(255U);
    assert(BspWs2812_Clear() == HAL_OK);
    assert(BspWs2812_GetPixel(0U, &c) == HAL_OK);
    assert(c.r == 0U && c.g == 0U && c.b == 0U);
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 0U],  0U);
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 8U],  0U);
    assert_byte_bits(&captured_dma[BSP_WS2812_LEAD_ZERO_SLOTS + 16U], 0U);
    BspWs2812_DmaIrqHandler();

    /* 9. AppRgb 业务灯效状态机与急停全红 / 出光警示橙强制覆盖验证 */
    AppRgb_Init();
    AppRgbSnapshot_t rs;
    AppRgb_Tick(100U, 1U, 0U, 0U); /* AUTO 空闲 -> 翠绿 #1E9E6E */
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.mode == APP_RGB_MODE_AUTO && rs.override_state == APP_RGB_OVR_NONE);
    assert(rs.eff_r == 30U && rs.eff_g == 158U && rs.eff_b == 110U);
    assert(BspWs2812_GetPixel(63U, &c) == HAL_OK && c.r == 30U && c.g == 158U && c.b == 110U);

    /* 稳态空闲不重复触发 DMA */
    unsigned before_dma = dma_starts;
    AppRgb_Tick(125U, 1U, 0U, 0U);
    assert(dma_starts == before_dma);

    /* 运动中切换科技蓝 */
    AppRgb_Tick(150U, 1U, 1U, 0U);
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.eff_r == 37U && rs.eff_g == 99U && rs.eff_b == 235U);

    /* 用户手动关闭灯光后，触发急停仍强制覆盖 64 颗全红并保底高亮 */
    AppRgb_SetOff();
    AppRgb_SetBrightness(0U);
    AppRgb_Tick(200U, 1U, 0U, 0U);
    BspWs2812_DmaIrqHandler();
    AppRgb_SetEstopActive(1U);
    AppRgb_Tick(250U, 1U, 0U, 0U);
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_ESTOP && rs.estop_latched == 1U);
    assert(rs.eff_r == 255U && rs.eff_g == 0U && rs.eff_b == 0U);
    assert(BspWs2812_GetBrightness() >= 60U); /* 即使亮度设为 0，急停全红仍有保底亮度 */
    assert(BspWs2812_GetPixel(0U, &c) == HAL_OK && c.r == 255U && c.g == 0U && c.b == 0U);
    assert(BspWs2812_GetPixel(63U, &c) == HAL_OK && c.r == 255U && c.g == 0U && c.b == 0U);

    /* 解除急停后恢复原有手动状态；出光时覆盖警示橙，关光后恢复 */
    AppRgb_SetManual(APP_RGB_MODE_SOLID, 10U, 200U, 50U, 1U, 120U);
    AppRgb_Tick(300U, 1U, 0U, 0U);
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_NONE && rs.eff_r == 10U && rs.eff_g == 200U && rs.eff_b == 50U);

    AppRgb_Tick(350U, 1U, 0U, 300U); /* 激光 30% -> 警示橙覆盖 */
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_LASER && rs.eff_r == 255U && rs.eff_g == 72U && rs.eff_b == 0U);

    AppRgb_Tick(400U, 1U, 0U, 0U); /* 关光恢复原手动绿色 */
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_NONE && rs.eff_r == 10U && rs.eff_g == 200U && rs.eff_b == 50U);

    /* 10. 整打印任务作业锁定：激光通断/空移/换遍期间始终保持 APP_RGB_OVR_JOB 稳定暖橙，绝不随激光闪烁；急停仍最高优先 */
    AppRgb_SetJobActive(1U);
    AppRgb_Tick(500U, 1U, 1U, 0U); /* 激光关（空移/回零阶段） */
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_JOB && rs.eff_r == 255U && rs.eff_g == 110U && rs.eff_b == 16U);
    assert(AppRgb_OverrideName(rs.override_state)[0] == 'J');

    AppRgb_Tick(525U, 1U, 1U, 650U); /* 激光开 65%：颜色与覆盖态必须完全不变 */
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_JOB && rs.eff_r == 255U && rs.eff_g == 110U && rs.eff_b == 16U);

    AppRgb_Tick(550U, 1U, 1U, 0U); /* 激光关：仍锁定 JOB，绝不跳回手动绿 */
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_JOB && rs.eff_r == 255U && rs.eff_g == 110U && rs.eff_b == 16U);

    AppRgb_SetEstopActive(1U); /* 作业期间急停必须立即全红覆盖 */
    AppRgb_Tick(575U, 1U, 0U, 0U);
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_ESTOP && rs.eff_r == 255U && rs.eff_g == 0U && rs.eff_b == 0U);

    AppRgb_ClearEstop();
    AppRgb_SetJobActive(0U);
    AppRgb_Tick(600U, 1U, 0U, 0U); /* 任务结束退出作业态 -> 恢复手动绿色 */
    BspWs2812_DmaIrqHandler();
    AppRgb_GetSnapshot(&rs);
    assert(rs.override_state == APP_RGB_OVR_NONE && rs.eff_r == 10U && rs.eff_g == 200U && rs.eff_b == 50U);

    puts("ws2812 + app_rgb: 64-LED PB4 TIM3_CH1+DMA1_Stream4, GRB MSB-first, 300us reset, ESTOP red, stable JOB & laser orange overrides passed");
    return 0;
}
