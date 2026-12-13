/**
  ******************************************************************************
  * @file    app_os.h
  * @brief   FreeRTOS 跨任务同步抽象层（宿主机单元测试自动退化为无锁空操作）
  *
  * 严格锁顺序（防死锁）：Telemetry -> Motion -> HostTx
  *   - Motion 模块仅持有 Motion 锁，事件回调可按序获取 HostTx 锁
  *   - Telemetry 先释放 Motion 快照锁，再持有 Telemetry 锁并按序获取 HostTx 锁
  *   - HostLink TX 仅持有 HostTx 锁，永不反向获取 Motion/Telemetry 锁
  ******************************************************************************
  */

#ifndef __APP_OS_H
#define __APP_OS_H

#ifdef __cplusplus
extern "C" {
#endif

#if defined(APP_USE_FREERTOS)

void AppOs_Init(void);
void AppOs_LockMotion(void);
void AppOs_UnlockMotion(void);
void AppOs_LockHostTx(void);
void AppOs_UnlockHostTx(void);
void AppOs_LockTelemetry(void);
void AppOs_UnlockTelemetry(void);

/* 进入 Bootloader 前冻结其余任务并关闭预留负载输出（激光/风扇） */
void AppOs_EnterOtaResetLockdown(void);

#else

static inline void AppOs_Init(void) {}
static inline void AppOs_LockMotion(void) {}
static inline void AppOs_UnlockMotion(void) {}
static inline void AppOs_LockHostTx(void) {}
static inline void AppOs_UnlockHostTx(void) {}
static inline void AppOs_LockTelemetry(void) {}
static inline void AppOs_UnlockTelemetry(void) {}
static inline void AppOs_EnterOtaResetLockdown(void) {}

#endif

#ifdef __cplusplus
}
#endif

#endif /* __APP_OS_H */
