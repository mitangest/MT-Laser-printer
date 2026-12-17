/**
  ******************************************************************************
  * @file    test_buzzer.c
  * @brief   宿主机单元测试：PB11 (TIM2_CH4) 无源蜂鸣器底层驱动与业务提示音状态机
  *
  * 覆盖验证：
  *   1. BspBuzzer_Init/SetTone/On/Off/BeepBlocking 对 TIM2 ARR/CCR4/CNT/EGR 的精确控制与越界拦截
  *   2. 从 App 进入 Bootloader 提示音（短鸣一下后自动静音）
  *   3. 归零进行中每 2 秒鸣叫一次（120 ms ON / 1880 ms OFF 周期精确）
  *   4. 归零完成后发出持续 2 秒的提示音（不受归零标志异步清零提前截断，满 2000 ms 自动静音）
  *   5. 归零中止/急停立即静音，不误发 2 秒完成提示音；预留 PlayTone/PlaySequence 通用接口正常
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
}

static void Test_BootloaderEnterBeep(void)
{
    AppBuzzer_Init();
    s_sim_tick = 100U;
    s_delay_calls = 0U;
    s_delay_ccr4_snapshot = 0U;

    /* 即使此前正在播归零音，进 Bootloader 时也应清晰短鸣一次后彻底静音 */
    AppBuzzer_Tick(100U, 1U);
    assert(AppBuzzer_IsSounding() == 1U);

    AppBuzzer_PlayBootloaderEnterBlocking();
    assert(s_delay_calls == 1U);
    assert(s_last_delay_ms == APP_BUZZER_BOOT_MS);
    assert(s_delay_ccr4_snapshot > 0U); /* 延时期间 TIM2_CH4 正在发声 */
    assert(test_tim2.CCR4 == 0U && BspBuzzer_IsActive() == 0U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE && AppBuzzer_IsSounding() == 0U);
}

static void Test_HomingPeriodicAndDoneTone(void)
{
    AppBuzzer_Init();

    /* 空闲态持续静音 */
    for (uint32_t t = 0U; t < 500U; t += 25U)
    {
        AppBuzzer_Tick(t, 0U);
        assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);
    }

    /* t=1000 开始归零：统计 0..5500 ms 内每 2000 ms 触发的发声窗口 */
    unsigned beep_edges = 0U;
    uint8_t  prev_on = 0U;
    uint32_t edge_times[8];
    for (uint32_t t = 1000U; t <= 5300U; t += 25U)
    {
        AppBuzzer_Tick(t, 1U);
        uint8_t on = AppBuzzer_IsSounding();
        if ((on != 0U) && (prev_on == 0U))
        {
            assert(beep_edges < 8U);
            edge_times[beep_edges++] = t;
            assert(AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_HOME_TICK_FREQ_HZ);
        }
        prev_on = on;
    }
    /* t=1000, 3000, 5000 精确每 2 秒叫一下，共 3 次 */
    assert(beep_edges == 3U);
    assert(edge_times[0] == 1000U);
    assert(edge_times[1] == 3000U);
    assert(edge_times[2] == 5000U);
    /* t=5300 时单次 120 ms 短鸣已结束，处于静音间隔期 */
    assert(AppBuzzer_IsSounding() == 0U);

    /* 模拟 motionTask 在 t=5310 通知归零完成，即便下一拍 ledTask 拿到陈旧 homing=1 也不得打断 2 秒提示音 */
    AppBuzzer_NotifyHomingDone(5310U);
    AppBuzzer_Tick(5325U, 1U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_ONESHOT);
    assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_HOME_DONE_FREQ_HZ);

    /* 随后 homing_active 变为 0：2 秒提示音必须持续满 2000 ms (5325..7300 全程发声，7325 自动停音) */
    for (uint32_t t = 5350U; t < 7325U; t += 25U)
    {
        AppBuzzer_Tick(t, 0U);
        assert(AppBuzzer_IsSounding() == 1U);
        assert(AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_HOME_DONE_FREQ_HZ);
        assert(test_tim2.CCR4 > 0U);
    }
    AppBuzzer_Tick(7325U, 0U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE);
    assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);
}

static void Test_HomingAbortAndSequenceApi(void)
{
    AppBuzzer_Init();

    /* 归零开始后收到失败/急停中止：立即静音，不播 2 秒完成音 */
    AppBuzzer_Tick(10000U, 1U);
    assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_NotifyHomingStopped();
    AppBuzzer_Tick(10025U, 0U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE);
    assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);

    /* 验证基础多音符序列扩展接口（音符1 -> 休止 -> 音符2 -> 自动结束） */
    static const AppBuzzerNote_t melody[3] = {
        { 2000U, 100U },
        { 0U,     50U },
        { 3000U, 100U }
    };
    AppBuzzer_PlaySequence(melody, 3U, 20000U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_SEQUENCE);
    assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == 2000U);

    AppBuzzer_Tick(20100U, 0U);
    assert(AppBuzzer_IsSounding() == 0U && test_tim2.CCR4 == 0U);

    AppBuzzer_Tick(20150U, 0U);
    assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == 3000U);

    AppBuzzer_Tick(20250U, 0U);
    assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE && AppBuzzer_IsSounding() == 0U);
}

int main(void)
{
    Test_BspBuzzerLowLevel();
    Test_BootloaderEnterBeep();
    Test_HomingPeriodicAndDoneTone();
    Test_HomingAbortAndSequenceApi();
    puts("buzzer: PB11/TIM2_CH4 PWM driver, OTA enter beep, homing 2s tick, homing done 2s tone and sequence API passed");
    return 0;
}
