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

    uint8_t         homing_prev;          /* 上一拍归零状态，用于检测 0->1 / 1->0 边沿 */
    uint8_t         homing_repeat_owned;  /* 1=当前播放中的 REPEAT 音归属归零提示（归零退出时须自动停音） */

    uint8_t         out_on;               /* 当前硬件输出缓存，避免重复写入 TIM2 产生破音 */
    uint16_t        out_freq_hz;
} AppBuzzerCtx_t;

static AppBuzzerCtx_t s_bz;

/* 跨任务轻量化事件邮箱：由 motionTask / commTask 置位，ledTask 的 AppBuzzer_Tick 独占消费并操作 TIM2 */
static volatile uint8_t  s_pending_done    = 0U;
static volatile uint8_t  s_pending_stop    = 0U;
static volatile uint32_t s_pending_done_ms = 0U;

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
    s_bz.mode                = APP_BUZZER_MODE_IDLE;
    s_bz.freq_hz             = 0U;
    s_bz.on_ms               = 0U;
    s_bz.period_ms           = 0U;
    s_bz.seq_len             = 0U;
    s_bz.seq_idx             = 0U;
    s_bz.homing_repeat_owned = 0U;
    ApplyOutput(0U, 0U);
}

static void StartOneshotInternal(uint16_t freq_hz, uint32_t duration_ms, uint32_t now_ms)
{
    if ((freq_hz == 0U) || (duration_ms == 0U))
    {
        ResetToIdle();
        return;
    }
    s_bz.mode                = APP_BUZZER_MODE_ONESHOT;
    s_bz.freq_hz             = freq_hz;
    s_bz.on_ms               = duration_ms;
    s_bz.period_ms           = 0U;
    s_bz.start_ms            = now_ms;
    s_bz.homing_repeat_owned = 0U;
    ApplyOutput(1U, freq_hz);
}

static void StartRepeatInternal(uint16_t freq_hz, uint32_t on_ms, uint32_t period_ms, uint32_t now_ms, uint8_t owned_by_homing)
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
    s_bz.mode                = APP_BUZZER_MODE_REPEAT;
    s_bz.freq_hz             = freq_hz;
    s_bz.on_ms               = on_ms;
    s_bz.period_ms           = period_ms;
    s_bz.start_ms            = now_ms;
    s_bz.homing_repeat_owned = owned_by_homing;
    ApplyOutput(1U, freq_hz);
}

void AppBuzzer_Init(void)
{
    memset(&s_bz, 0, sizeof(s_bz));
    s_pending_done    = 0U;
    s_pending_stop    = 0U;
    s_pending_done_ms = 0U;
    BspBuzzer_Off();
}

void AppBuzzer_Stop(void)
{
    s_pending_done = 0U;
    s_pending_stop = 0U;
    ResetToIdle();
}

void AppBuzzer_PlayTone(uint16_t freq_hz, uint32_t duration_ms, uint32_t now_ms)
{
    s_pending_stop = 0U;
    s_pending_done = 0U;
    StartOneshotInternal(freq_hz, duration_ms, now_ms);
}

void AppBuzzer_PlayRepeat(uint16_t freq_hz, uint32_t on_ms, uint32_t period_ms, uint32_t now_ms)
{
    s_pending_stop = 0U;
    s_pending_done = 0U;
    StartRepeatInternal(freq_hz, on_ms, period_ms, now_ms, 0U);
}

void AppBuzzer_PlaySequence(const AppBuzzerNote_t *notes, uint8_t count, uint32_t now_ms)
{
    s_pending_stop = 0U;
    s_pending_done = 0U;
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
    s_bz.seq_len             = count;
    s_bz.seq_idx             = 0U;
    s_bz.step_start_ms       = now_ms;
    s_bz.mode                = APP_BUZZER_MODE_SEQUENCE;
    s_bz.homing_repeat_owned = 0U;
    ApplyOutput((s_bz.seq[0].freq_hz != 0U) ? 1U : 0U, s_bz.seq[0].freq_hz);
}

void AppBuzzer_PlayBootloaderEnterBlocking(void)
{
    s_pending_done = 0U;
    s_pending_stop = 0U;
    ResetToIdle();
    BspBuzzer_BeepBlocking(APP_BUZZER_BOOT_FREQ_HZ, APP_BUZZER_BOOT_MS);
}

void AppBuzzer_NotifyHomingDone(uint32_t now_ms)
{
    s_pending_stop    = 0U;
    s_pending_done_ms = now_ms;
    s_pending_done    = 1U;
}

void AppBuzzer_NotifyHomingStopped(void)
{
    s_pending_done = 0U;
    s_pending_stop = 1U;
}

void AppBuzzer_Tick(uint32_t now_ms, uint8_t homing_active)
{
    uint8_t homing_now = (homing_active != 0U) ? 1U : 0U;

    /* 1. 优先消费跨任务停止/完成事件 */
    if (s_pending_stop != 0U)
    {
        s_pending_stop = 0U;
        ResetToIdle();
    }
    else if (s_pending_done != 0U)
    {
        (void)s_pending_done_ms;
        s_pending_done = 0U;
        /* 以当前 ledTask 时钟作为 2 秒完成音起点，确保实机听感严格满 2000 ms */
        StartOneshotInternal(APP_BUZZER_HOME_DONE_FREQ_HZ, APP_BUZZER_HOME_DONE_MS, now_ms);
    }

    /* 2. 跟踪归零状态边沿：进入归零 -> 启动每 2 秒短鸣；非完成退出归零 -> 立即停掉归零短鸣 */
    if ((homing_now != 0U) && (s_bz.homing_prev == 0U))
    {
        StartRepeatInternal(APP_BUZZER_HOME_TICK_FREQ_HZ,
                            APP_BUZZER_HOME_TICK_ON_MS,
                            APP_BUZZER_HOME_TICK_PERIOD_MS,
                            now_ms,
                            1U);
    }
    else if ((homing_now == 0U) && (s_bz.homing_prev != 0U))
    {
        if (s_bz.homing_repeat_owned != 0U)
        {
            ResetToIdle();
        }
    }
    s_bz.homing_prev = homing_now;

    /* 3. 推进当前非阻塞音频状态机 */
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
