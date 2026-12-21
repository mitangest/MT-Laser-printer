/**
  ******************************************************************************
  * @file    app_buzzer.h
  * @brief   无源蜂鸣器业务提示音状态机（单次定频 / 周期脉冲 / 多音符序列与统一 0.5 s 业务提示音）
  ******************************************************************************
  */
#ifndef APP_BUZZER_H
#define APP_BUZZER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 统一业务短鸣参数（适配常见 2.4–2.7 kHz 无源蜂鸣器谐振峰，统一 0.5 秒短叫） */
#define APP_BUZZER_SHORT_BEEP_FREQ_HZ    2700U   /* 业务短鸣频率 (Hz) */
#define APP_BUZZER_SHORT_BEEP_MS         500U    /* 业务短鸣时长：0.5 秒 (500 ms) */

/* 故障演练/安全联锁持续警报参数：2700 Hz 急促间歇鸣叫（响 200 ms / 停 400 ms，辨识度高且不刺耳） */
#define APP_BUZZER_ALARM_FREQ_HZ         2700U   /* 故障警报频率 (Hz) */
#define APP_BUZZER_ALARM_ON_MS           200U    /* 警报每周期发声时长 (ms) */
#define APP_BUZZER_ALARM_PERIOD_MS       600U    /* 警报脉冲总周期 (ms) */

#define APP_BUZZER_MAX_SEQ_NOTES         8U      /* 多音符序列最大步数（预留扩展） */

typedef enum
{
    APP_BUZZER_MODE_IDLE     = 0U,  /* 空闲静音 */
    APP_BUZZER_MODE_ONESHOT  = 1U,  /* 单次定频定时提示音 */
    APP_BUZZER_MODE_REPEAT   = 2U,  /* 周期脉冲提示音（预留扩展） */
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

/* 业务快捷接口（跨任务安全，通过待处理标志交由 ledTask 统一驱动 TIM2，统一 0.5 秒短叫） */
void AppBuzzer_NotifyShortBeep(void);               /* 触发一次统一 0.5 秒短鸣 */
void AppBuzzer_NotifyBootReady(void);               /* 上电启动完成后：0.5 秒短鸣 */
void AppBuzzer_NotifyCalibDone(void);               /* 校准完成时：0.5 秒短鸣 */
void AppBuzzer_NotifyPrintStart(void);              /* 收到打印任务开始打印时：0.5 秒短鸣 */
void AppBuzzer_NotifyPrintDone(void);               /* 打印任务完成时：0.5 秒短鸣 */
void AppBuzzer_NotifyAlarm(void);                   /* 故障演练/安全警报：持续 200ms/600ms 间歇鸣叫直至静音 */
void AppBuzzer_NotifyStop(void);                    /* 急停/中止/故障恢复：立即静音 */

/* 周期驱动入口（在 ledTask 25 ms 周期调用，统一消费待处理事件并驱动硬件 PWM） */
void AppBuzzer_Tick(uint32_t now_ms);

/* 状态查询（供诊断与单元测试使用） */
AppBuzzerMode_t AppBuzzer_GetMode(void);
uint8_t         AppBuzzer_IsSounding(void);
uint16_t        AppBuzzer_GetCurrentFreqHz(void);

#ifdef __cplusplus
}
#endif

#endif /* APP_BUZZER_H */
