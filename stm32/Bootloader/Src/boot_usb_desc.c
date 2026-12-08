/**
  ******************************************************************************
  * @file    boot_usb_desc.c
  * @brief   Bootloader 专用 USB 描述符（VID=0x0483, PID=0x5741，与 App 0x5740 区分）
  ******************************************************************************
  */

#include "usbd_conf.h"
#include "usbd_core.h"
#include "usbd_desc.h"

#define BOOT_USBD_VID                   0x0483U
#define BOOT_USBD_PID                   0x5741U /* 区分于 App 0x5740，便于 RDK X5 udev 绑定 /dev/mt_laser_boot */
#define BOOT_USBD_LANGID                0x0409U
#define BOOT_USBD_MANUFACTURER_STR      "MT-Laser"
#define BOOT_USBD_PRODUCT_STR           "MT-Laser-Printer Bootloader"
#define BOOT_USBD_CONFIG_STR            "MT-Laser Boot CDC Config"
#define BOOT_USBD_INTERFACE_STR         "MT-Laser Boot CDC Interface"

static uint8_t *Boot_DeviceDescriptor(USBD_SpeedTypeDef speed, uint16_t *length);
static uint8_t *Boot_LangIDStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length);
static uint8_t *Boot_ManufacturerStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length);
static uint8_t *Boot_ProductStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length);
static uint8_t *Boot_SerialStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length);
static uint8_t *Boot_ConfigStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length);
static uint8_t *Boot_InterfaceStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length);

USBD_DescriptorsTypeDef BOOT_FS_Desc =
{
    Boot_DeviceDescriptor,
    Boot_LangIDStrDescriptor,
    Boot_ManufacturerStrDescriptor,
    Boot_ProductStrDescriptor,
    Boot_SerialStrDescriptor,
    Boot_ConfigStrDescriptor,
    Boot_InterfaceStrDescriptor
};

__ALIGN_BEGIN static uint8_t s_boot_dev_desc[USB_LEN_DEV_DESC] __ALIGN_END =
{
    0x12,                       /* bLength */
    USB_DESC_TYPE_DEVICE,       /* bDescriptorType */
    0x00, 0x02,                 /* bcdUSB 2.0 */
    0x02,                       /* bDeviceClass: CDC */
    0x02,                       /* bDeviceSubClass */
    0x00,                       /* bDeviceProtocol */
    USB_MAX_EP0_SIZE,           /* bMaxPacketSize */
    LOBYTE(BOOT_USBD_VID),
    HIBYTE(BOOT_USBD_VID),
    LOBYTE(BOOT_USBD_PID),
    HIBYTE(BOOT_USBD_PID),
    0x00, 0x02,                 /* bcdDevice 2.00 */
    USBD_IDX_MFC_STR,
    USBD_IDX_PRODUCT_STR,
    USBD_IDX_SERIAL_STR,
    USBD_MAX_NUM_CONFIGURATION
};

__ALIGN_BEGIN static uint8_t s_boot_lang_desc[USB_LEN_LANGID_STR_DESC] __ALIGN_END =
{
    USB_LEN_LANGID_STR_DESC,
    USB_DESC_TYPE_STRING,
    LOBYTE(BOOT_USBD_LANGID),
    HIBYTE(BOOT_USBD_LANGID)
};

__ALIGN_BEGIN static uint8_t s_boot_str_desc[USBD_MAX_STR_DESC_SIZ] __ALIGN_END;

__ALIGN_BEGIN static uint8_t s_boot_serial_str[USB_SIZ_STRING_SERIAL] __ALIGN_END =
{
    USB_SIZ_STRING_SERIAL,
    USB_DESC_TYPE_STRING,
};

static void IntToUnicode(uint32_t value, uint8_t *pbuf, uint8_t len)
{
    for (uint8_t idx = 0U; idx < len; idx++)
    {
        uint8_t nibble = (uint8_t)(value >> 28);
        pbuf[2U * idx]      = (nibble < 0xAU) ? (uint8_t)(nibble + '0') : (uint8_t)(nibble + 'A' - 10U);
        pbuf[2U * idx + 1U] = 0U;
        value <<= 4;
    }
}

static void FillSerialNumber(void)
{
    uint32_t uid0 = *(const volatile uint32_t *)DEVICE_ID1;
    uint32_t uid1 = *(const volatile uint32_t *)DEVICE_ID2;
    uint32_t uid2 = *(const volatile uint32_t *)DEVICE_ID3;
    uid0 += uid2;
    if (uid0 != 0UL)
    {
        IntToUnicode(uid0, &s_boot_serial_str[2], 8U);
        IntToUnicode(uid1, &s_boot_serial_str[18], 4U);
    }
}

static uint8_t *Boot_DeviceDescriptor(USBD_SpeedTypeDef speed, uint16_t *length)
{
    UNUSED(speed);
    *length = (uint16_t)sizeof(s_boot_dev_desc);
    return s_boot_dev_desc;
}

static uint8_t *Boot_LangIDStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length)
{
    UNUSED(speed);
    *length = (uint16_t)sizeof(s_boot_lang_desc);
    return s_boot_lang_desc;
}

static uint8_t *Boot_ManufacturerStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length)
{
    UNUSED(speed);
    USBD_GetString((uint8_t *)BOOT_USBD_MANUFACTURER_STR, s_boot_str_desc, length);
    return s_boot_str_desc;
}

static uint8_t *Boot_ProductStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length)
{
    UNUSED(speed);
    USBD_GetString((uint8_t *)BOOT_USBD_PRODUCT_STR, s_boot_str_desc, length);
    return s_boot_str_desc;
}

static uint8_t *Boot_SerialStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length)
{
    UNUSED(speed);
    *length = USB_SIZ_STRING_SERIAL;
    FillSerialNumber();
    return s_boot_serial_str;
}

static uint8_t *Boot_ConfigStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length)
{
    UNUSED(speed);
    USBD_GetString((uint8_t *)BOOT_USBD_CONFIG_STR, s_boot_str_desc, length);
    return s_boot_str_desc;
}

static uint8_t *Boot_InterfaceStrDescriptor(USBD_SpeedTypeDef speed, uint16_t *length)
{
    UNUSED(speed);
    USBD_GetString((uint8_t *)BOOT_USBD_INTERFACE_STR, s_boot_str_desc, length);
    return s_boot_str_desc;
}
