/**
  ******************************************************************************
  * @file    test_buzzer.c
  * @brief   宿主机单元测试：PB11 (TIM2_CH4) 无源蜂鸣器底层驱动与业务提示音状态机
  *
  * 覆盖验证：
  *   1. BspBuzzer_Init/SetTone/On/Off/BeepBlocking 对 TIM2 ARR/CCR4/CNT/EGR 的精确控制与越界拦截
  *   2. 四类业务提示音统一为 0.5 秒 (500 ms) 短鸣：上电启动完成 / 开始打印 / 打印完成 / 校准完成
  *   3. 无事件期间保持全程静音（不再在归零过程中每 2 秒鸣叫）
  *   4. 急停/中止立即静音、重复触发完整续满 500 ms；基础 PlayTone/PlayRepeat/PlaySequence 接口正常
  ******************************************************************************
  */
#include <assert.h>
#include <stdio.h>
#include "../BSP/bsp_buzzer.c"
#include "../App/app_buzzer.c"

GPIO_TypeDef      test_gpioa;
GPIO_TypeDef      test_gpiob;
TIM_TypeDef       test_tim2;
TIM_HandleTypeDef htim2;
TIM_TypeDef       test_tim5;
TIM_HandleTypeDef htim5;

static uint32_t s_sim_tick = 0U;
static unsigned s_pwm_starts = 0U;
static unsigned s_ug_events = 0U;
static unsigned s_delay_calls = 0U;
static uint32_t s_last_delay_ms = 0U;
static uint32_t s_delay_ccr4_snapshot = 0U;
static int      s_fail_pwm_start = 0;

uint32_t HAL_GetTick(void)
{
    return s_sim_tick;
}

void HAL_Delay(uint32_t ms)
{
    s_delay_calls++;
    s_last_delay_ms = ms;
    s_delay_ccr4_snapshot = test_tim2.CCR4;
    s_sim_tick += ms;
}

HAL_StatusTypeDef HAL_TIM_PWM_Start(TIM_HandleTypeDef *timer, uint32_t channel)
{
    assert(timer == &htim2);
    assert(channel == TIM_CHANNEL_4);
    assert(test_tim2.CCR4 == 0U);
    if (s_fail_pwm_start != 0)
    {
        return HAL_ERROR;
    }
    s_pwm_starts++;
    return HAL_OK;
}

HAL_StatusTypeDef HAL_TIM_PWM_Stop(TIM_HandleTypeDef *timer, uint32_t channel)
{
    (void)timer;
    (void)channel;
    return HAL_OK;
}

HAL_StatusTypeDef HAL_TIM_GenerateEvent(TIM_HandleTypeDef *timer, uint32_t event_source)
{
    assert(timer == &htim2);
    assert(event_source == TIM_EVENTSOURCE_UPDATE);
    timer->Instance->EGR |= event_source;
    s_ug_events++;
    return HAL_OK;
}

static void Test_BspBuzzerLowLevel(void)
{
    /* 未绑定 TIM2 前初始化与发声必须失败 */
    assert(BspBuzzer_Init() == HAL_ERROR);
    assert(BspBuzzer_IsReady() == 0U);
    assert(BspBuzzer_On(2700U) == HAL_ERROR);

    /* PWM 启动失败时不置位 ready 且保持 CCR4=0 */
    htim2.Instance = TIM2;
    test_tim2.CCR4 = 500U;
    s_fail_pwm_start = 1;
    assert(BspBuzzer_Init() == HAL_ERROR);
    assert(BspBuzzer_IsReady() == 0U);
    assert(test_tim2.CCR4 == 0U);

    /* 正常初始化：启动 TIM2_CH4 且保持静音 */
    s_fail_pwm_start = 0;
    test_tim2.CCR4 = 333U;
    assert(BspBuzzer_Init() == HAL_OK);
    assert(BspBuzzer_IsReady() == 1U);
    assert(s_pwm_starts == 1U);
    assert(test_tim2.CCR4 == 0U && BspBuzzer_IsActive() == 0U && BspBuzzer_GetFreqHz() == 0U);
    /* 重复初始化幂等 */
    assert(BspBuzzer_Init() == HAL_OK && s_pwm_starts == 1U);

    /* 2700 Hz 50% 占空比：1 MHz / 2700 = 370 ticks -> ARR=369, CCR4=185 */
    test_tim2.CNT = 900U;
    unsigned prev_ug = s_ug_events;
    assert(BspBuzzer_On(2700U) == HAL_OK);
    assert(BspBuzzer_IsActive() == 1U && BspBuzzer_GetFreqHz() == 2700U);
    assert(test_tim2.ARR == 369U && test_tim2.CCR4 == 185U);
    assert(test_tim2.CNT == 0U && s_ug_events == prev_ug + 1U);

    /* 越界频率/占空比拒绝且不破坏当前状态 */
    assert(BspBuzzer_SetTone(99U, 500U) == HAL_ERROR);
    assert(BspBuzzer_SetTone(10001U, 500U) == HAL_ERROR);
    assert(BspBuzzer_SetTone(2000U, 1001U) == HAL_ERROR);
    assert(BspBuzzer_GetFreqHz() == 2700U && test_tim2.CCR4 == 185U);

    /* freq=0 或 duty=0 立即静音 */
    assert(BspBuzzer_SetTone(2700U, 0U) == HAL_OK);
    assert(BspBuzzer_IsActive() == 0U && test_tim2.CCR4 == 0U);
    assert(BspBuzzer_SetTone(2000U, 250U) == HAL_OK);
    assert(test_tim2.ARR == 499U && test_tim2.CCR4 == 125U);
    BspBuzzer_Off();
    assert(BspBuzzer_IsActive() == 0U && test_tim2.CCR4 == 0U);

    /* 验证基础阻塞短鸣接口：延时期间发声，返回前自动静音 */
    s_delay_calls = 0U;
    s_delay_ccr4_snapshot = 0U;
    BspBuzzer_BeepBlocking(2700U, 150U);
    assert(s_delay_calls == 1U && s_last_delay_ms == 150U);
    assert(s_delay_ccr4_snapshot > 0U);
    assert(test_tim2.CCR4 == 0U && BspBuzzer_IsActive() == 0U);
}

static void AssertSingleHalfSecondBeep(void (*trigger_fn)(void), uint32_t t0)
{
    trigger_fn();
    AppBuzzer_Tick(t0);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_ONESHOT);
    assert(AppBuzzer_IsSounding() == 1U);
    assert(AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_SHORT_BEEP_FREQ_HZ);
    assert(test_tim2.CCR4 > 0U);

    /* 0..475 ms 全程稳定发声，不得提前熄音 */
    for (uint32_t dt = 25U; dt < APP_BUZZER_SHORT_BEEP_MS; dt += 25U)
    {
        AppBuzzer_Tick(t0 + dt);
        assert(AppBuzzer_IsSounding() == 1U);
        assert(AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_SHORT_BEEP_FREQ_HZ);
        assert(test_tim2.CCR4 > 0U);
    }

    /* 满 500 ms (0.5 s) 精准自动静音 */
    AppBuzzer_Tick(t0 + APP_BUZZER_SHORT_BEEP_MS);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE);
    assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);
}

static void Test_UnifiedShortBeepTriggers(void)
{
    AppBuzzer_Init();

    /* 无触发事件时持续静音（即使运行超过数秒也不应出现周期性鸣叫） */
    for (uint32_t t = 0U; t <= 5000U; t += 25U)
    {
        AppBuzzer_Tick(t);
        assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE);
        assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);
    }

    /* 依次验证全部四类统一 0.5 秒短鸣事件 */
    AssertSingleHalfSecondBeep(AppBuzzer_NotifyBootReady,  6000U);
    AssertSingleHalfSecondBeep(AppBuzzer_NotifyCalibDone,  7000U);
    AssertSingleHalfSecondBeep(AppBuzzer_NotifyPrintStart, 8000U);
    AssertSingleHalfSecondBeep(AppBuzzer_NotifyPrintDone,  9000U);
}

static void Test_StopRetriggerAndFoundationApis(void)
{
    AppBuzzer_Init();

    /* 1. 发声中途收到急停/中止通知：立即静音 */
    AppBuzzer_NotifyPrintStart();
    AppBuzzer_Tick(10000U);
    assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_NotifyStop();
    AppBuzzer_Tick(10025U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE);
    assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);

    /* 2. 短鸣尚未结束时再次触发短鸣：重新计满完整 500 ms */
    AppBuzzer_NotifyPrintStart();
    AppBuzzer_Tick(11000U);
    assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(11200U);
    AppBuzzer_NotifyPrintDone();
    AppBuzzer_Tick(11225U);
    assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(11700U); /* 距 11225 仅 475 ms，仍应发声 */
    assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(11725U); /* 距 11225 满 500 ms，精准静音 */
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE && AppBuzzer_IsSounding() == 0U);

    /* 3. 验证保留的基础周期脉冲扩展接口 (PlayRepeat) */
    AppBuzzer_PlayRepeat(2400U, 100U, 1000U, 15000U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_REPEAT && AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(15100U);
    assert(AppBuzzer_IsSounding() == 0U);
    AppBuzzer_Tick(16000U);
    assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == 2400U);
    AppBuzzer_Stop();
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE && AppBuzzer_IsSounding() == 0U);

    /* 4. 验证保留的基础多音符序列扩展接口 (PlaySequence) */
    static const AppBuzzerNote_t melody[3] = {
        { 2000U, 100U },
        { 0U,     50U },
        { 3000U, 100U }
    };
    AppBuzzer_PlaySequence(melody, 3U, 20000U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_SEQUENCE);
    assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == 2000U);

    AppBuzzer_Tick(20100U);
    assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);

    AppBuzzer_Tick(20150U);
    assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == 3000U);

    AppBuzzer_Tick(20250U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE && AppBuzzer_IsSounding() == 0U);

    /* 5. 验证故障警报跨任务通知 (AppBuzzer_NotifyAlarm)：200ms 响 / 400ms 停周期鸣叫，收到 Stop 立即静音 */
    AppBuzzer_NotifyAlarm();
    AppBuzzer_Tick(30000U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_REPEAT);
    assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_ALARM_FREQ_HZ);
    AppBuzzer_Tick(30175U);
    assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(30200U);
    assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);
    AppBuzzer_Tick(30600U);
    assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_ALARM_FREQ_HZ);
    AppBuzzer_NotifyStop();
    AppBuzzer_Tick(30625U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE && AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);
}

int main(void)
{
    Test_BspBuzzerLowLevel();
    Test_UnifiedShortBeepTriggers();
    Test_StopRetriggerAndFoundationApis();
    puts("buzzer: PB11/TIM2_CH4 PWM driver, unified 0.5s beeps (boot/calib/print_start/print_done), stop and foundation APIs passed");
    return 0;
}
