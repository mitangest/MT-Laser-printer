#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../BSP/bsp_sht4x.c"

GPIO_TypeDef test_gpiob;

/* 真实位级 I2C 从机模拟器（在 PB8=SCL / PB9=SDA 边沿上解码 START/STOP/字节/ACK） */
typedef enum {
    SLAVE_IDLE = 0,
    SLAVE_ADDR,
    SLAVE_ADDR_ACK,
    SLAVE_ADDR_ACK_END,
    SLAVE_RX_DATA,
    SLAVE_RX_ACK,
    SLAVE_RX_ACK_END,
    SLAVE_TX_DATA,
    SLAVE_TX_ACK
} SlaveState_t;

static GPIO_InitTypeDef last_gpio_cfg;
static uint8_t  master_scl = 1U, master_sda = 1U;
static uint8_t  slave_sda_low = 0U;
static uint8_t  prev_scl = 1U, prev_sda = 1U;
static SlaveState_t slave_st = SLAVE_IDLE;
static uint8_t  bit_cnt, cur_byte, is_read, addr_ok;
static uint8_t  slave_addr = 0x44U;
static uint8_t  slave_online = 1U;
static uint8_t  last_cmd;
static unsigned reset_cnt, meas_cmd_cnt;
static uint8_t  tx_payload[6];
static uint8_t  tx_idx;
static uint32_t fake_tick = 100U;

static void slave_step(void)
{
    uint8_t scl = master_scl;
    uint8_t sda = (master_sda && !slave_sda_low) ? 1U : 0U;

    /* START: SCL=1 且 SDA 下降沿 */
    if (prev_scl && scl && prev_sda && !sda)
    {
        slave_st      = SLAVE_ADDR;
        bit_cnt       = 0U;
        cur_byte      = 0U;
        addr_ok       = 0U;
        slave_sda_low = 0U;
    }
    /* STOP: SCL=1 且 SDA 上升沿 */
    else if (prev_scl && scl && !prev_sda && sda)
    {
        slave_st      = SLAVE_IDLE;
        slave_sda_low = 0U;
    }
    /* SCL 上升沿：从机采样主控数据/ACK */
    else if (!prev_scl && scl)
    {
        if (slave_st == SLAVE_ADDR)
        {
            cur_byte = (uint8_t)((cur_byte << 1) | master_sda);
            bit_cnt++;
            if (bit_cnt == 8U)
            {
                is_read = cur_byte & 1U;
                addr_ok = (slave_online && ((cur_byte >> 1) == slave_addr)) ? 1U : 0U;
                slave_st = SLAVE_ADDR_ACK;
            }
        }
        else if (slave_st == SLAVE_RX_DATA)
        {
            cur_byte = (uint8_t)((cur_byte << 1) | master_sda);
            bit_cnt++;
            if (bit_cnt == 8U)
            {
                last_cmd = cur_byte;
                if (cur_byte == BSP_SHT4X_CMD_SOFT_RESET) reset_cnt++;
                if (cur_byte == BSP_SHT4X_CMD_MEASURE_HPM) meas_cmd_cnt++;
                slave_st = SLAVE_RX_ACK;
            }
        }
        else if (slave_st == SLAVE_TX_ACK)
        {
            if (master_sda == 0U && tx_idx < 6U)
            {
                slave_st = SLAVE_TX_DATA;
                bit_cnt  = 0U;
                cur_byte = tx_payload[tx_idx++];
            }
            else
            {
                slave_st = SLAVE_IDLE;
            }
        }
    }
    /* SCL 下降沿：从机驱动 ACK 或下一位数据 */
    else if (prev_scl && !scl)
    {
        if (slave_st == SLAVE_ADDR_ACK)
        {
            slave_sda_low = addr_ok ? 1U : 0U;
            slave_st      = addr_ok ? SLAVE_ADDR_ACK_END : SLAVE_IDLE;
        }
        else if (slave_st == SLAVE_ADDR_ACK_END)
        {
            slave_sda_low = 0U;
            if (is_read)
            {
                tx_idx   = 0U;
                cur_byte = tx_payload[tx_idx++];
                bit_cnt  = 0U;
                slave_st = SLAVE_TX_DATA;
                slave_sda_low = ((cur_byte & 0x80U) == 0U) ? 1U : 0U;
                bit_cnt = 1U;
            }
            else
            {
                bit_cnt  = 0U;
                cur_byte = 0U;
                slave_st = SLAVE_RX_DATA;
            }
        }
        else if (slave_st == SLAVE_RX_ACK)
        {
            slave_sda_low = 1U;
            slave_st      = SLAVE_RX_ACK_END;
        }
        else if (slave_st == SLAVE_RX_ACK_END)
        {
            slave_sda_low = 0U;
            slave_st      = SLAVE_RX_DATA;
            bit_cnt       = 0U;
            cur_byte      = 0U;
        }
        else if (slave_st == SLAVE_TX_DATA)
        {
            if (bit_cnt < 8U)
            {
                slave_sda_low = ((cur_byte & (uint8_t)(0x80U >> bit_cnt)) == 0U) ? 1U : 0U;
                bit_cnt++;
            }
            else
            {
                slave_sda_low = 0U;
                slave_st      = SLAVE_TX_ACK;
            }
        }
        else
        {
            slave_sda_low = 0U;
        }
    }

    prev_scl = scl;
    prev_sda = (master_sda && !slave_sda_low) ? 1U : 0U;
}

void HAL_GPIO_Init(GPIO_TypeDef *port, GPIO_InitTypeDef *init)
{
    assert(port == GPIOB);
    last_gpio_cfg = *init;
}

void HAL_GPIO_WritePin(GPIO_TypeDef *port, uint16_t pin, GPIO_PinState state)
{
    assert(port == GPIOB);
    uint8_t v = (state == GPIO_PIN_SET) ? 1U : 0U;
    if ((pin & GPIO_PIN_8) != 0U) master_scl = v;
    if ((pin & GPIO_PIN_9) != 0U) master_sda = v;
    slave_step();
}

GPIO_PinState HAL_GPIO_ReadPin(GPIO_TypeDef *port, uint16_t pin)
{
    assert(port == GPIOB);
    if (pin == GPIO_PIN_8) return master_scl ? GPIO_PIN_SET : GPIO_PIN_RESET;
    if (pin == GPIO_PIN_9) return (master_sda && !slave_sda_low) ? GPIO_PIN_SET : GPIO_PIN_RESET;
    return GPIO_PIN_RESET;
}

uint32_t HAL_GetTick(void)
{
    return fake_tick;
}

static void make_sht4x_frame(uint8_t out[6], uint16_t t_raw, uint16_t rh_raw)
{
    out[0] = (uint8_t)(t_raw >> 8);
    out[1] = (uint8_t)(t_raw & 0xFFU);
    out[2] = BspSht4x_Crc8(&out[0], 2U);
    out[3] = (uint8_t)(rh_raw >> 8);
    out[4] = (uint8_t)(rh_raw & 0xFFU);
    out[5] = BspSht4x_Crc8(&out[3], 2U);
}

int main(void)
{
    /* 1. Sensirion 官方 CRC-8 标准校验向量: 0xBEEF -> 0x92 */
    const uint8_t vec[2] = { 0xBEU, 0xEFU };
    assert(BspSht4x_Crc8(vec, 2U) == 0x92U);

    /* 2. 正温、零下负温、湿度钳位与坏 CRC 拦截 */
    uint8_t frame[6];
    int16_t td = 0, hd = 0;
    /* 25.0 ℃ -> t_raw = (25+45)/175 * 65535 = 26214; 50.0 %RH -> (50+6)/125 * 65535 = 29360 */
    make_sht4x_frame(frame, 26214U, 29360U);
    assert(BspSht4x_ParseRaw6(frame, &td, &hd) == 1U);
    assert(td == 250 && hd == 500);

    /* -10.5 ℃ -> (-10.5+45)/175 * 65535 = 12920; RH=0 -> rh_raw=0 钳位 0 */
    make_sht4x_frame(frame, 12920U, 0U);
    assert(BspSht4x_ParseRaw6(frame, &td, &hd) == 1U);
    assert(td == -105 && hd == 0);

    /* 破坏 CRC 必须拒绝 */
    frame[2] ^= 0x01U;
    assert(BspSht4x_ParseRaw6(frame, &td, &hd) == 0U);

    /* 3. 上电初始化 PB8/PB9 开漏 I2C 并向 0x44 发送软复位 */
    make_sht4x_frame(tx_payload, 26064U, 29360U); /* ~24.6 ℃, 50.0% */
    BspSht4x_Init();
    assert(last_gpio_cfg.Pin == (GPIO_PIN_8 | GPIO_PIN_9));
    assert(last_gpio_cfg.Mode == GPIO_MODE_OUTPUT_OD);
    assert(last_gpio_cfg.Pull == GPIO_PULLUP);
    assert(reset_cnt == 1U);

    /* 4. 非阻塞 1 Hz 采样：先发 0xFD，12 ms 后读取 6 字节并更新读数 */
    BspSht4xReading_t r;
    BspSht4x_Poll(100U);
    assert(meas_cmd_cnt == 1U);
    BspSht4x_GetReading(&r);
    assert(r.valid == 0U); /* 尚未满 12 ms */

    BspSht4x_Poll(105U);
    BspSht4x_GetReading(&r);
    assert(r.valid == 0U);

    BspSht4x_Poll(112U);
    BspSht4x_GetReading(&r);
    assert(r.valid == 1U && r.addr == 0x44U && r.temp_deci_c == 246 && r.rh_deci_pct == 500);

    /* 5. 单次 CRC 错误保留上次有效值，连续 3 次失败才判定失效 */
    tx_payload[2] ^= 0xFFU;
    BspSht4x_Poll(1100U); BspSht4x_Poll(1112U); /* 第 1 次失败 */
    BspSht4x_GetReading(&r);
    assert(r.valid == 1U && r.temp_deci_c == 246);

    BspSht4x_Poll(2100U); BspSht4x_Poll(2112U); /* 第 2 次失败 */
    BspSht4x_GetReading(&r);
    assert(r.valid == 1U && r.temp_deci_c == 246);

    BspSht4x_Poll(3100U); BspSht4x_Poll(3112U); /* 第 3 次失败 -> 失效并尝试备地址 0x45 */
    BspSht4x_GetReading(&r);
    assert(r.valid == 0U);

    /* 6. 验证自动切换到备地址 0x45 后恢复有效读数 */
    slave_addr = 0x45U;
    make_sht4x_frame(tx_payload, 28086U, 32000U); /* ~30.0 ℃ */
    BspSht4x_Poll(4100U); BspSht4x_Poll(4112U);
    BspSht4x_GetReading(&r);
    assert(r.valid == 1U && r.addr == 0x45U && r.temp_deci_c == 300);

    puts("sht4x: PB8/PB9 open-drain I2C, CRC-8(0x31), signed T/RH math, 1Hz non-blocking poll, 3-error guard & 0x44/0x45 probe passed");
    return 0;
}
