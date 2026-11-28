/**
  ******************************************************************************
  * @file    scheduler.c
  * @brief   非阻塞协作式时间片任务调度器实现
  ******************************************************************************
  */

#include "scheduler.h"
#include "app_config.h"
#include "main.h"
#include <string.h>

static SchedTask_t s_tasks[SCHED_MAX_TASKS];
static uint8_t     s_task_count  = 0U;
static uint32_t    s_max_loop_us = 0U;
static uint32_t    s_cycles_per_us = 168UL;

static void EnsureDwtCounterEnabled(void)
{
    CoreDebug->DEMCR |= CoreDebug_DEMCR_TRCENA_Msk;
    if ((DWT->CTRL & DWT_CTRL_CYCCNTENA_Msk) == 0UL)
    {
        DWT->CTRL |= DWT_CTRL_CYCCNTENA_Msk;
    }

    uint32_t hz = SystemCoreClock;
    if (hz < 1000000UL)
    {
        hz = 168000000UL;
    }
    s_cycles_per_us = hz / 1000000UL;
    if (s_cycles_per_us == 0UL)
    {
        s_cycles_per_us = 1UL;
    }
}

void Scheduler_Init(void)
{
    memset(s_tasks, 0, sizeof(s_tasks));
    s_task_count  = 0U;
    s_max_loop_us = 0U;
    EnsureDwtCounterEnabled();
}

int8_t Scheduler_Register(const char *name, SchedTaskFn_t fn, uint32_t period_ms)
{
    if ((fn == NULL) || (s_task_count >= SCHED_MAX_TASKS))
    {
        return -1;
    }

    uint8_t idx = s_task_count++;
    s_tasks[idx].name         = (name != NULL) ? name : "unnamed";
    s_tasks[idx].fn           = fn;
    s_tasks[idx].period_ms    = period_ms;
    s_tasks[idx].last_run_ms  = HAL_GetTick();
    s_tasks[idx].run_count    = 0UL;
    s_tasks[idx].last_exec_us = 0UL;
    s_tasks[idx].max_exec_us  = 0UL;
    s_tasks[idx].enabled      = 1U;
    return (int8_t)idx;
}

void Scheduler_SetEnabled(int8_t task_id, uint8_t enabled)
{
    if ((task_id >= 0) && ((uint8_t)task_id < s_task_count))
    {
        s_tasks[task_id].enabled = (enabled != 0U) ? 1U : 0U;
    }
}

void Scheduler_RunOnce(void)
{
    uint32_t loop_start_cyc = DWT->CYCCNT;

    for (uint8_t i = 0U; i < s_task_count; i++)
    {
        SchedTask_t *t = &s_tasks[i];
        if ((t->enabled == 0U) || (t->fn == NULL))
        {
            continue;
        }

        uint32_t now = HAL_GetTick();
        if ((t->period_ms == 0UL) || ((uint32_t)(now - t->last_run_ms) >= t->period_ms))
        {
            t->last_run_ms = now;

            uint32_t t0 = DWT->CYCCNT;
            t->fn(now);
            uint32_t dt_us = (uint32_t)(DWT->CYCCNT - t0) / s_cycles_per_us;

            t->last_exec_us = dt_us;
            if (dt_us > t->max_exec_us)
            {
                t->max_exec_us = dt_us;
            }
            t->run_count++;
        }
    }

    uint32_t loop_us = (uint32_t)(DWT->CYCCNT - loop_start_cyc) / s_cycles_per_us;
    if (loop_us > s_max_loop_us)
    {
        s_max_loop_us = loop_us;
    }
}

uint8_t Scheduler_GetTaskCount(void)
{
    return s_task_count;
}

const SchedTask_t *Scheduler_GetTaskInfo(uint8_t idx)
{
    if (idx >= s_task_count)
    {
        return NULL;
    }
    return &s_tasks[idx];
}

uint32_t Scheduler_GetMaxLoopUs(void)
{
    return s_max_loop_us;
}

void Scheduler_ResetStats(void)
{
    s_max_loop_us = 0U;
    for (uint8_t i = 0U; i < s_task_count; i++)
    {
        s_tasks[i].max_exec_us = 0UL;
        s_tasks[i].run_count   = 0UL;
    }
}
