/**
  ******************************************************************************
  * @file    bsp_oled_ssd1306.c
  * @brief   0.96寸 4针 SSD1306 OLED 硬件 I2C1 驱动 (PB8=SCL, PB9=SDA, AF4, 400kHz)
  *          内置 I2C BUSY 9-Pulse 硬件总线解锁、短超时防卡死、热插拔自动重连与单页步进刷新
  * @note    本驱动直接以寄存器方式独立托管 I2C1（含 FORCE_RESET 自愈）；
  *          若后续使用 STM32CubeMX 重新生成 i2c.c，请勿在业务层混用 HAL_I2C_* 句柄操作 I2C1。
  ******************************************************************************
  */

#include "bsp_oled_ssd1306.h"
#include "app_config.h"
#include "bsp_oled_font.h"
#include <string.h>

#define OLED_I2C_ADDR_PRIMARY       0x78U
#define OLED_I2C_ADDR_ALT           0x7AU
#define OLED_PAGE_COUNT             8U
#define I2C_ERR_FLAGS_MASK          (I2C_SR1_AF | I2C_SR1_ARLO | I2C_SR1_BERR | I2C_SR1_OVR)

static uint8_t  s_gram[OLED_PAGE_COUNT][128];
static uint8_t  s_sent_gram[OLED_PAGE_COUNT][128];
static uint8_t  s_force_full_sync = 1U;
static uint8_t  s_next_step_page  = 0U;
static uint8_t  s_i2c_addr        = OLED_I2C_ADDR_PRIMARY;
static uint8_t  s_oled_online     = 0U;
static uint32_t s_last_probe_ms   = 0U;

/* ======================== 硬件 I2C1 底层驱动 (PB8=SCL, PB9=SDA) ======================== */

static void I2C1_RecoverDelay(void)
{
    /* 168MHz 下约 5us 半周期，对应总线解锁时钟约 100kHz */
    for (volatile uint32_t i = 0U; i < 160U; i++)
    {
        __NOP();
    }
}

static void I2C1_ConfigPinsAf(void)
{
    GPIO_InitTypeDef gpio = {0};
    gpio.Pin       = OLED_I2C_SCL_PIN | OLED_I2C_SDA_PIN;
    gpio.Mode      = GPIO_MODE_AF_OD;
    gpio.Pull      = GPIO_PULLUP;
    gpio.Speed     = GPIO_SPEED_FREQ_VERY_HIGH;
    gpio.Alternate = OLED_I2C_GPIO_AF;
    HAL_GPIO_Init(OLED_I2C_GPIO_PORT, &gpio);
}

static void I2C1_HwConfigure(void)
{
    I2C_TypeDef *i2c = OLED_I2C_INSTANCE;

    __HAL_RCC_GPIOB_CLK_ENABLE();
    __HAL_RCC_I2C1_CLK_ENABLE();

    /* 通过 RCC 硬复位彻底清除 STM32F4 I2C 可能遗留的 BUSY/锁死状态 */
    __HAL_RCC_I2C1_FORCE_RESET();
    __NOP();
    __NOP();
    __HAL_RCC_I2C1_RELEASE_RESET();

    I2C1_ConfigPinsAf();

    /* 确保外设关闭后再写时序寄存器 */
    i2c->CR1 &= ~I2C_CR1_PE;

    uint32_t pclk1 = HAL_RCC_GetPCLK1Freq();
    if (pclk1 < 2000000UL)
    {
        pclk1 = 42000000UL;
    }

    uint32_t freq_mhz = pclk1 / 1000000UL;
    if (freq_mhz < 2UL)  freq_mhz = 2UL;
    if (freq_mhz > 50UL) freq_mhz = 50UL;

    i2c->CR2 = freq_mhz & I2C_CR2_FREQ_Msk;

    /* Fast Mode (400kHz, DUTY=0 -> Tlow/Thigh=2)：42MHz / (3 * 400kHz) = 35 (精确 400.0kHz) */
    uint32_t speed_hz = OLED_I2C_CLOCK_HZ;
    if (speed_hz > 100000UL)
    {
        uint32_t ccr = (pclk1 + (3UL * speed_hz) - 1UL) / (3UL * speed_hz);
        if (ccr < 1UL) ccr = 1UL;
        i2c->CCR   = I2C_CCR_FS | (ccr & I2C_CCR_CCR_Msk);
        i2c->TRISE = (((freq_mhz * 300UL) / 1000UL) + 1UL) & I2C_TRISE_TRISE_Msk;
    }
    else
    {
        uint32_t ccr = (pclk1 + (2UL * speed_hz) - 1UL) / (2UL * speed_hz);
        if (ccr < 4UL) ccr = 4UL;
        i2c->CCR   = ccr & I2C_CCR_CCR_Msk;
        i2c->TRISE = (freq_mhz + 1UL) & I2C_TRISE_TRISE_Msk;
    }

    /* 7 位寻址模式，RM0090 要求 OAR1 bit14 保持为 1 */
    i2c->OAR1 = 0x4000U;
    i2c->OAR2 = 0x0000U;

    /* 使能硬件 I2C1 */
    i2c->CR1 = I2C_CR1_PE;
}

/* 9-Pulse 硬件总线解锁：若热插拔或复位瞬间从机死锁拉低 SDA，用 9 个 SCL 脉冲释放总线 */
static void I2C1_RecoverBus(void)
{
    __HAL_RCC_GPIOB_CLK_ENABLE();

    OLED_I2C_INSTANCE->CR1 &= ~I2C_CR1_PE;

    GPIO_InitTypeDef gpio = {0};
    gpio.Pin   = OLED_I2C_SCL_PIN | OLED_I2C_SDA_PIN;
    gpio.Mode  = GPIO_MODE_OUTPUT_OD;
    gpio.Pull  = GPIO_PULLUP;
    gpio.Speed = GPIO_SPEED_FREQ_VERY_HIGH;
    HAL_GPIO_Init(OLED_I2C_GPIO_PORT, &gpio);

    OLED_I2C_GPIO_PORT->BSRR = (uint32_t)(OLED_I2C_SCL_PIN | OLED_I2C_SDA_PIN);
    I2C1_RecoverDelay();

    for (uint8_t i = 0U; i < 9U; i++)
    {
        if ((OLED_I2C_GPIO_PORT->IDR & OLED_I2C_SDA_PIN) != 0U)
        {
            break;
        }
        OLED_I2C_GPIO_PORT->BSRR = (uint32_t)OLED_I2C_SCL_PIN << 16U;
        I2C1_RecoverDelay();
        OLED_I2C_GPIO_PORT->BSRR = (uint32_t)OLED_I2C_SCL_PIN;
        I2C1_RecoverDelay();
    }

    /* 生成一个完整 STOP 条件 */
    OLED_I2C_GPIO_PORT->BSRR = (uint32_t)OLED_I2C_SDA_PIN << 16U;
    I2C1_RecoverDelay();
    OLED_I2C_GPIO_PORT->BSRR = (uint32_t)OLED_I2C_SCL_PIN;
    I2C1_RecoverDelay();
    OLED_I2C_GPIO_PORT->BSRR = (uint32_t)OLED_I2C_SDA_PIN;
    I2C1_RecoverDelay();

    I2C1_HwConfigure();
}

static uint8_t I2C1_WaitBusFree(void)
{
    I2C_TypeDef *i2c = OLED_I2C_INSTANCE;
    uint32_t start_ms = HAL_GetTick();

    while (((i2c->SR2 & I2C_SR2_BUSY) != 0U) || ((i2c->CR1 & I2C_CR1_STOP) != 0U))
    {
        if ((HAL_GetTick() - start_ms) >= OLED_I2C_TIMEOUT_MS)
        {
            I2C1_RecoverBus();
            return (((i2c->SR2 & I2C_SR2_BUSY) == 0U) && ((i2c->CR1 & I2C_CR1_STOP) == 0U)) ? 1U : 0U;
        }
    }
    return 1U;
}

static void I2C1_AbortStop(void)
{
    I2C_TypeDef *i2c = OLED_I2C_INSTANCE;
    i2c->SR1 &= ~I2C_ERR_FLAGS_MASK;
    i2c->CR1 |= I2C_CR1_STOP;

    uint32_t start_ms = HAL_GetTick();
    while ((i2c->CR1 & I2C_CR1_STOP) != 0U)
    {
        if ((HAL_GetTick() - start_ms) >= 2U)
        {
            I2C1_RecoverBus();
            break;
        }
    }
}

/* 硬件 I2C1 主机写事务：send_ctrl=0 时仅探测设备地址，send_ctrl=1 时先发 ctrl_byte 再连发 data[0..len-1] */
static uint8_t I2C1_MasterWrite(uint8_t dev_addr_8bit, uint8_t send_ctrl, uint8_t ctrl_byte,
                                const uint8_t *data, uint16_t len)
{
    I2C_TypeDef *i2c = OLED_I2C_INSTANCE;

    if (I2C1_WaitBusFree() == 0U)
    {
        return 0U;
    }

    i2c->SR1 &= ~I2C_ERR_FLAGS_MASK;

    /* 1. 发起 START 并等待 SB */
    i2c->CR1 |= I2C_CR1_START;
    uint32_t start_ms = HAL_GetTick();
    while ((i2c->SR1 & I2C_SR1_SB) == 0U)
    {
        if ((i2c->SR1 & I2C_ERR_FLAGS_MASK) != 0U)
        {
            I2C1_AbortStop();
            return 0U;
        }
        if ((HAL_GetTick() - start_ms) >= OLED_I2C_TIMEOUT_MS)
        {
            I2C1_RecoverBus();
            return 0U;
        }
    }

    /* 2. 发送 8 位写地址并等待 ADDR (或捕获 NACK/总线错误) */
    i2c->DR = (uint8_t)(dev_addr_8bit & 0xFEU);
    start_ms = HAL_GetTick();
    for (;;)
    {
        uint32_t sr1 = i2c->SR1;
        if ((sr1 & I2C_SR1_ADDR) != 0U)
        {
            /* 按 RM0090 规定顺序依次读 SR1、SR2 清除 ADDR 标志 */
            (void)i2c->SR1;
            (void)i2c->SR2;
            break;
        }
        if ((sr1 & I2C_ERR_FLAGS_MASK) != 0U)
        {
            I2C1_AbortStop();
            return 0U;
        }
        if ((HAL_GetTick() - start_ms) >= OLED_I2C_TIMEOUT_MS)
        {
            I2C1_RecoverBus();
            return 0U;
        }
    }

    /* 3. 若仅为地址探测，立即发 STOP 结束 */
    if (send_ctrl == 0U)
    {
        i2c->CR1 |= I2C_CR1_STOP;
        return 1U;
    }

    /* 4. 发送 SSD1306 控制字节 (0x00=命令流, 0x40=显存数据流) */
    start_ms = HAL_GetTick();
    while ((i2c->SR1 & I2C_SR1_TXE) == 0U)
    {
        if ((i2c->SR1 & I2C_ERR_FLAGS_MASK) != 0U)
        {
            I2C1_AbortStop();
            return 0U;
        }
        if ((HAL_GetTick() - start_ms) >= OLED_I2C_TIMEOUT_MS)
        {
            I2C1_RecoverBus();
            return 0U;
        }
    }
    i2c->DR = ctrl_byte;

    /* 5. 连续发送数据负载 */
    for (uint16_t i = 0U; i < len; i++)
    {
        start_ms = HAL_GetTick();
        while ((i2c->SR1 & I2C_SR1_TXE) == 0U)
        {
            if ((i2c->SR1 & I2C_ERR_FLAGS_MASK) != 0U)
            {
                I2C1_AbortStop();
                return 0U;
            }
            if ((HAL_GetTick() - start_ms) >= OLED_I2C_TIMEOUT_MS)
            {
                I2C1_RecoverBus();
                return 0U;
            }
        }
        i2c->DR = data[i];
    }

    /* 6. 等待最后一字节移位完成 (BTF) 并安全发送 STOP */
    start_ms = HAL_GetTick();
    while ((i2c->SR1 & I2C_SR1_BTF) == 0U)
    {
        if ((i2c->SR1 & I2C_ERR_FLAGS_MASK) != 0U)
        {
            I2C1_AbortStop();
            return 0U;
        }
        if ((HAL_GetTick() - start_ms) >= OLED_I2C_TIMEOUT_MS)
        {
            I2C1_RecoverBus();
            return 0U;
        }
    }

    i2c->CR1 |= I2C_CR1_STOP;
    return 1U;
}

static uint8_t OLED_ProbeAddress(void)
{
    if (I2C1_MasterWrite(OLED_I2C_ADDR_PRIMARY, 0U, 0x00U, NULL, 0U) != 0U)
    {
        s_i2c_addr = OLED_I2C_ADDR_PRIMARY;
        return 1U;
    }

    if (I2C1_MasterWrite(OLED_I2C_ADDR_ALT, 0U, 0x00U, NULL, 0U) != 0U)
    {
        s_i2c_addr = OLED_I2C_ADDR_ALT;
        return 1U;
    }

    return 0U;
}

static uint8_t OLED_WriteCmdStream(const uint8_t *cmds, uint16_t len)
{
    return I2C1_MasterWrite(s_i2c_addr, 1U, 0x00U, cmds, len);
}

static uint8_t OLED_HwInitRegs(void)
{
    static const uint8_t init_seq[] = {
        0xAEU,        /* 关闭显示 */
        0xD5U, 0x80U, /* 时钟分频 */
        0xA8U, 0x3FU, /* 多路复用率 1/64 */
        0xD3U, 0x00U, /* 显示偏移 0 */
        0x40U,        /* 起始行 0 */
        0xA1U,        /* 左右正常方向 */
        0xC8U,        /* 上下正常方向 */
        0xDAU, 0x12U, /* COM 引脚硬件配置 */
        0x81U, 0xCFU, /* 对比度 */
        0xD9U, 0xF1U, /* 预充电周期 */
        0xDBU, 0x30U, /* VCOMH 电压 */
        0xA4U,        /* 全局显示开启 */
        0xA6U,        /* 正常亮暗模式 */
        0x8DU, 0x14U, /* 开启电荷泵 */
        0xAFU         /* 开启显示 */
    };

    return OLED_WriteCmdStream(init_seq, (uint16_t)sizeof(init_seq));
}

static uint8_t OLED_EnsureOnline(uint32_t now)
{
    if (s_oled_online != 0U)
    {
        return 1U;
    }

    if ((now - s_last_probe_ms) < 800U)
    {
        return 0U;
    }

    s_last_probe_ms = now;
    if ((OLED_ProbeAddress() == 0U) || (OLED_HwInitRegs() == 0U))
    {
        return 0U;
    }

    s_oled_online     = 1U;
    s_force_full_sync = 1U;
    s_next_step_page  = 0U;
    return 1U;
}

static uint8_t OLED_FlushSinglePage(uint8_t page, uint32_t now)
{
    const uint8_t page_cmds[3] = {
        (uint8_t)(0xB0U + page),
        0x00U,
        0x10U
    };

    if (OLED_WriteCmdStream(page_cmds, (uint16_t)sizeof(page_cmds)) == 0U)
    {
        s_oled_online     = 0U;
        s_force_full_sync = 1U;
        s_last_probe_ms   = now;
        return 0U;
    }

    if (I2C1_MasterWrite(s_i2c_addr, 1U, 0x40U, s_gram[page], 128U) == 0U)
    {
        s_oled_online     = 0U;
        s_force_full_sync = 1U;
        s_last_probe_ms   = now;
        return 0U;
    }

    memcpy(s_sent_gram[page], s_gram[page], 128U);
    return 1U;
}

static const uint8_t *FindCnGlyph(uint8_t b0, uint8_t b1, uint8_t b2)
{
    const uint32_t count = (uint32_t)(sizeof(s_font_cn_16x16) / sizeof(s_font_cn_16x16[0]));
    for (uint32_t i = 0U; i < count; i++)
    {
        if ((s_font_cn_16x16[i].u0 == b0) &&
            (s_font_cn_16x16[i].u1 == b1) &&
            (s_font_cn_16x16[i].u2 == b2))
        {
            return s_font_cn_16x16[i].data;
        }
    }
    return NULL;
}

/* ======================== 对外接口实现 ======================== */

void OLED_Init(void)
{
    I2C1_HwConfigure();
    if (((OLED_I2C_INSTANCE->SR2 & I2C_SR2_BUSY) != 0U) ||
        ((OLED_I2C_GPIO_PORT->IDR & OLED_I2C_SDA_PIN) == 0U))
    {
        I2C1_RecoverBus();
    }

    HAL_Delay(25U); /* 等待 OLED 上电电荷泵稳定 */

    OLED_ClearBuffer();
    s_last_probe_ms = HAL_GetTick();

    if (OLED_ProbeAddress() != 0U)
    {
        if (OLED_HwInitRegs() != 0U)
        {
            s_oled_online     = 1U;
            s_force_full_sync = 1U;
            s_next_step_page  = 0U;
            OLED_Refresh();
        }
    }
    else
    {
        s_oled_online = 0U;
    }
}

void OLED_ClearBuffer(void)
{
    memset(s_gram, 0, sizeof(s_gram));
}

void OLED_DrawRow(uint8_t row, const char *utf8_str, uint8_t invert)
{
    if (row >= 4U)
    {
        return;
    }

    const uint8_t p_top = (uint8_t)(row * 2U);
    const uint8_t p_bot = (uint8_t)(row * 2U + 1U);
    const uint8_t mask  = (invert != 0U) ? 0xFFU : 0x00U;
    uint16_t x = 0U;

    if (utf8_str != NULL)
    {
        const uint8_t *p = (const uint8_t *)utf8_str;
        while ((*p != 0U) && (x < 128U))
        {
            if (*p < 0x80U)
            {
                if ((x + 8U) > 128U)
                {
                    break;
                }
                uint8_t idx = ((*p >= 0x20U) && (*p <= 0x7EU)) ? (uint8_t)(*p - 0x20U) : 0U;
                const uint8_t *glyph = s_font_ascii_8x16[idx];
                for (uint8_t i = 0U; i < 8U; i++)
                {
                    s_gram[p_top][x + i] = (uint8_t)(glyph[i] ^ mask);
                    s_gram[p_bot][x + i] = (uint8_t)(glyph[8U + i] ^ mask);
                }
                x += 8U;
                p += 1U;
            }
            else if (((*p & 0xF0U) == 0xE0U) && (p[1] != 0U) && (p[2] != 0U))
            {
                if ((x + 16U) > 128U)
                {
                    break;
                }
                const uint8_t *glyph = FindCnGlyph(p[0], p[1], p[2]);
                if (glyph != NULL)
                {
                    for (uint8_t i = 0U; i < 16U; i++)
                    {
                        s_gram[p_top][x + i] = (uint8_t)(glyph[i] ^ mask);
                        s_gram[p_bot][x + i] = (uint8_t)(glyph[16U + i] ^ mask);
                    }
                }
                else
                {
                    for (uint8_t i = 0U; i < 16U; i++)
                    {
                        s_gram[p_top][x + i] = mask;
                        s_gram[p_bot][x + i] = mask;
                    }
                }
                x += 16U;
                p += 3U;
            }
            else
            {
                p += 1U;
            }
        }
    }

    while (x < 128U)
    {
        s_gram[p_top][x] = mask;
        s_gram[p_bot][x] = mask;
        x++;
    }
}

void OLED_Refresh(void)
{
    uint32_t now = HAL_GetTick();
    if (OLED_EnsureOnline(now) == 0U)
    {
        return;
    }

    for (uint8_t page = 0U; page < OLED_PAGE_COUNT; page++)
    {
        if ((s_force_full_sync == 0U) && (memcmp(s_gram[page], s_sent_gram[page], 128U) == 0))
        {
            continue;
        }
        if (OLED_FlushSinglePage(page, now) == 0U)
        {
            return;
        }
    }

    s_force_full_sync = 0U;
    s_next_step_page  = 0U;
}

uint8_t OLED_RefreshStep(void)
{
    uint32_t now = HAL_GetTick();
    if (OLED_EnsureOnline(now) == 0U)
    {
        return 0U;
    }

    for (uint8_t checked = 0U; checked < OLED_PAGE_COUNT; checked++)
    {
        uint8_t page = (uint8_t)((s_next_step_page + checked) % OLED_PAGE_COUNT);
        uint8_t dirty = ((s_force_full_sync != 0U) ||
                         (memcmp(s_gram[page], s_sent_gram[page], 128U) != 0)) ? 1U : 0U;
        if (dirty != 0U)
        {
            if (OLED_FlushSinglePage(page, now) == 0U)
            {
                return 0U;
            }
            s_next_step_page = (uint8_t)((page + 1U) % OLED_PAGE_COUNT);
            if ((s_force_full_sync != 0U) && (s_next_step_page == 0U))
            {
                s_force_full_sync = 0U;
            }
            return OLED_HasDirtyPages();
        }
    }

    s_force_full_sync = 0U;
    return 0U;
}

uint8_t OLED_HasDirtyPages(void)
{
    if (s_force_full_sync != 0U)
    {
        return 1U;
    }
    for (uint8_t page = 0U; page < OLED_PAGE_COUNT; page++)
    {
        if (memcmp(s_gram[page], s_sent_gram[page], 128U) != 0)
        {
            return 1U;
        }
    }
    return 0U;
}

uint8_t OLED_IsOnline(void)
{
    return s_oled_online;
}
