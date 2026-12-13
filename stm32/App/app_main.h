/**
  ******************************************************************************
  * @file    app_main.h
  * @brief   应用顶层装配入口（硬件初始化、FreeRTOS 同步初始化与多任务体）
  ******************************************************************************
  */

#ifndef __APP_MAIN_H
#define __APP_MAIN_H

#ifdef __cplusplus
extern "C" {
#endif

/* 调度器启动前业务层初始化（BSP -> Components -> Comm/Telemetry/Motion） */
void App_Init(void);

/* FreeRTOS 互斥量等内核对象初始化（由 MX_FREERTOS_Init 调用） */
void App_RtosInit(void);

/* FreeRTOS 四大应用任务入口（由 Core/Src/freertos.c 生成任务调用） */
void App_TaskComm(void);       /* USB/电机串口收发、主机命令路由与链路守护 (1 ms) */
void App_TaskMotion(void);     /* 1 ms 安全守护 + 10 ms 运动插补 + 500 ms 保活重试 */
void App_TaskTelemetry(void);  /* 25 ms 节流遥测上报 */
void App_TaskLed(void);        /* 0.5 Hz 运行状态指示灯闪烁（PB10 高电平亮） */

/* 兼容保留：osKernelStart() 正常不会返回 */
void App_Loop(void);

#ifdef __cplusplus
}
#endif

#endif /* __APP_MAIN_H */
