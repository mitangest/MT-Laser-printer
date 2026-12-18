/* USB CDC host protocol v3: @3,<payload>*CRC16\r\n. See docs/usb_host_protocol.md. */
#ifndef __HOST_LINK_H
#define __HOST_LINK_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stddef.h>
#include <stdint.h>

typedef enum
{
    HOST_ERR_OK          = 0U,
    HOST_ERR_BAD_CS      = 1U, /* CRC16 或帧格式错误 */
    HOST_ERR_UNKNOWN_CMD = 2U, /* 未识别的命令字 */
    HOST_ERR_BAD_ARG     = 3U, /* 参数缺失、格式非法或超出范围 */
    HOST_ERR_BUSY        = 4U, /* 当前运动模式互斥/繁忙 */
    HOST_ERR_REJECTED    = 5U  /* 安全联锁拒绝（如限位阻挡） */
} HostErrCode_t;

/* 初始化 USB 主机会话，默认等待 HELLO。 */
void HostLink_Init(void);

/* 主循环接收解析、断连与 1000ms 心跳超时守护。 */
void HostLink_ProcessRx(uint32_t now);

/* 查询当前 USB 主机会话是否已握手就绪（供状态灯自动联动使用）。 */
uint8_t HostLink_IsSessionReady(void);

/* 查询或清理当前上位机打印任务级会话（用于整任务单次开始/结束蜂鸣与全程作业灯效）。 */
uint8_t HostLink_IsJobSessionActive(void);
void    HostLink_ClearJobSession(void);

/* 添加协议版本与 CRC16，整帧非阻塞入队 USB IN。 */
uint8_t HostLink_SendFrame(const char *payload);

/* 发送命令成功/失败应答帧 */
void HostLink_SendAck(uint32_t seq, const char *cmd_name, const char *extra_kv);
void HostLink_SendNak(uint32_t seq, const char *cmd_name, HostErrCode_t err, const char *reason);

/* 发送异步事件/告警通知帧（可作为 MotionHooks_t.notify_event 回调注入） */
void HostLink_SendEvent(const char *event_code, const char *detail);

#ifdef __cplusplus
}
#endif

#endif /* __HOST_LINK_H */
