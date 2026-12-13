/**
  ******************************************************************************
  * @file    bsp_sht4x.c
  * @brief   STM32F407 PB8(SCL) / PB9(SDA) SHT4x 开漏软件 I2C 与非阻塞采样实现
  ******************************************************************************
  */

#include "bsp_sht4x.h"
#include <string.h>

typedef enum
{
    SHT4X_ST_IDLE = 0U,
    SHT4X_ST_MEASURING = 1U
} Sht4xState_t;

static uint8_t           s_ready;
static Sht4xState_t      s_state;
static uint8_t           s_active_addr   = BSP_SHT4X_ADDR_PRIMARY;
static uint8_t           s_err_count;
static uint32_t          s_last_trig_ms;
static uint32_t          s_meas_start_ms;
static BspSht4xReading_t s_reading;

/* ======================== 微秒延时（DWT 优先，兼容非 ARM 宿主机单测） ======================== */

static void DelayUsInit(void)
{
#if defined(DWT) && defined(CoreDebug)
    CoreDebug->DEMCR |= CoreDebug_DEMCR_TRCENA_Msk;
    DWT->CTRL |= DWT_CTRL_CYCCNTENA_Msk;
#endif
}

static void DelayUs(uint32_t us)
{
#if defined(DWT) && defined(CoreDebug)
    if ((DWT->CTRL & DWT_CTRL_CYCCNTENA_Msk) != 0U)
    {
        uint32_t cycles_per_us = SystemCoreClock / 1000000UL;
        if (cycles_per_us == 0U)
        {
            cycles_per_us = 168U;
        }
        uint32_t start = DWT->CYCCNT;
        uint32_t ticks = us * cycles_per_us;
        while ((uint32_t)(DWT->CYCCNT - start) < ticks)
        {
        }
        return;
    }
#endif
    /* 退化软件忙等（仅用于无 DWT 的环境或宿主机单测） */
    for (volatile uint32_t i = 0U; i < us * 16U; i++)
    {
    }
}

/* ======================== PB8(SCL) / PB9(SDA) 开漏软件 I2C (~100 kHz) ======================== */

static inline void SclHigh(void)
{
    HAL_GPIO_WritePin(BSP_SHT4X_SCL_PORT, BSP_SHT4X_SCL_PIN, GPIO_PIN_SET);
}

static inline void SclLow(void)
{
    HAL_GPIO_WritePin(BSP_SHT4X_SCL_PORT, BSP_SHT4X_SCL_PIN, GPIO_PIN_RESET);
}

static inline void SdaHigh(void)
{
    HAL_GPIO_WritePin(BSP_SHT4X_SDA_PORT, BSP_SHT4X_SDA_PIN, GPIO_PIN_SET);
}

static inline void SdaLow(void)
{
    HAL_GPIO_WritePin(BSP_SHT4X_SDA_PORT, BSP_SHT4X_SDA_PIN, GPIO_PIN_RESET);
}

static inline uint8_t SdaRead(void)
{
    return (HAL_GPIO_ReadPin(BSP_SHT4X_SDA_PORT, BSP_SHT4X_SDA_PIN) == GPIO_PIN_SET) ? 1U : 0U;
}

static inline uint8_t SclRead(void)
{
    return (HAL_GPIO_ReadPin(BSP_SHT4X_SCL_PORT, BSP_SHT4X_SCL_PIN) == GPIO_PIN_SET) ? 1U : 0U;
}

/* 等待从机释放时钟拉伸（带微秒超时防止硬件短地卡死任务） */
static void SclReleaseWait(void)
{
    SclHigh();
    for (uint32_t wait = 0U; wait < 200U; wait++)
    {
        if (SclRead() != 0U)
        {
            break;
        }
        DelayUs(1U);
    }
    DelayUs(5U);
}

static void I2cStop(void)
{
    SclLow();
    DelayUs(5U);
    SdaLow();
    DelayUs(5U);
    SclReleaseWait();
    SdaHigh();
    DelayUs(5U);
}

static void I2cStart(void)
{
    SdaHigh();
    SclReleaseWait();
    SdaLow();
    DelayUs(5U);
    SclLow();
    DelayUs(5U);
}

/* 9 脉冲总线恢复：释放异常复位期间被从机拉低的 SDA */
static void I2cBusRecover(void)
{
    SdaHigh();
    SclHigh();
    DelayUs(5U);
    for (uint8_t i = 0U; i < 9U; i++)
    {
        if (SdaRead() != 0U)
        {
            break;
        }
        SclLow();
        DelayUs(5U);
        SclHigh();
        DelayUs(5U);
    }
    I2cStop();
}

static uint8_t I2cWriteByte(uint8_t byte_val)
{
    for (uint8_t bit = 0U; bit < 8U; bit++)
    {
        SclLow();
        if ((byte_val & (uint8_t)(0x80U >> bit)) != 0U)
        {
            SdaHigh();
        }
        else
        {
            SdaLow();
        }
        DelayUs(5U);
        SclReleaseWait();
        SclLow();
    }

    /* 第 9 个时钟释放 SDA 读取从机 ACK（低电平=ACK） */
    SdaHigh();
    DelayUs(5U);
    SclReleaseWait();
    uint8_t ack = (SdaRead() == 0U) ? 1U : 0U;
    SclLow();
    DelayUs(5U);
    return ack;
}

static uint8_t I2cReadByte(uint8_t send_ack)
{
    uint8_t val = 0U;
    SdaHigh();
    for (uint8_t bit = 0U; bit < 8U; bit++)
    {
        SclLow();
        DelayUs(5U);
        SclReleaseWait();
        val = (uint8_t)((val << 1) | SdaRead());
        SclLow();
    }

    if (send_ack != 0U)
    {
        SdaLow();
    }
    else
    {
        SdaHigh();
    }
    DelayUs(5U);
    SclReleaseWait();
    SclLow();
    SdaHigh();
    DelayUs(5U);
    return val;
}

static uint8_t I2cWriteCmd(uint8_t addr7, uint8_t cmd)
{
    I2cStart();
    if (I2cWriteByte((uint8_t)(addr7 << 1)) == 0U)
    {
        I2cStop();
        return 0U;
    }
    if (I2cWriteByte(cmd) == 0U)
    {
        I2cStop();
        return 0U;
    }
    I2cStop();
    return 1U;
}

static uint8_t I2cReadBytes(uint8_t addr7, uint8_t *buf, size_t len)
{
    if ((buf == NULL) || (len == 0U))
    {
        return 0U;
    }
    I2cStart();
    if (I2cWriteByte((uint8_t)((addr7 << 1) | 0x01U)) == 0U)
    {
        I2cStop();
        return 0U;
    }
    for (size_t i = 0U; i < len; i++)
    {
        buf[i] = I2cReadByte((i + 1U < len) ? 1U : 0U);
    }
    I2cStop();
    return 1U;
}

/* ======================== CRC-8 与 SHT4x 数据换算 ======================== */

uint8_t BspSht4x_Crc8(const uint8_t *data, size_t len)
{
    uint8_t crc = 0xFFU;
    if (data == NULL)
    {
        return 0U;
    }
    for (size_t i = 0U; i < len; i++)
    {
        crc ^= data[i];
        for (uint8_t b = 0U; b < 8U; b++)
        {
            if ((crc & 0x80U) != 0U)
            {
                crc = (uint8_t)((crc << 1) ^ 0x31U);
            }
            else
            {
                crc = (uint8_t)(crc << 1);
            }
        }
    }
    return crc;
}

uint8_t BspSht4x_ParseRaw6(const uint8_t raw[6], int16_t *out_temp_deci_c, int16_t *out_rh_deci_pct)
{
    if ((raw == NULL) || (out_temp_deci_c == NULL) || (out_rh_deci_pct == NULL))
    {
        return 0U;
    }
    if ((BspSht4x_Crc8(&raw[0], 2U) != raw[2]) || (BspSht4x_Crc8(&raw[3], 2U) != raw[5]))
    {
        return 0U;
    }

    int32_t t_raw  = ((int32_t)raw[0] << 8) | (int32_t)raw[1];
    int32_t rh_raw = ((int32_t)raw[3] << 8) | (int32_t)raw[4];

    /* T = -45 + 175 * S_T / 65535 (毫摄氏度，正负数对称四舍五入至 0.1 ℃) */
    int32_t t_milli = -45000 + (int32_t)((175000LL * (int64_t)t_raw) / 65535LL);
    int32_t t_deci  = (t_milli >= 0) ? ((t_milli + 50) / 100) : ((t_milli - 50) / 100);

    /* RH = -6 + 125 * S_RH / 65535 (千分比，四舍五入至 0.1 %RH 并钳位 0..1000) */
    int32_t rh_milli = -6000 + (int32_t)((125000LL * (int64_t)rh_raw) / 65535LL);
    int32_t rh_deci  = (rh_milli >= 0) ? ((rh_milli + 50) / 100) : ((rh_milli - 50) / 100);
    if (rh_deci < 0)
    {
        rh_deci = 0;
    }
    else if (rh_deci > 1000)
    {
        rh_deci = 1000;
    }

    *out_temp_deci_c = (int16_t)t_deci;
    *out_rh_deci_pct = (int16_t)rh_deci;
    return 1U;
}

/* ======================== 顶层初始化与非阻塞采样状态机 ======================== */

static void RecordError(void)
{
    I2cBusRecover();
    if (s_err_count < 255U)
    {
        s_err_count++;
    }
    if (s_err_count >= BSP_SHT4X_MAX_CONSEC_ERR)
    {
        s_reading.valid = 0U;
        /* 连续失败后在主/备地址间交替探测，兼顾 0x44 与 0x45 型号 */
        s_active_addr = (s_active_addr == BSP_SHT4X_ADDR_PRIMARY)
                            ? BSP_SHT4X_ADDR_SECONDARY
                            : BSP_SHT4X_ADDR_PRIMARY;
    }
}

void BspSht4x_Init(void)
{
    if (s_ready != 0U)
    {
        return;
    }

    __HAL_RCC_GPIOB_CLK_ENABLE();
    DelayUsInit();

    /* 先置高释放开漏线，再配置 PB8/PB9 为开漏输出 + 内部上拉 */
    HAL_GPIO_WritePin(BSP_SHT4X_SCL_PORT, BSP_SHT4X_SCL_PIN | BSP_SHT4X_SDA_PIN, GPIO_PIN_SET);
    GPIO_InitTypeDef gpio = {0};
    gpio.Pin   = BSP_SHT4X_SCL_PIN | BSP_SHT4X_SDA_PIN;
    gpio.Mode  = GPIO_MODE_OUTPUT_OD;
    gpio.Pull  = GPIO_PULLUP;
    gpio.Speed = GPIO_SPEED_FREQ_MEDIUM;
    HAL_GPIO_Init(BSP_SHT4X_SCL_PORT, &gpio);

    memset(&s_reading, 0, sizeof(s_reading));
    s_state        = SHT4X_ST_IDLE;
    s_err_count    = 0U;
    s_active_addr  = BSP_SHT4X_ADDR_PRIMARY;

    I2cBusRecover();

    /* 上电探测并软复位：优先 0x44，未应答再尝试 0x45 */
    if (I2cWriteCmd(BSP_SHT4X_ADDR_PRIMARY, BSP_SHT4X_CMD_SOFT_RESET) != 0U)
    {
        s_active_addr = BSP_SHT4X_ADDR_PRIMARY;
        DelayUs(1200U);
    }
    else if (I2cWriteCmd(BSP_SHT4X_ADDR_SECONDARY, BSP_SHT4X_CMD_SOFT_RESET) != 0U)
    {
        s_active_addr = BSP_SHT4X_ADDR_SECONDARY;
        DelayUs(1200U);
    }

    /* 令首个 Poll 立即发起首次采样，无需等待 1 秒 */
    s_last_trig_ms = HAL_GetTick() - BSP_SHT4X_POLL_INTERVAL_MS;
    s_ready        = 1U;
}

void BspSht4x_Poll(uint32_t now_ms)
{
    if (s_ready == 0U)
    {
        return;
    }

    if (s_state == SHT4X_ST_IDLE)
    {
        if ((uint32_t)(now_ms - s_last_trig_ms) < BSP_SHT4X_POLL_INTERVAL_MS)
        {
            return;
        }
        s_last_trig_ms = now_ms;
        if (I2cWriteCmd(s_active_addr, BSP_SHT4X_CMD_MEASURE_HPM) != 0U)
        {
            s_meas_start_ms = now_ms;
            s_state         = SHT4X_ST_MEASURING;
        }
        else
        {
            RecordError();
        }
    }
    else
    {
        if ((uint32_t)(now_ms - s_meas_start_ms) < BSP_SHT4X_MEAS_WAIT_MS)
        {
            return;
        }
        s_state = SHT4X_ST_IDLE;

        uint8_t raw[6] = {0};
        int16_t t_deci = 0;
        int16_t h_deci = 0;
        if ((I2cReadBytes(s_active_addr, raw, sizeof(raw)) != 0U) &&
            (BspSht4x_ParseRaw6(raw, &t_deci, &h_deci) != 0U))
        {
            s_err_count              = 0U;
            s_reading.temp_deci_c    = t_deci;
            s_reading.rh_deci_pct    = h_deci;
            s_reading.addr           = s_active_addr;
            s_reading.sample_tick_ms = now_ms;
            s_reading.valid          = 1U;
        }
        else
        {
            RecordError();
        }
    }
}

void BspSht4x_GetReading(BspSht4xReading_t *out)
{
    if (out == NULL)
    {
        return;
    }
    *out = s_reading;
}
