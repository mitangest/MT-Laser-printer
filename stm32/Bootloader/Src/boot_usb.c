/**
  ******************************************************************************
  * @file    boot_usb.c
  * @brief   Bootloader 专用 USB_OTG_FS CDC 收发与软断连重枚举驱动实现
  ******************************************************************************
  */

#include "boot_usb.h"
#include "stm32f4xx_hal.h"
#include "usb_phy_util.h"
#include "usbd_cdc.h"
#include "usbd_core.h"
#include <string.h>

#define BOOT_USB_RX_RING_SIZE   1024U
#define BOOT_USB_RX_RING_MASK   (BOOT_USB_RX_RING_SIZE - 1U)
#define BOOT_USB_PKT_BUF_SIZE   64U
#define BOOT_USB_TX_BUF_SIZE    128U
#define BOOT_USB_TX_TIMEOUT_MS  80UL

extern USBD_DescriptorsTypeDef BOOT_FS_Desc;
extern PCD_HandleTypeDef       hpcd_USB_OTG_FS;

static USBD_HandleTypeDef s_boot_usbd;
static uint8_t            s_usb_ep_rx[BOOT_USB_PKT_BUF_SIZE];
static uint8_t            s_usb_ep_tx[BOOT_USB_TX_BUF_SIZE];

static uint8_t            s_rx_ring[BOOT_USB_RX_RING_SIZE];
static volatile uint16_t  s_rx_head = 0U;
static volatile uint16_t  s_rx_tail = 0U;

static uint8_t            s_line_coding[7] = { 0x00U, 0xC2U, 0x01U, 0x00U, 0x00U, 0x00U, 0x08U };
static volatile uint8_t   s_usb_active = 0U;
static volatile uint8_t   s_dtr_active = 0U;
static volatile uint8_t   s_rx_seen    = 0U;
static volatile uint8_t s_reset_event;

static int8_t BootCdc_Init(void)
{
    s_rx_head = s_rx_tail = 0U;
    s_reset_event = 1U;
    USBD_CDC_SetTxBuffer(&s_boot_usbd, s_usb_ep_tx, 0U);
    USBD_CDC_SetRxBuffer(&s_boot_usbd, s_usb_ep_rx);
    return (int8_t)USBD_OK;
}

static int8_t BootCdc_DeInit(void)
{
    s_rx_head = s_rx_tail = 0U;
    s_reset_event = 1U;
    s_dtr_active = 0U;
    s_rx_seen    = 0U;
    return (int8_t)USBD_OK;
}

static int8_t BootCdc_Control(uint8_t cmd, uint8_t *pbuf, uint16_t length)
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
            s_dtr_active = (uint8_t)(req->wValue & 0x0001U);
            if (s_dtr_active == 0U)
            {
                s_rx_seen = 0U;
                s_rx_tail = s_rx_head;
                s_reset_event = 1U;
            }
        }
        break;

    default:
        break;
    }
    return (int8_t)USBD_OK;
}

static int8_t BootCdc_Receive(uint8_t *buf, uint32_t *len)
{
    if ((buf != NULL) && (len != NULL))
    {
        uint32_t n = *len;
        if (n > (uint32_t)((s_rx_tail - s_rx_head - 1U) & BOOT_USB_RX_RING_MASK)) {
            s_rx_tail = s_rx_head;
            s_reset_event = 1U;
            n = 0U;
        }
        if (n > 0UL)
        {
            s_rx_seen = 1U;
            for (uint32_t i = 0UL; i < n; i++)
            {
                uint16_t next = (uint16_t)((s_rx_head + 1U) & BOOT_USB_RX_RING_MASK);
                if (next != s_rx_tail)
                {
                    s_rx_ring[s_rx_head] = buf[i];
                    s_rx_head            = next;
                }
            }
        }
    }

    USBD_CDC_SetRxBuffer(&s_boot_usbd, s_usb_ep_rx);
    (void)USBD_CDC_ReceivePacket(&s_boot_usbd);
    return (int8_t)USBD_OK;
}

static int8_t BootCdc_TransmitCplt(uint8_t *buf, uint32_t *len, uint8_t epnum)
{
    UNUSED(buf);
    UNUSED(len);
    UNUSED(epnum);
    return (int8_t)USBD_OK;
}

static USBD_CDC_ItfTypeDef s_boot_cdc_fops =
{
    BootCdc_Init,
    BootCdc_DeInit,
    BootCdc_Control,
    BootCdc_Receive,
    BootCdc_TransmitCplt
};

void BootUsb_Init(void)
{
    if (s_usb_active != 0U)
    {
        return;
    }

    s_rx_head    = 0U;
    s_rx_tail    = 0U;
    s_dtr_active = 0U;
    s_rx_seen    = 0U;

    /* 枚举前先拉低 PA12 40ms，确保 Linux 主机彻底清理旧设备后干净枚举 /dev/mt_laser_boot */
    UsbPhy_ForceDisconnectPulse(40U);

    memset(&s_boot_usbd, 0, sizeof(s_boot_usbd));
    s_usb_active = 1U;
    if ((USBD_Init(&s_boot_usbd, &BOOT_FS_Desc, DEVICE_FS) != USBD_OK) ||
        (USBD_RegisterClass(&s_boot_usbd, &USBD_CDC) != USBD_OK) ||
        (USBD_CDC_RegisterInterface(&s_boot_usbd, &s_boot_cdc_fops) != USBD_OK) ||
        (USBD_Start(&s_boot_usbd) != USBD_OK))
    {
        BootUsb_DeInit();
        return;
    }
}

void BootUsb_DeInit(void)
{
    if (s_usb_active == 0U)
    {
        return;
    }

    (void)USBD_Stop(&s_boot_usbd);
    (void)USBD_DeInit(&s_boot_usbd);

    HAL_NVIC_DisableIRQ(OTG_FS_IRQn);
    __HAL_RCC_USB_OTG_FS_FORCE_RESET();
    __HAL_RCC_USB_OTG_FS_RELEASE_RESET();
    __HAL_RCC_USB_OTG_FS_CLK_DISABLE();

    s_usb_active = 0U;
    s_dtr_active = 0U;
    s_rx_seen    = 0U;

    UsbPhy_ForceDisconnectPulse(40U);
}

uint8_t BootUsb_IsActive(void)
{
    return s_usb_active;
}

uint8_t BootUsb_IsHostReady(void)
{
    if ((s_usb_active == 0U) ||
        (s_boot_usbd.dev_state != USBD_STATE_CONFIGURED) ||
        (s_boot_usbd.pClassData == NULL))
    {
        return 0U;
    }
    return ((s_dtr_active != 0U) || (s_rx_seen != 0U)) ? 1U : 0U;
}

uint8_t BootUsb_ReadByte(uint8_t *out_byte)
{
    uint32_t mask = __get_PRIMASK();
    __disable_irq();
    if ((s_usb_active == 0U) || (out_byte == NULL) || (s_rx_head == s_rx_tail))
    {
        __set_PRIMASK(mask);
        return 0U;
    }
    *out_byte = s_rx_ring[s_rx_tail];
    s_rx_tail = (uint16_t)((s_rx_tail + 1U) & BOOT_USB_RX_RING_MASK);
    __set_PRIMASK(mask);
    return 1U;
}

void BootUsb_Send(const uint8_t *buf, uint16_t len)
{
    if ((buf == NULL) || (len == 0U) || (len > BOOT_USB_TX_BUF_SIZE) || (BootUsb_IsHostReady() == 0U))
    {
        return;
    }

    uint32_t start = HAL_GetTick();
    for (;;) {
        uint32_t mask = __get_PRIMASK(); __disable_irq();
        USBD_CDC_HandleTypeDef *hcdc = (USBD_CDC_HandleTypeDef *)s_boot_usbd.pClassData;
        if (!BootUsb_IsHostReady() || !hcdc) { __set_PRIMASK(mask); return; }
        if (!hcdc->TxState) {
            memcpy(s_usb_ep_tx, buf, len);
            USBD_CDC_SetTxBuffer(&s_boot_usbd, s_usb_ep_tx, len);
            uint8_t status = USBD_CDC_TransmitPacket(&s_boot_usbd);
            __set_PRIMASK(mask);
            if (status != USBD_OK) return;
            break;
        }
        __set_PRIMASK(mask);
        if ((uint32_t)(HAL_GetTick() - start) >= BOOT_USB_TX_TIMEOUT_MS) return;
    }
    start = HAL_GetTick();
    for (;;) {
        uint32_t mask = __get_PRIMASK(); __disable_irq();
        USBD_CDC_HandleTypeDef *hcdc = (USBD_CDC_HandleTypeDef *)s_boot_usbd.pClassData;
        uint8_t busy = (BootUsb_IsHostReady() && hcdc) ? (uint8_t)hcdc->TxState : 0U;
        __set_PRIMASK(mask);
        if (!busy || (uint32_t)(HAL_GetTick() - start) >= BOOT_USB_TX_TIMEOUT_MS) return;
    }
}

uint8_t BootUsb_ConsumeResetEvent(void)
{
    uint32_t mask = __get_PRIMASK(); __disable_irq();
    uint8_t event = s_reset_event; s_reset_event = 0U;
    __set_PRIMASK(mask); return event;
}

void BootUsb_IRQHandler(void)
{
    if (s_usb_active != 0U)
    {
        HAL_PCD_IRQHandler(&hpcd_USB_OTG_FS);
    }
}
