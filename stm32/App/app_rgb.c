/**
  ******************************************************************************
  * @file    app_rgb.c
  * @brief   64 颗 WS2812B 业务灯效状态机与安全警示覆盖实现
  ******************************************************************************
  */

#include "app_rgb.h"
#include "bsp_ws2812.h"
#include <stddef.h>

/* 32 步半周期余弦呼吸权重（0..255），对称展开为 64 步平滑呼吸曲线，无浮点开销 */
static const uint8_t s_breath_lut[32] = {
      0U,   2U,   6U,  13U,  22U,  34U,  48U,  64U,
     81U, 100U, 119U, 138U, 157U, 175U, 192U, 208U,
    222U, 234U, 243U, 249U, 253U, 255U, 255U, 252U,
    247U, 239U, 229U, 217U, 202U, 186U, 169U, 150U
};

static volatile AppRgbMode_t     s_mode          = APP_RGB_MODE_AUTO;
static volatile uint8_t          s_user_r        = 30U;
static volatile uint8_t          s_user_g        = 158U;
static volatile uint8_t          s_user_b        = 110U;
static volatile uint8_t          s_brightness    = APP_RGB_DEFAULT_BRIGHTNESS;
static volatile uint8_t          s_estop_latched = 0U;
static volatile uint8_t          s_job_active    = 0U;
static volatile AppRgbHint_t     s_sys_hint      = APP_RGB_HINT_NONE;

static volatile AppRgbOverride_t s_cur_override  = APP_RGB_OVR_NONE;
static volatile uint8_t          s_eff_r         = 0U;
static volatile uint8_t          s_eff_g         = 0U;
static volatile uint8_t          s_eff_b         = 0U;

static uint8_t s_has_rendered  = 0U;
static uint8_t s_last_out_r    = 0U;
static uint8_t s_last_out_g    = 0U;
static uint8_t s_last_out_b    = 0U;
static uint8_t s_last_out_bri  = 0U;
static uint8_t s_dirty         = 1U;

static uint8_t EvalBreathScale(uint32_t now_ms, uint32_t period_ms, uint8_t min_pct)
{
    if (period_ms == 0U)
    {
        return 255U;
    }
    uint32_t phase = (now_ms % period_ms) * 64U / period_ms;
    uint32_t idx   = (phase < 32U) ? phase : (63U - phase);
    uint32_t wave  = s_breath_lut[idx]; /* 0..255 */
    uint32_t floor_val = ((uint32_t)min_pct * 255U) / 100U;
    return (uint8_t)(floor_val + ((255U - floor_val) * wave) / 255U);
}

static uint8_t ScaleByte(uint8_t base, uint8_t scale)
{
    return (uint8_t)(((uint16_t)base * (uint16_t)scale + 127U) / 255U);
}

static void RefreshEffectivePreview(uint8_t usb_connected, uint8_t motion_active, uint16_t laser_permille)
{
    uint8_t in_job = ((s_job_active != 0U) ||
                      (s_sys_hint == APP_RGB_HINT_PRINT_ACTIVE) ||
                      (s_sys_hint == APP_RGB_HINT_PRINT_PAUSED)) ? 1U : 0U;

    if (s_estop_latched != 0U)
    {
        s_cur_override = APP_RGB_OVR_ESTOP;
        s_eff_r = 255U;
        s_eff_g = 0U;
        s_eff_b = 0U;
    }
    else if (in_job != 0U)
    {
        /* 打印作业期间全程保持稳定作业状态光效，不随激光瞬时通断来回闪变 */
        s_cur_override = APP_RGB_OVR_JOB;
        if (s_sys_hint == APP_RGB_HINT_PRINT_PAUSED)
        {
            s_eff_r = 245U;
            s_eff_g = 158U;
            s_eff_b = 11U;
        }
        else
        {
            s_eff_r = 255U;
            s_eff_g = 110U;
            s_eff_b = 16U;
        }
    }
    else if (laser_permille > 0U)
    {
        s_cur_override = APP_RGB_OVR_LASER;
        if ((s_sys_hint == APP_RGB_HINT_AIM) && (laser_permille <= 50U))
        {
            s_eff_r = 255U;
            s_eff_g = 165U;
            s_eff_b = 24U;
        }
        else
        {
            s_eff_r = 255U;
            s_eff_g = 72U;
            s_eff_b = 0U;
        }
    }
    else
    {
        s_cur_override = APP_RGB_OVR_NONE;
        switch (s_mode)
        {
            case APP_RGB_MODE_OFF:
                s_eff_r = 0U;
                s_eff_g = 0U;
                s_eff_b = 0U;
                break;
            case APP_RGB_MODE_AUTO:
                if (s_sys_hint == APP_RGB_HINT_PRINT_PAUSED)
                {
                    s_eff_r = 245U;
                    s_eff_g = 158U;
                    s_eff_b = 11U;
                }
                else if (s_sys_hint == APP_RGB_HINT_PRINT_DONE)
                {
                    s_eff_r = 16U;
                    s_eff_g = 185U;
                    s_eff_b = 129U;
                }
                else if (motion_active != 0U)
                {
                    s_eff_r = 37U;
                    s_eff_g = 99U;
                    s_eff_b = 235U;
                }
                else if (usb_connected != 0U)
                {
                    s_eff_r = 30U;
                    s_eff_g = 158U;
                    s_eff_b = 110U;
                }
                else
                {
                    s_eff_r = 20U;
                    s_eff_g = 140U;
                    s_eff_b = 130U;
                }
                break;
            case APP_RGB_MODE_SOLID:
            case APP_RGB_MODE_BREATH:
            default:
                s_eff_r = s_user_r;
                s_eff_g = s_user_g;
                s_eff_b = s_user_b;
                break;
        }
    }
}

void AppRgb_Init(void)
{
    s_mode          = APP_RGB_MODE_AUTO;
    s_user_r        = 30U;
    s_user_g        = 158U;
    s_user_b        = 110U;
    s_brightness    = APP_RGB_DEFAULT_BRIGHTNESS;
    s_estop_latched = 0U;
    s_job_active    = 0U;
    s_sys_hint      = APP_RGB_HINT_NONE;
    s_cur_override  = APP_RGB_OVR_NONE;
    s_eff_r         = 20U;
    s_eff_g         = 140U;
    s_eff_b         = 130U;
    s_has_rendered  = 0U;
    s_dirty         = 1U;
}

void AppRgb_SetOff(void)
{
    s_estop_latched = 0U;
    s_mode          = APP_RGB_MODE_OFF;
    s_cur_override  = APP_RGB_OVR_NONE;
    s_eff_r         = 0U;
    s_eff_g         = 0U;
    s_eff_b         = 0U;
    s_dirty         = 1U;
}

void AppRgb_SetAuto(uint8_t has_bri, uint8_t brightness)
{
    s_estop_latched = 0U;
    s_mode          = APP_RGB_MODE_AUTO;
    if (has_bri != 0U)
    {
        s_brightness = brightness;
    }
    if (s_cur_override == APP_RGB_OVR_ESTOP)
    {
        s_cur_override = APP_RGB_OVR_NONE;
    }
    if (s_cur_override == APP_RGB_OVR_NONE)
    {
        s_eff_r = 30U;
        s_eff_g = 158U;
        s_eff_b = 110U;
    }
    s_dirty = 1U;
}

void AppRgb_SetManual(AppRgbMode_t mode, uint8_t r, uint8_t g, uint8_t b, uint8_t has_bri, uint8_t brightness)
{
    s_estop_latched = 0U;
    s_mode          = (mode == APP_RGB_MODE_BREATH) ? APP_RGB_MODE_BREATH : APP_RGB_MODE_SOLID;
    s_user_r        = r;
    s_user_g        = g;
    s_user_b        = b;
    if (has_bri != 0U)
    {
        s_brightness = brightness;
    }
    if (s_cur_override == APP_RGB_OVR_ESTOP)
    {
        s_cur_override = APP_RGB_OVR_NONE;
    }
    if (s_cur_override == APP_RGB_OVR_NONE)
    {
        s_eff_r = r;
        s_eff_g = g;
        s_eff_b = b;
    }
    s_dirty = 1U;
}

void AppRgb_SetBrightness(uint8_t brightness)
{
    s_brightness = brightness;
    s_dirty      = 1U;
}

void AppRgb_SetEstopActive(uint8_t active)
{
    uint8_t next = (active != 0U) ? 1U : 0U;
    if (s_estop_latched != next)
    {
        s_estop_latched = next;
        if (next != 0U)
        {
            s_cur_override = APP_RGB_OVR_ESTOP;
            s_eff_r        = 255U;
            s_eff_g        = 0U;
            s_eff_b        = 0U;
        }
        else if (s_cur_override == APP_RGB_OVR_ESTOP)
        {
            s_cur_override = APP_RGB_OVR_NONE;
            RefreshEffectivePreview(1U, 0U, 0U);
        }
        s_dirty = 1U;
    }
}

void AppRgb_ClearEstop(void)
{
    AppRgb_SetEstopActive(0U);
}

void AppRgb_SetSystemHint(AppRgbHint_t hint)
{
    if (s_sys_hint != hint)
    {
        s_sys_hint = hint;
        s_dirty    = 1U;
    }
}

void AppRgb_SetJobActive(uint8_t active)
{
    uint8_t next = (active != 0U) ? 1U : 0U;
    if (s_job_active != next)
    {
        s_job_active = next;
        if (s_estop_latched == 0U)
        {
            RefreshEffectivePreview(1U, next, 0U);
        }
        s_dirty = 1U;
    }
}

uint8_t AppRgb_IsJobActive(void)
{
    return s_job_active;
}

void AppRgb_Tick(uint32_t now_ms, uint8_t usb_connected, uint8_t motion_active, uint16_t laser_permille)
{
    if (BspWs2812_IsReady() == 0U)
    {
        return;
    }

    RefreshEffectivePreview(usb_connected, motion_active, laser_permille);

    uint8_t out_r   = s_eff_r;
    uint8_t out_g   = s_eff_g;
    uint8_t out_b   = s_eff_b;
    uint8_t out_bri = s_brightness;

    if (s_cur_override == APP_RGB_OVR_ESTOP)
    {
        /* 急停最高优先级：64 颗灯珠全红急促呼吸警示，保底亮度确保任何设置下醒目可见 */
        uint8_t peak = (s_brightness > APP_RGB_ESTOP_MIN_BRIGHTNESS) ? s_brightness : APP_RGB_ESTOP_MIN_BRIGHTNESS;
        out_bri = ScaleByte(peak, EvalBreathScale(now_ms, 900U, 45U));
    }
    else if (s_cur_override == APP_RGB_OVR_JOB)
    {
        /* 打印作业稳定光效：全程维持统一作业暖橙/暂停琥珀缓呼吸，不随激光像素调制跳色闪烁 */
        uint8_t  peak   = (s_brightness > APP_RGB_JOB_MIN_BRIGHTNESS) ? s_brightness : APP_RGB_JOB_MIN_BRIGHTNESS;
        uint32_t period = (s_sys_hint == APP_RGB_HINT_PRINT_PAUSED) ? 2200U : 2400U;
        uint8_t  floor  = (s_sys_hint == APP_RGB_HINT_PRINT_PAUSED) ? 35U : 45U;
        out_bri = ScaleByte(peak, EvalBreathScale(now_ms, period, floor));
    }
    else if (s_cur_override == APP_RGB_OVR_LASER)
    {
        /* 激光出光安全覆盖：警示橙呼吸，防止手动绿灯造成误判 */
        uint8_t peak = (s_brightness > APP_RGB_LASER_MIN_BRIGHTNESS) ? s_brightness : APP_RGB_LASER_MIN_BRIGHTNESS;
        out_bri = ScaleByte(peak, EvalBreathScale(now_ms, 1500U, 30U));
    }
    else if (s_mode == APP_RGB_MODE_OFF)
    {
        out_r   = 0U;
        out_g   = 0U;
        out_b   = 0U;
        out_bri = 0U;
    }
    else if (s_mode == APP_RGB_MODE_BREATH)
    {
        out_bri = ScaleByte(s_brightness, EvalBreathScale(now_ms, 2600U, 18U));
    }
    else if ((s_mode == APP_RGB_MODE_AUTO) && (s_sys_hint == APP_RGB_HINT_PRINT_PAUSED))
    {
        /* 打印暂停时以琥珀黄慢呼吸提示等待续打或处理 */
        out_bri = ScaleByte(s_brightness, EvalBreathScale(now_ms, 2200U, 25U));
    }
    else if ((s_mode == APP_RGB_MODE_AUTO) && (usb_connected == 0U) && (motion_active == 0U))
    {
        /* USB 尚未握手时以柔和青绿慢呼吸提示 App 存活 */
        out_bri = ScaleByte(s_brightness, EvalBreathScale(now_ms, 3000U, 28U));
    }

    if ((s_has_rendered != 0U) && (s_dirty == 0U) &&
        (out_r == s_last_out_r) && (out_g == s_last_out_g) &&
        (out_b == s_last_out_b) && (out_bri == s_last_out_bri))
    {
        return;
    }

    if (BspWs2812_IsBusy() != 0U)
    {
        /* 上一帧 DMA (2.2 ms) 尚在发送，保持 dirty 留待下一拍补刷 */
        return;
    }

    (void)BspWs2812_SetAll(out_r, out_g, out_b);
    BspWs2812_SetBrightness(out_bri);
    if (BspWs2812_Show() == HAL_OK)
    {
        s_last_out_r   = out_r;
        s_last_out_g   = out_g;
        s_last_out_b   = out_b;
        s_last_out_bri = out_bri;
        s_has_rendered = 1U;
        s_dirty        = 0U;
    }
}

void AppRgb_GetSnapshot(AppRgbSnapshot_t *out)
{
    if (out == NULL)
    {
        return;
    }
    out->mode           = s_mode;
    out->override_state = s_cur_override;
    out->user_r         = s_user_r;
    out->user_g         = s_user_g;
    out->user_b         = s_user_b;
    out->brightness     = s_brightness;
    out->eff_r          = s_eff_r;
    out->eff_g          = s_eff_g;
    out->eff_b          = s_eff_b;
    out->estop_latched  = s_estop_latched;
}

const char *AppRgb_ModeName(AppRgbMode_t mode)
{
    switch (mode)
    {
        case APP_RGB_MODE_OFF:    return "OFF";
        case APP_RGB_MODE_AUTO:   return "AUTO";
        case APP_RGB_MODE_SOLID:  return "SOLID";
        case APP_RGB_MODE_BREATH: return "BREATH";
        default:                  return "AUTO";
    }
}

const char *AppRgb_OverrideName(AppRgbOverride_t ovr)
{
    switch (ovr)
    {
        case APP_RGB_OVR_ESTOP: return "ESTOP";
        case APP_RGB_OVR_JOB:   return "JOB";
        case APP_RGB_OVR_LASER: return "LASER";
        case APP_RGB_OVR_NONE:
        default:                return "NONE";
    }
}
