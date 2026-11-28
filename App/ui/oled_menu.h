/**
  ******************************************************************************
  * @file    oled_menu.h
  * @brief   OLED 三级交互菜单管理、按键事件分发与单页非阻塞刷新引擎
  ******************************************************************************
  */

#ifndef __OLED_MENU_H
#define __OLED_MENU_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include <stdint.h>

/* 初始化菜单状态并注册紧急遥测回调 */
void OledMenu_Init(MotionUrgentTelemCb_t urgent_telem_cb);

/* 调度器周期驱动（建议 10 ms）：按键消费 + 显存重绘 + 单页非阻塞刷新 */
void OledMenu_Tick(uint32_t now);

/* 弹出临时底部提示条（传 NULL 则立即清除） */
void OledMenu_SetToast(const char *msg);

/* 标记界面需要重绘：mode=0 普通脏, 1 仅坐标脏(受节流), 2 立即同步整屏刷新 */
void OledMenu_MarkDirty(uint8_t mode);

/* 响应运动层或远程指令切页请求 */
void OledMenu_RequestMenu(UiMenu_t menu, uint8_t sub_idx, uint8_t wait_release);

/* 供 ESP 协议按编号或 NEXT 切换菜单（-1=NEXT, 0..2=指定页） */
void OledMenu_SwitchFromRemote(int8_t menu_or_next);

/* 供遥测/远程协议访问当前菜单与图形光标 */
UiMenu_t    OledMenu_GetCurMenu(void);
DemoShape_t OledMenu_GetDemoCursor(void);
void        OledMenu_SetDemoCursor(DemoShape_t shape);

#ifdef __cplusplus
}
#endif

#endif /* __OLED_MENU_H */
