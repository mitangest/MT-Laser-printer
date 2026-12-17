/**
  ******************************************************************************
  * @file    app_buzzer.h
  * @brief   无源蜂鸣器业务提示音状态机（单次定频 / 周期脉冲 / 多音符序列 / OTA 与归零提示音）
  ******************************************************************************
  */
#ifndef APP_BUZZER_H
#define APP_BUZZER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 预置业务提示音参数（适配常见 2.4–2.7 kHz 无源蜂鸣器谐振峰） */
#define APP_BUZZER_BOOT_FREQ_HZ          2700U   /* App 进入 Bootloader 短鸣频率 (Hz) */
#define APP_BUZZER_BOOT_MS               120U    /* App 进入 Bootloader 短鸣时长 (ms) */

#define APP_BUZZER_HOME_TICK_FREQ_HZ     2400U   /* 归零进行中提示音频率 (Hz) */
#define APP_BUZZER_HOME_TICK_ON_MS       120U    /* 归零进行中单次短鸣时长 (ms) */
#define APP_BUZZER_HOME_TICK_PERIOD_MS   2000U   /* 归零进行中提示周期：每 2 秒叫一下 */

#define APP_BUZZER_HOME_DONE_FREQ_HZ     2700U   /* 归零完成长提示音频率 (Hz) */
#define APP_BUZZER_HOME_DONE_MS          2000U   /* 归零完成提示音时长：2 秒 */

#define APP_BUZZER_MAX_SEQ_NOTES         8U      /* 多音符序列最大步数（预留扩展） */

typedef enum
{
    APP_BUZZER_MODE_IDLE     = 0U,  /* 空闲静音 */
    APP_BUZZER_MODE_ONESHOT  = 1U,  /* 单次定频定时提示音 */
    APP_BUZZER_MODE_REPEAT   = 2U,  /* 周期脉冲提示音（如归零中每 2 s 叫一次） */
    APP_BUZZER_MODE_SEQUENCE = 3U   /* 多音符序列（预留扩展：开机音/完成音/告警音） */
} AppBuzzerMode_t;

typedef struct
{
    uint16_t freq_hz;       /* 0 表示静音休止 */
    uint16_t duration_ms;   /* 本步持续时长 (ms) */
} AppBuzzerNote_t;

/* 初始化蜂鸣器业务状态机并确保硬件静音 */
void AppBuzzer_Init(void);

/* 基础播放控制接口（非阻塞，由 AppBuzzer_Tick 驱动步进与自动关断） */
void AppBuzzer_Stop(void);
void AppBuzzer_PlayTone(uint16_t freq_hz, uint32_t duration_ms, uint32_t now_ms);
void AppBuzzer_PlayRepeat(uint16_t freq_hz, uint32_t on_ms, uint32_t period_ms, uint32_t now_ms);
void AppBuzzer_PlaySequence(const AppBuzzerNote_t *notes, uint8_t count, uint32_t now_ms);

/* 业务快捷接口（跨任务安全，通过待处理标志交由 ledTask 统一驱动 TIM2） */
void AppBuzzer_PlayBootloaderEnterBlocking(void);   /* 从 App 进入 Bootloader 时叫一下（阻塞并静音） */
void AppBuzzer_NotifyHomingDone(uint32_t now_ms);   /* 归零完成：触发 2 秒提示音 */
void AppBuzzer_NotifyHomingStopped(void);           /* 归零失败/中止/急停：立即静音 */

/* 周期驱动入口（在 ledTask 25 ms 周期调用，自动跟踪归零状态并驱动硬件 PWM） */
void AppBuzzer_Tick(uint32_t now_ms, uint8_t homing_active);

/* 状态查询（供诊断与单元测试使用） */
AppBuzzerMode_t AppBuzzer_GetMode(void);
uint8_t         AppBuzzer_IsSounding(void);
uint16_t        AppBuzzer_GetCurrentFreqHz(void);

#ifdef __cplusplus
}
#endif

#endif /* APP_BUZZER_H */
