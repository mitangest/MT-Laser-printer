/**
  ******************************************************************************
  * @file    bsp_sht4x.h
  * @brief   STM32F407 PB8(SCL) / PB9(SDA) SHT4x 温湿度传感器非阻塞底层驱动
  *
  * 硬件与协议说明（对照 Sensirion SHT4x 数据手册与官方例程）：
  *   - I2C 引脚：PB8 = SCL（LQFP100 脚 95），PB9 = SDA（LQFP100 脚 96），开漏输出 + 内部上拉
  *   - 默认 7 位地址：0x44（SHT4x-AD1B），失败时自动探测 0x45（SHT4x-BD1B）
  *   - 测量命令：0xFD（高精度模式，最大转换时间 8.3 ms，本驱动等待 12 ms 非阻塞读取）
  *   - CRC-8 校验：多项式 0x31 (x^8 + x^5 + x^4 + 1)，初值 0xFF，温度与湿度各自校验
  *   - 换算公式：T = -45 + 175 * S_T / 65535 (℃)，RH = -6 + 125 * S_RH / 65535 (%RH)
  *   - 容错保护：上电 9 时钟总线恢复；单次失败保留上次有效值，连续 3 次失败才标记失效
  ******************************************************************************
  */
#ifndef BSP_SHT4X_H
#define BSP_SHT4X_H

#include "main.h"
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BSP_SHT4X_SCL_PORT            GPIOB
#define BSP_SHT4X_SCL_PIN             GPIO_PIN_8
#define BSP_SHT4X_SDA_PORT            GPIOB
#define BSP_SHT4X_SDA_PIN             GPIO_PIN_9

#define BSP_SHT4X_ADDR_PRIMARY        0x44U
#define BSP_SHT4X_ADDR_SECONDARY      0x45U

#define BSP_SHT4X_CMD_MEASURE_HPM     0xFDU  /* 高精度温湿度测量（~8.3 ms） */
#define BSP_SHT4X_CMD_MEASURE_LPM     0xE0U  /* 低功耗测量 */
#define BSP_SHT4X_CMD_READ_SERIAL     0x89U  /* 读取芯片序列号 */
#define BSP_SHT4X_CMD_SOFT_RESET      0x94U  /* 软复位（~1 ms） */

#define BSP_SHT4X_POLL_INTERVAL_MS    1000U  /* 1 Hz 采样，避免传感器自发热 */
#define BSP_SHT4X_MEAS_WAIT_MS        12U    /* 高精度转换等待时间（手册最大 8.3 ms） */
#define BSP_SHT4X_MAX_CONSEC_ERR      3U     /* 连续失败 3 次才判定离线 */

typedef struct
{
    int16_t  temp_deci_c;    /* 温度（0.1 ℃，带符号，例如 246 表示 24.6 ℃，-52 表示 -5.2 ℃） */
    int16_t  rh_deci_pct;    /* 相对湿度（0.1 %RH，钳位 0..1000） */
    uint8_t  valid;          /* 1=读数有效，0=未检测到传感器或连续失败超限 */
    uint8_t  addr;           /* 当前命中的 7 位 I2C 地址（0x44 或 0x45） */
    uint32_t sample_tick_ms; /* 最近一次有效采样的 HAL tick */
} BspSht4xReading_t;

/* 初始化 PB8/PB9 开漏 I2C 与 DWT 微秒计数，执行总线恢复并探测/软复位 SHT4x（即使未接传感器也不报错阻塞启动） */
void BspSht4x_Init(void);

/* 非阻塞状态机轮询（建议由低优先级任务每 25 ms 调用，内部 1 Hz 触发测量、12 ms 后回读） */
void BspSht4x_Poll(uint32_t now_ms);

/* 查询最新温湿度读数快照（供遥测与诊断读取） */
void BspSht4x_GetReading(BspSht4xReading_t *out);

/* 纯计算工具：SHT4x CRC-8 (poly=0x31, init=0xFF) 与 6 字节原始帧解析（便于单元测试） */
uint8_t BspSht4x_Crc8(const uint8_t *data, size_t len);
uint8_t BspSht4x_ParseRaw6(const uint8_t raw[6], int16_t *out_temp_deci_c, int16_t *out_rh_deci_pct);

#ifdef __cplusplus
}
#endif

#endif /* BSP_SHT4X_H */
