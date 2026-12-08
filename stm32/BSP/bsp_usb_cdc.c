/**
  ******************************************************************************
  * @file    bsp_usb_cdc.c
  * @brief   App 侧 USB_OTG_FS CDC 虚拟串口无阻塞环形缓冲、Linux LineCoding 与防堵死实现
  ******************************************************************************
  */

#include "bsp_usb_cdc.h"
#include "stm32f4xx_hal.h"
#include "usb_device.h"
#include "usb_phy_util.h"
#include "usbd_cdc.h"
#include "usbd_cdc_if.h"
#include <string.h>

#define USB_RX_RING_SIZE        2048U
#define USB_RX_RING_MASK        (USB_RX_RING_SIZE - 1U)
#define USB_TX_RING_SIZE        2048U
#define USB_TX_RING_MASK        (USB_TX_RING_SIZE - 1U)
#define USB_TX_CHUNK_MAX        256U
#define USB_TX_STALL_TIMEOUT_MS 80U

extern USBD_HandleTypeDef hUsbDeviceFS;

static uint8_t           s_rx_ring[USB_RX_RING_SIZE];
static volatile uint16_t s_rx_head = 0U;
static volatile uint16_t s_rx_tail = 0U;

static uint8_t           s_tx_ring[USB_TX_RING_SIZE];
static volatile uint16_t s_tx_head = 0U;
static volatile uint16_t s_tx_tail = 0U;
static uint8_t           s_tx_work[USB_TX_CHUNK_MAX];
static volatile uint8_t  s_tx_busy       = 0U;
static volatile uint32_t s_tx_start_tick = 0U;
static volatile uint8_t  s_tx_stalled    = 0U;

/* 默认 Line Coding: 115200 bps, 1 stop bit, no parity, 8 data bits */
static uint8_t           s_line_coding[7] = { 0x00U, 0xC2U, 0x01U, 0x00U, 0x00U, 0x00U, 0x08U };
static volatile uint8_t  s_dtr_active       = 0U;
static volatile uint8_t  s_rx_seen          = 0U;
static volatile uint8_t  s_prev_host_active = 0U;
static volatile uint8_t  s_connect_evt      = 0U;
static volatile uint8_t  s_disconnect_evt   = 0U;
static BspUsbCdcDiag_t   s_diag;
static volatile uint8_t s_rx_fault;

static inline uint16_t TxRingUsed(void)
{
    return (uint16_t)((s_tx_head - s_tx_tail) & USB_TX_RING_MASK);
}

static inline uint16_t TxRingFree(void)
{
    return (uint16_t)((USB_TX_RING_SIZE - 1U) - TxRingUsed());
}

static void ResetTxQueue(void)
{
    uint32_t primask = __get_PRIMASK();
    __disable_irq();
    s_tx_head    = 0U;
    s_tx_tail    = 0U;
    /* Preserve the in-flight buffer until the USB driver completes it. */
    __set_PRIMASK(primask);
}

static void TryKickTxLocked(void)
{
    if ((s_tx_busy != 0U) || (hUsbDeviceFS.dev_state != USBD_STATE_CONFIGURED))
    {
        return;
    }

    USBD_CDC_HandleTypeDef *hcdc = (USBD_CDC_HandleTypeDef *)hUsbDeviceFS.pClassData;
    if ((hcdc == NULL) || (hcdc->TxState != 0U))
    {
        return;
    }

    uint16_t avail = TxRingUsed();
    if (avail == 0U)
    {
        return;
    }

    uint16_t chunk = (avail > USB_TX_CHUNK_MAX) ? USB_TX_CHUNK_MAX : avail;
    uint16_t tail = s_tx_tail;
    for (uint16_t i = 0U; i < chunk; i++) {
        s_tx_work[i] = s_tx_ring[tail];
        tail = (uint16_t)((tail + 1U) & USB_TX_RING_MASK);
    }
    s_tx_busy = 1U;
    s_tx_start_tick = HAL_GetTick();
    if (CDC_Transmit_FS(s_tx_work, chunk) == USBD_OK) {
        s_tx_tail = tail;
        s_diag.tx_bytes += chunk;
    } else {
        s_tx_busy = 0U; /* Keep queued bytes intact for the next attempt. */
    }

}

void BspUsbCdc_Init(void)
{
    memset(&s_diag, 0, sizeof(s_diag));
    s_rx_head          = 0U;
    s_rx_tail          = 0U;
    s_tx_head          = 0U;
    s_tx_tail          = 0U;
    s_tx_busy          = 0U;
    s_tx_stalled       = 0U;
    s_dtr_active       = 0U;
    s_rx_seen          = 0U;
    s_prev_host_active = 0U;
    s_connect_evt      = 0U;
    s_disconnect_evt   = 0U;
}

uint8_t BspUsbCdc_IsConfigured(void)
{
    return ((hUsbDeviceFS.dev_state == USBD_STATE_CONFIGURED) &&
            (hUsbDeviceFS.pClassData != NULL)) ? 1U : 0U;
}

uint8_t BspUsbCdc_IsHostReady(void)
{
    if (BspUsbCdc_IsConfigured() == 0U)
    {
        return 0U;
    }
    return s_dtr_active;
}

uint8_t BspUsbCdc_IsTxReady(void)
{
    if ((BspUsbCdc_IsHostReady() == 0U) || (s_tx_stalled != 0U))
    {
        return 0U;
    }
    return (TxRingFree() >= 1024U) ? 1U : 0U; /* Reserve room for ACK/EVT. */
}

uint8_t BspUsbCdc_ConsumeConnectEvent(void)
{
    uint32_t mask = __get_PRIMASK(); __disable_irq();
    uint8_t evt = s_connect_evt; s_connect_evt = 0U;
    __set_PRIMASK(mask); return evt;
}

uint8_t BspUsbCdc_ConsumeDisconnectEvent(void)
{
    uint32_t mask = __get_PRIMASK(); __disable_irq();
    uint8_t evt = s_disconnect_evt; s_disconnect_evt = 0U;
    __set_PRIMASK(mask); return evt;
}

void BspUsbCdc_Poll(uint32_t now)
{
    uint8_t active = BspUsbCdc_IsHostReady();
    if ((s_prev_host_active == 0U) && (active != 0U))
    {
        s_connect_evt = 1U;
    }
    else if ((s_prev_host_active != 0U) && (active == 0U))
    {
        s_disconnect_evt = 1U;
        s_diag.disconnect_cnt++;
        s_rx_tail = s_rx_head;
        ResetTxQueue();
    }
    s_prev_host_active = active;

    if (BspUsbCdc_IsConfigured() == 0U)
    {
        s_dtr_active = 0U;
        s_rx_seen    = 0U;
        ResetTxQueue();
        return;
    }

    if ((s_tx_busy != 0U) && ((int32_t)(now - s_tx_start_tick) >= (int32_t)USB_TX_STALL_TIMEOUT_MS))
    {
        /* 主机尚未打开端口取走 IN 包：标记堵死避免阻塞主循环，一旦主机取走即在 TxCplt 恢复 */
        if (s_tx_stalled == 0U)
        {
            s_tx_stalled = 1U;
            s_diag.tx_stall_cnt++;
        }
        return; /* Do not truncate queued frames when the host pauses reads. */
    }

    if ((s_tx_busy == 0U) && (TxRingUsed() > 0U))
    {
        uint32_t primask = __get_PRIMASK();
        __disable_irq();
        TryKickTxLocked();
        __set_PRIMASK(primask);
    }
}

uint8_t BspUsbCdc_ReadByte(uint8_t *out_byte)
{
    uint32_t mask = __get_PRIMASK();
    __disable_irq();
    if ((out_byte == NULL) || (s_rx_head == s_rx_tail))
    {
        __set_PRIMASK(mask);
        return 0U;
    }
    *out_byte = s_rx_ring[s_rx_tail];
    s_rx_tail = (uint16_t)((s_rx_tail + 1U) & USB_RX_RING_MASK);
    __set_PRIMASK(mask);
    return 1U;
}

uint8_t BspUsbCdc_SendAsync(const uint8_t *data, uint16_t len)
{
    if ((data == NULL) || (len == 0U))
    {
        return 0U;
    }
    if ((BspUsbCdc_IsHostReady() == 0U) || (s_tx_stalled != 0U))
    {
        return 0U;
    }

    uint8_t ok = 0U;
    uint32_t primask = __get_PRIMASK();
    __disable_irq();
    if (TxRingFree() >= len)
    {
        for (uint16_t i = 0U; i < len; i++)
        {
            s_tx_ring[s_tx_head] = data[i];
            s_tx_head            = (uint16_t)((s_tx_head + 1U) & USB_TX_RING_MASK);
        }
        ok = 1U;
        TryKickTxLocked();
    }
    else
    {
        s_diag.tx_drop_frames++;
    }
    __set_PRIMASK(primask);
    return ok;
}

uint8_t BspUsbCdc_FlushTx(uint32_t timeout_ms)
{
    if ((BspUsbCdc_IsHostReady() == 0U) || (s_tx_stalled != 0U))
    {
        return 0U;
    }

    uint32_t start = HAL_GetTick();
    while ((s_tx_busy != 0U) || (TxRingUsed() > 0U))
    {
        if (BspUsbCdc_IsConfigured() == 0U)
        {
            return 0U;
        }
        if ((HAL_GetTick() - start) >= timeout_ms)
        {
            return 0U;
        }
        if (s_tx_busy == 0U)
        {
            uint32_t primask = __get_PRIMASK();
            __disable_irq();
            TryKickTxLocked();
            __set_PRIMASK(primask);
        }
    }
    return 1U;
}

void BspUsbCdc_DeInitForReset(uint32_t disconnect_ms)
{
    (void)USBD_Stop(&hUsbDeviceFS);
    (void)USBD_DeInit(&hUsbDeviceFS);

    HAL_NVIC_DisableIRQ(OTG_FS_IRQn);
    __HAL_RCC_USB_OTG_FS_FORCE_RESET();
    __HAL_RCC_USB_OTG_FS_RELEASE_RESET();
    __HAL_RCC_USB_OTG_FS_CLK_DISABLE();

    ResetTxQueue();
    s_dtr_active = 0U;
    s_rx_seen    = 0U;

    /* 即使 PCB 焊了外置 R6(1.5kΩ) 也能强行拉低 D+，触发 RDK X5 立即干净断连 */
    UsbPhy_ForceDisconnectPulse(disconnect_ms);
}

/* ======================== usbd_cdc_if.c 中断回调对接 ======================== */

void BspUsbCdc_OnInitIsr(void)
{
    s_rx_head = s_rx_tail = 0U;
    s_rx_fault = 0U;
    s_dtr_active = s_rx_seen = 0U;
    s_tx_busy    = 0U;
    s_tx_stalled = 0U;
    s_tx_head    = 0U;
    s_tx_tail    = 0U;
}

void BspUsbCdc_OnDeInitIsr(void)
{
    s_rx_head = s_rx_tail = 0U;
    s_prev_host_active = 0U;
    if ((s_dtr_active != 0U) || (s_rx_seen != 0U))
    {
        s_disconnect_evt = 1U;
    }
    s_dtr_active = 0U;
    s_rx_seen    = 0U;
    s_tx_busy    = 0U;
    s_tx_stalled = 0U;
    s_tx_head    = 0U;
    s_tx_tail    = 0U;
}

void BspUsbCdc_OnControlIsr(uint8_t cmd, uint8_t *pbuf, uint16_t length)
{
    switch (cmd)
    {
    case CDC_SET_LINE_CODING:
        if ((pbuf != NULL) && (length >= 7U))
        {
            memcpy(s_line_coding, pbuf, 7U);
        }
        break;

    case CDC_GET_LINE_CODING:
        if ((pbuf != NULL) && (length >= 7U))
        {
            memcpy(pbuf, s_line_coding, 7U);
        }
        break;

    case CDC_SET_CONTROL_LINE_STATE:
        if (pbuf != NULL)
        {
            const USBD_SetupReqTypedef *req = (const USBD_SetupReqTypedef *)pbuf;
            uint8_t new_dtr = (uint8_t)(req->wValue & 0x0001U);
            if ((s_dtr_active != 0U) && (new_dtr == 0U))
            {
                s_disconnect_evt = 1U;
                s_rx_seen        = 0U;
                s_rx_tail = s_rx_head;
                s_prev_host_active = 0U;
                s_tx_head        = s_tx_tail;
            }
            s_dtr_active = new_dtr;
            if (new_dtr != 0U)
            {
                s_tx_stalled = 0U;
            }
        }
        break;

    default:
        break;
    }
}

void BspUsbCdc_OnRxIsr(const uint8_t *buf, uint32_t len)
{
    if ((buf == NULL) || (len == 0U))
    {
        return;
    }

    if (!s_dtr_active || s_rx_fault) return;
    if (len > (uint32_t)((s_rx_tail - s_rx_head - 1U) & USB_RX_RING_MASK)) {
        s_diag.rx_drop_bytes += len;
        s_rx_fault = 1U;
        s_rx_tail = s_rx_head;
        return;
    }
    s_rx_seen = 1U;
    s_diag.rx_bytes += len;

    for (uint32_t i = 0U; i < len; i++)
    {
        uint16_t next = (uint16_t)((s_rx_head + 1U) & USB_RX_RING_MASK);
        if (next != s_rx_tail)
        {
            s_rx_ring[s_rx_head] = buf[i];
            s_rx_head            = next;
        }
        else
        {
            s_diag.rx_drop_bytes++;
        }
    }
}

void BspUsbCdc_OnTxCpltIsr(void)
{
    s_tx_busy    = 0U;
    s_tx_stalled = 0U;
    TryKickTxLocked();
}

const BspUsbCdcDiag_t *BspUsbCdc_GetDiag(void)
{
    return &s_diag;
}

uint8_t BspUsbCdc_ConsumeRxFault(void)
{
    uint32_t mask = __get_PRIMASK(); __disable_irq();
    uint8_t fault = s_rx_fault; s_rx_fault = 0U;
    __set_PRIMASK(mask); return fault;
}
