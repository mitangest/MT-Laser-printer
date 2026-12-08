/**
  ******************************************************************************
  * @file    app_main.h
  * @brief   应用顶层装配入口（初始化分层模块 + 注册调度器任务 + 主循环推进）
  ******************************************************************************
  */

#ifndef __APP_MAIN_H
#define __APP_MAIN_H

#ifdef __cplusplus
extern "C" {
#endif

/* 系统业务层总初始化（BSP -> Components -> Motion/Comm/UI -> Scheduler） */
void App_Init(void);

/* 主循环调度入口（非阻塞协作式推进所有已注册任务） */
void App_Loop(void);

#ifdef __cplusplus
}
#endif

#endif /* __APP_MAIN_H */
