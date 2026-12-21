/**
  ******************************************************************************
  * @file    app_buzzer.c
  * @brief   无源蜂鸣器业务提示音状态机实现
  ******************************************************************************
  */
#include "app_buzzer.h"
#include "bsp_buzzer.h"
#include <stddef.h>
#include <string.h>

typedef struct
{
    AppBuzzerMode_t mode;
    uint16_t        freq_hz;
    uint32_t        on_ms;
    uint32_t        period_ms;
    uint32_t        start_ms;

    AppBuzzerNote_t seq[APP_BUZZER_MAX_SEQ_NOTES];
    uint8_t         seq_len;
    uint8_t         seq_idx;
    uint32_t        step_start_ms;

    uint8_t         out_on;               /* 当前硬件输出缓存，避免重复写入 TIM2 产生破音 */
    uint16_t        out_freq_hz;
} AppBuzzerCtx_t;

static AppBuzzerCtx_t s_bz;

/* 跨任务轻量化事件邮箱：由 motionTask / commTask 置位，ledTask 的 AppBuzzer_Tick 独占消费并操作 TIM2 */
static volatile uint8_t s_pending_short_beep = 0U;
static volatile uint8_t s_pending_alarm      = 0U;
static volatile uint8_t s_pending_stop       = 0U;

static void ApplyOutput(uint8_t want_on, uint16_t want_freq_hz)
{
    if ((want_on == 0U) || (want_freq_hz == 0U))
    {
        if (s_bz.out_on != 0U)
        {
            BspBuzzer_Off();
            s_bz.out_on      = 0U;
            s_bz.out_freq_hz = 0U;
        }
        return;
    }

    if ((s_bz.out_on == 0U) || (s_bz.out_freq_hz != want_freq_hz))
    {
        if (BspBuzzer_On(want_freq_hz) == HAL_OK)
        {
            s_bz.out_on      = 1U;
            s_bz.out_freq_hz = want_freq_hz;
        }
    }
}

static void ResetToIdle(void)
{
    s_bz.mode      = APP_BUZZER_MODE_IDLE;
    s_bz.freq_hz   = 0U;
    s_bz.on_ms     = 0U;
    s_bz.period_ms = 0U;
    s_bz.seq_len   = 0U;
    s_bz.seq_idx   = 0U;
    ApplyOutput(0U, 0U);
}

static void StartOneshotInternal(uint16_t freq_hz, uint32_t duration_ms, uint32_t now_ms)
{
    if ((freq_hz == 0U) || (duration_ms == 0U))
    {
        ResetToIdle();
        return;
    }
    s_bz.mode      = APP_BUZZER_MODE_ONESHOT;
    s_bz.freq_hz   = freq_hz;
    s_bz.on_ms     = duration_ms;
    s_bz.period_ms = 0U;
    s_bz.start_ms  = now_ms;
    ApplyOutput(1U, freq_hz);
}

static void StartRepeatInternal(uint16_t freq_hz, uint32_t on_ms, uint32_t period_ms, uint32_t now_ms)
{
    if ((freq_hz == 0U) || (on_ms == 0U) || (period_ms == 0U))
    {
        ResetToIdle();
        return;
    }
    if (on_ms > period_ms)
    {
        on_ms = period_ms;
    }
    s_bz.mode      = APP_BUZZER_MODE_REPEAT;
    s_bz.freq_hz   = freq_hz;
    s_bz.on_ms     = on_ms;
    s_bz.period_ms = period_ms;
    s_bz.start_ms  = now_ms;
    ApplyOutput(1U, freq_hz);
}

void AppBuzzer_Init(void)
{
    memset(&s_bz, 0, sizeof(s_bz));
    s_pending_short_beep = 0U;
    s_pending_alarm      = 0U;
    s_pending_stop       = 0U;
    BspBuzzer_Off();
}

void AppBuzzer_Stop(void)
{
    s_pending_short_beep = 0U;
    s_pending_alarm      = 0U;
    s_pending_stop       = 0U;
    ResetToIdle();
}

void AppBuzzer_PlayTone(uint16_t freq_hz, uint32_t duration_ms, uint32_t now_ms)
{
    s_pending_stop       = 0U;
    s_pending_alarm      = 0U;
    s_pending_short_beep = 0U;
    StartOneshotInternal(freq_hz, duration_ms, now_ms);
}

void AppBuzzer_PlayRepeat(uint16_t freq_hz, uint32_t on_ms, uint32_t period_ms, uint32_t now_ms)
{
    s_pending_stop       = 0U;
    s_pending_alarm      = 0U;
    s_pending_short_beep = 0U;
    StartRepeatInternal(freq_hz, on_ms, period_ms, now_ms);
}

void AppBuzzer_PlaySequence(const AppBuzzerNote_t *notes, uint8_t count, uint32_t now_ms)
{
    s_pending_stop       = 0U;
    s_pending_alarm      = 0U;
    s_pending_short_beep = 0U;
    if ((notes == NULL) || (count == 0U))
    {
        ResetToIdle();
        return;
    }
    if (count > APP_BUZZER_MAX_SEQ_NOTES)
    {
        count = APP_BUZZER_MAX_SEQ_NOTES;
    }
    memcpy(s_bz.seq, notes, (size_t)count * sizeof(AppBuzzerNote_t));
    s_bz.seq_len       = count;
    s_bz.seq_idx       = 0U;
    s_bz.step_start_ms = now_ms;
    s_bz.mode          = APP_BUZZER_MODE_SEQUENCE;
    ApplyOutput((s_bz.seq[0].freq_hz != 0U) ? 1U : 0U, s_bz.seq[0].freq_hz);
}

void AppBuzzer_NotifyShortBeep(void)
{
    s_pending_stop       = 0U;
    s_pending_alarm      = 0U;
    s_pending_short_beep = 1U;
}

void AppBuzzer_NotifyBootReady(void)
{
    AppBuzzer_NotifyShortBeep();
}

void AppBuzzer_NotifyCalibDone(void)
{
    AppBuzzer_NotifyShortBeep();
}

void AppBuzzer_NotifyPrintStart(void)
{
    AppBuzzer_NotifyShortBeep();
}

void AppBuzzer_NotifyPrintDone(void)
{
    AppBuzzer_NotifyShortBeep();
}

void AppBuzzer_NotifyAlarm(void)
{
    s_pending_stop       = 0U;
    s_pending_short_beep = 0U;
    s_pending_alarm      = 1U;
}

void AppBuzzer_NotifyStop(void)
{
    s_pending_short_beep = 0U;
    s_pending_alarm      = 0U;
    s_pending_stop       = 1U;
}

void AppBuzzer_Tick(uint32_t now_ms)
{
    /* 1. 优先消费跨任务停止、警报或 0.5 秒短鸣事件 */
    if (s_pending_stop != 0U)
    {
        s_pending_stop = 0U;
        ResetToIdle();
    }
    else if (s_pending_alarm != 0U)
    {
        s_pending_alarm = 0U;
        StartRepeatInternal(APP_BUZZER_ALARM_FREQ_HZ,
                            APP_BUZZER_ALARM_ON_MS,
                            APP_BUZZER_ALARM_PERIOD_MS,
                            now_ms);
    }
    else if (s_pending_short_beep != 0U)
    {
        s_pending_short_beep = 0U;
        /* 以当前 ledTask 时钟作为 500 ms 起点，保证每次业务短鸣实机听感稳定满 0.5 秒 */
        StartOneshotInternal(APP_BUZZER_SHORT_BEEP_FREQ_HZ, APP_BUZZER_SHORT_BEEP_MS, now_ms);
    }

    /* 2. 推进当前非阻塞音频状态机 */
    switch (s_bz.mode)
    {
    case APP_BUZZER_MODE_IDLE:
        ApplyOutput(0U, 0U);
        break;

    case APP_BUZZER_MODE_ONESHOT:
        if ((uint32_t)(now_ms - s_bz.start_ms) >= s_bz.on_ms)
        {
            ResetToIdle();
        }
        else
        {
            ApplyOutput(1U, s_bz.freq_hz);
        }
        break;

    case APP_BUZZER_MODE_REPEAT:
    {
        uint32_t elapsed = (uint32_t)(now_ms - s_bz.start_ms);
        uint32_t phase   = (s_bz.period_ms > 0U) ? (elapsed % s_bz.period_ms) : 0U;
        if (phase < s_bz.on_ms)
        {
            ApplyOutput(1U, s_bz.freq_hz);
        }
        else
        {
            ApplyOutput(0U, 0U);
        }
        break;
    }

    case APP_BUZZER_MODE_SEQUENCE:
        while ((s_bz.seq_idx < s_bz.seq_len) &&
               ((uint32_t)(now_ms - s_bz.step_start_ms) >= (uint32_t)s_bz.seq[s_bz.seq_idx].duration_ms))
        {
            s_bz.step_start_ms += (uint32_t)s_bz.seq[s_bz.seq_idx].duration_ms;
            s_bz.seq_idx++;
        }
        if (s_bz.seq_idx >= s_bz.seq_len)
        {
            ResetToIdle();
        }
        else
        {
            uint16_t f = s_bz.seq[s_bz.seq_idx].freq_hz;
            ApplyOutput((f != 0U) ? 1U : 0U, f);
        }
        break;

    default:
        ResetToIdle();
        break;
    }
}

AppBuzzerMode_t AppBuzzer_GetMode(void)
{
    return s_bz.mode;
}

uint8_t AppBuzzer_IsSounding(void)
{
    return s_bz.out_on;
}

uint16_t AppBuzzer_GetCurrentFreqHz(void)
{
    return s_bz.out_freq_hz;
}
