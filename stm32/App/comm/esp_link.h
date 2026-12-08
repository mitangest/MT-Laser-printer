/**
  ******************************************************************************
  * @file    esp_link.h
  * @brief   ESP32 <-> STM32 (USART2) 文本协议收发引擎、指令路由与 OTA 入口
  *
  * 文本帧格式: $PAYLOAD*CS\r\n (CS 为 PAYLOAD 逐字节 XOR 异或值，2 位大写 Hex)
  * - 下行推荐: $CMD,<seq>,<OP>[=<ARGS>]*CS\r\n (兼容无 seq 及串口调试裸文本)
  * - 上行应答: $ACK,<seq>,<OP>[,<extra>]*CS\r\n / $NAK,<seq>,<OP>,<err>,<reason>*CS\r\n
  * - 上行事件: $EVT,<code_str>,<detail>*CS\r\n
  * - 上行遥测: $TEL,X=...,Y=...,...*CS\r\n (由 telemetry.c 组装并调用本模块发送)
  ******************************************************************************
  */

#ifndef __ESP_LINK_H
#define __ESP_LINK_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stddef.h>
#include <stdint.h>

typedef enum
{
    ESP_ERR_OK          = 0U,
    ESP_ERR_BAD_CS      = 1U, /* 文本帧异或校验失败 */
    ESP_ERR_UNKNOWN_CMD = 2U, /* 未识别的命令字 */
    ESP_ERR_BAD_ARG     = 3U, /* 参数缺失、格式非法或超出范围 */
    ESP_ERR_BUSY        = 4U, /* 当前运动模式互斥/繁忙 */
    ESP_ERR_REJECTED    = 5U  /* 安全联锁拒绝（如限位阻挡） */
} EspErrCode_t;

/* 初始化 ESP32 文本协议链路 */
void EspLink_Init(void);

/* 0 ms 主循环轮询：排空 USART2 Circular RX DMA 缓冲并按行/60ms超时解析指令 */
void EspLink_ProcessRx(uint32_t now);

/* 计算 NMEA 风格逐字节异或校验和 */
uint8_t EspLink_CalcXor(const char *s, size_t len);

/* 底层发送封装：自动附加 '$'、'*CS\r\n' 并异步入队 USART2 TX DMA */
uint8_t EspLink_SendFrame(const char *payload);

/* 发送命令成功/失败应答帧 */
void EspLink_SendAck(uint32_t seq, const char *cmd_name, const char *extra_kv);
void EspLink_SendNak(uint32_t seq, const char *cmd_name, EspErrCode_t err, const char *reason);

/* 发送异步事件/告警通知帧（可作为 MotionHooks_t.notify_event 回调注入） */
void EspLink_SendEvent(const char *event_code, const char *detail);

#ifdef __cplusplus
}
#endif

#endif /* __ESP_LINK_H */
