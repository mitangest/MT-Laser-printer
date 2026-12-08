/**
  ******************************************************************************
  * @file    scheduler.h
  * @brief   非阻塞协作式时间片任务调度器（内置 DWT 微秒级耗时统计）
  ******************************************************************************
  */

#ifndef __SCHEDULER_H
#define __SCHEDULER_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

typedef void (*SchedTaskFn_t)(uint32_t now_ms);

typedef struct
{
    const char   *name;
    SchedTaskFn_t fn;
    uint32_t      period_ms;    /* 0 = 每次主循环立即执行（适合串口排空等实时轮询） */
    uint32_t      last_run_ms;
    uint32_t      run_count;
    uint32_t      last_exec_us;
    uint32_t      max_exec_us;
    uint8_t       enabled;
} SchedTask_t;

/* 初始化调度器并确保 DWT 周期计数器使能（用于微秒级耗时监测） */
void Scheduler_Init(void);

/* 注册任务，返回任务句柄 ID（失败返回 -1） */
int8_t Scheduler_Register(const char *name, SchedTaskFn_t fn, uint32_t period_ms);

/* 启用或暂停指定任务 */
void Scheduler_SetEnabled(int8_t task_id, uint8_t enabled);

/* 调度器单次推进（在 main while(1) 中高频调用） */
void Scheduler_RunOnce(void);

/* 性能观测只读接口 */
uint8_t            Scheduler_GetTaskCount(void);
const SchedTask_t *Scheduler_GetTaskInfo(uint8_t idx);
uint32_t           Scheduler_GetMaxLoopUs(void);
void               Scheduler_ResetStats(void);

#ifdef __cplusplus
}
#endif

#endif /* __SCHEDULER_H */
