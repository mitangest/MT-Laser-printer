/**
  ******************************************************************************
  * @file    bsp_input.h
  * @brief   6 路实体按键消抖与 X/Y 机械限位开关 1ms 定时采样滤波驱动
  ******************************************************************************
  */

#ifndef __BSP_INPUT_H
#define __BSP_INPUT_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

typedef enum
{
    BSP_KEY_1 = 0,  /* PA6: 全局锁轴 / 急停松轴 */
    BSP_KEY_2 = 1,  /* PA5: 向上(-Y) / 菜单上移 */
    BSP_KEY_3 = 2,  /* PB1: 切换三级菜单 */
    BSP_KEY_4 = 3,  /* PB0: 向左(-X) / 确认启停 */
    BSP_KEY_5 = 4,  /* PA7: 向下(+Y) / 菜单下移 */
    BSP_KEY_6 = 5,  /* PC5: 向右(+X) */
    BSP_KEY_COUNT = 6
} BspKeyId_t;

typedef void (*BspKeyNotifyCb_t)(uint8_t key_num_1based);

/* 兼容原全局按键计数导出 */
extern volatile uint32_t g_key_press_cnt[BSP_KEY_COUNT];

/* 初始化按键、限位初始电平并启动 TIM6 1ms 周期中断 */
void BspInput_Init(void);
void BspInput_StartTimer(void);

/* 注册有效按键按下时的即时通知回调（在 TIM6 ISR 中调用，仅做置标志） */
void BspInput_SetKeyNotifyCallback(BspKeyNotifyCb_t cb);

/* 读取按键实时稳定按下状态 (1=按下, 0=松开) */
uint8_t BspInput_IsKeyPressed(BspKeyId_t key);

/* 读取并清除指定按键的按下边沿事件 (1=有事件, 0=无事件) */
uint8_t BspInput_ConsumeKeyEvent(BspKeyId_t key);

/* 获取 6 路按键位掩码 (bit0=KEY1 .. bit5=KEY6) 与最近按键序列号 */
uint8_t  BspInput_GetKeyMask(void);
uint8_t  BspInput_GetLastKeyNum(void);
uint32_t BspInput_GetKeySeq(void);

/* 查询 X / Y 限位开关滤波后的触发状态 (1=撞到或断线保护, 0=正常) */
uint8_t BspInput_IsLimitXTriggered(void);
uint8_t BspInput_IsLimitYTriggered(void);

#ifdef __cplusplus
}
#endif

#endif /* __BSP_INPUT_H */
