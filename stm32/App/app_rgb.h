/**
  ******************************************************************************
  * @file    app_rgb.h
  * @brief   64 颗 WS2812B 业务灯效状态机与安全警示覆盖（急停全红 / 出光警示橙）
  ******************************************************************************
  */
#ifndef APP_RGB_H
#define APP_RGB_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define APP_RGB_DEFAULT_BRIGHTNESS     90U   /* 上电默认 ~35%，兼顾 64 颗灯珠可见度与 5V 电源安全裕量 */
#define APP_RGB_ESTOP_MIN_BRIGHTNESS   160U  /* 急停全红覆盖的最低亮度下限，防止用户调暗后漏看警示 */
#define APP_RGB_LASER_MIN_BRIGHTNESS   140U  /* 激光出光警示橙覆盖的最低亮度下限 */
#define APP_RGB_JOB_MIN_BRIGHTNESS     120U  /* 打印作业稳定光效的最低亮度下限 */

typedef enum
{
    APP_RGB_MODE_OFF    = 0U,
    APP_RGB_MODE_AUTO   = 1U,
    APP_RGB_MODE_SOLID  = 2U,
    APP_RGB_MODE_BREATH = 3U
} AppRgbMode_t;

typedef enum
{
    APP_RGB_OVR_NONE  = 0U,
    APP_RGB_OVR_LASER = 1U,
    APP_RGB_OVR_ESTOP = 2U,
    APP_RGB_OVR_JOB   = 3U
} AppRgbOverride_t;

typedef enum
{
    APP_RGB_HINT_NONE         = 0U,
    APP_RGB_HINT_AIM          = 1U, /* 5% 弱光瞄准：柔和琥珀呼吸 */
    APP_RGB_HINT_PRINT_PAUSED = 2U, /* 打印暂停：黄色慢呼吸 */
    APP_RGB_HINT_PRINT_DONE   = 3U, /* 打印完成：翠绿常亮 */
    APP_RGB_HINT_PRINT_ACTIVE = 4U  /* 打印作业进行中：稳定作业状态，不随激光通断闪烁 */
} AppRgbHint_t;

typedef struct
{
    AppRgbMode_t     mode;
    AppRgbOverride_t override_state;
    uint8_t          user_r;
    uint8_t          user_g;
    uint8_t          user_b;
    uint8_t          brightness;
    uint8_t          eff_r;
    uint8_t          eff_g;
    uint8_t          eff_b;
    uint8_t          estop_latched;
} AppRgbSnapshot_t;

void AppRgb_Init(void);

/* 用户配置入口（由 USB v3 RGB= 命令调用） */
void AppRgb_SetOff(void);
void AppRgb_SetAuto(uint8_t has_bri, uint8_t brightness);
void AppRgb_SetManual(AppRgbMode_t mode, uint8_t r, uint8_t g, uint8_t b, uint8_t has_bri, uint8_t brightness);
void AppRgb_SetBrightness(uint8_t brightness);

/* 急停/失联全红覆盖锁存与解除 */
void AppRgb_SetEstopActive(uint8_t active);
void AppRgb_ClearEstop(void);
void AppRgb_SetSystemHint(AppRgbHint_t hint);
/* 整任务级打印作业锁定（作业期间保持稳定作业光效，不随瞬时激光开关闪烁） */
void AppRgb_SetJobActive(uint8_t active);
uint8_t AppRgb_IsJobActive(void);

/* 25 ms 周期驱动（在 ledTask 中调用，内部按优先级合成安全覆盖与呼吸动画） */
void AppRgb_Tick(uint32_t now_ms, uint8_t usb_connected, uint8_t motion_active, uint16_t laser_permille);

/* 查询快照与格式化名称（供 ACK/TEL 使用） */
void AppRgb_GetSnapshot(AppRgbSnapshot_t *out);
const char *AppRgb_ModeName(AppRgbMode_t mode);
const char *AppRgb_OverrideName(AppRgbOverride_t ovr);

#ifdef __cplusplus
}
#endif

#endif /* APP_RGB_H */
