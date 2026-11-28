/**
  ******************************************************************************
  * @file    bsp_oled_ssd1306.c
  * @brief   0.96寸 4针 SSD1306 OLED 软件 I2C 驱动（支持差分页刷新与单页步进非阻塞刷新）
  ******************************************************************************
  */

#include "bsp_oled_ssd1306.h"
#include "bsp_oled_font.h"
#include <string.h>

#define OLED_I2C_ADDR_PRIMARY       0x78U
#define OLED_I2C_ADDR_ALT           0x7AU
#define OLED_PAGE_COUNT             8U

static uint8_t  s_gram[OLED_PAGE_COUNT][128];
static uint8_t  s_sent_gram[OLED_PAGE_COUNT][128];
static uint8_t  s_force_full_sync = 1U;
static uint8_t  s_next_step_page  = 0U;
static uint8_t  s_i2c_addr        = OLED_I2C_ADDR_PRIMARY;
static uint8_t  s_oled_online     = 0U;
static uint32_t s_last_probe_ms   = 0U;

/* ======================== 软件 I2C 底层时序 (PB12=SCL, PB13=SDA) ======================== */

static inline void I2C_Delay(void)
{
    /* 168MHz 下约 1.5us，对应 I2C 速率约 300kHz，兼顾抗干扰与单页 ~3.5ms 刷新 */
    for (volatile uint32_t i = 0U; i < 36U; i++)
    {
        __NOP();
    }
}

static inline void SCL_H(void) { OLED_SCL_GPIO_Port->BSRR = (uint32_t)OLED_SCL_Pin; }
static inline void SCL_L(void) { OLED_SCL_GPIO_Port->BSRR = (uint32_t)OLED_SCL_Pin << 16U; }
static inline void SDA_H(void) { OLED_SDA_GPIO_Port->BSRR = (uint32_t)OLED_SDA_Pin; }
static inline void SDA_L(void) { OLED_SDA_GPIO_Port->BSRR = (uint32_t)OLED_SDA_Pin << 16U; }
static inline uint8_t SDA_READ(void)
{
    return ((OLED_SDA_GPIO_Port->IDR & OLED_SDA_Pin) != 0U) ? 1U : 0U;
}

static void I2C_Start(void)
{
    SDA_H();
    SCL_H();
    I2C_Delay();
    SDA_L();
    I2C_Delay();
    SCL_L();
}

static void I2C_Stop(void)
{
    SCL_L();
    SDA_L();
    I2C_Delay();
    SCL_H();
    I2C_Delay();
    SDA_H();
    I2C_Delay();
}

static uint8_t I2C_WriteByte(uint8_t byte)
{
    for (uint8_t i = 0U; i < 8U; i++)
    {
        if ((byte & 0x80U) != 0U)
        {
            SDA_H();
        }
        else
        {
            SDA_L();
        }
        byte <<= 1U;
        I2C_Delay();
        SCL_H();
        I2C_Delay();
        SCL_L();
    }

    SDA_H();
    I2C_Delay();
    SCL_H();
    I2C_Delay();
    uint8_t ack = (SDA_READ() == 0U) ? 1U : 0U;
    SCL_L();
    return ack;
}

static uint8_t OLED_ProbeAddress(void)
{
    I2C_Start();
    uint8_t ok = I2C_WriteByte(OLED_I2C_ADDR_PRIMARY);
    I2C_Stop();
    if (ok != 0U)
    {
        s_i2c_addr = OLED_I2C_ADDR_PRIMARY;
        return 1U;
    }

    I2C_Start();
    ok = I2C_WriteByte(OLED_I2C_ADDR_ALT);
    I2C_Stop();
    if (ok != 0U)
    {
        s_i2c_addr = OLED_I2C_ADDR_ALT;
        return 1U;
    }

    return 0U;
}

static uint8_t OLED_WriteCmd(uint8_t cmd)
{
    I2C_Start();
    if (I2C_WriteByte(s_i2c_addr) == 0U)
    {
        I2C_Stop();
        return 0U;
    }
    (void)I2C_WriteByte(0x00U);
    (void)I2C_WriteByte(cmd);
    I2C_Stop();
    return 1U;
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

    for (uint32_t i = 0U; i < sizeof(init_seq); i++)
    {
        if (OLED_WriteCmd(init_seq[i]) == 0U)
        {
            return 0U;
        }
    }
    return 1U;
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
    if ((OLED_WriteCmd((uint8_t)(0xB0U + page)) == 0U) ||
        (OLED_WriteCmd(0x00U) == 0U) ||
        (OLED_WriteCmd(0x10U) == 0U))
    {
        s_oled_online     = 0U;
        s_force_full_sync = 1U;
        s_last_probe_ms   = now;
        return 0U;
    }

    I2C_Start();
    if (I2C_WriteByte(s_i2c_addr) == 0U)
    {
        I2C_Stop();
        s_oled_online     = 0U;
        s_force_full_sync = 1U;
        s_last_probe_ms   = now;
        return 0U;
    }

    (void)I2C_WriteByte(0x40U); /* 连续写入显存数据流 */
    for (uint16_t col = 0U; col < 128U; col++)
    {
        (void)I2C_WriteByte(s_gram[page][col]);
    }
    I2C_Stop();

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
    SCL_H();
    SDA_H();
    HAL_Delay(25U); /* 等待 OLED 上电稳定 */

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
