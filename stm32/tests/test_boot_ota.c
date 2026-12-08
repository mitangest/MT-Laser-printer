#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../Bootloader/Src/boot_ota.c"

static uint8_t image[1024], rx[2048], tx[128], reset_event;
static size_t rx_len, rx_pos, tx_len;
static unsigned erases, writes, commits;
static uint32_t tick;
static uint8_t valid_app;
uint32_t HAL_GetTick(void) { return tick; }
void HAL_Delay(uint32_t ms) { tick+=ms; }
uint8_t BootUsb_ReadByte(uint8_t *byte) { if(rx_pos==rx_len) return 0; *byte=rx[rx_pos++]; return 1; }
uint8_t BootUsb_ConsumeResetEvent(void) { uint8_t v=reset_event; reset_event=0; return v; }
void BootUsb_Send(const uint8_t *buf,uint16_t len) { assert(len<=sizeof(tx)); memcpy(tx,buf,len); tx_len=len; }
uint8_t BootFlash_EraseAppForSize(uint32_t size,uint32_t *erased) { assert(size<=sizeof(image)); erases++; valid_app=0; memset(image,255,sizeof(image)); *erased=65536; return 1; }
uint8_t BootFlash_WriteChunk(uint32_t offset,const uint8_t *data,uint16_t len) { assert(offset+len<=sizeof(image)); writes++; memcpy(image+offset,data,len); return 1; }
uint32_t BootFlash_CalcAppCrc32(uint32_t size) { return Crc32_Calc(image,size); }
uint8_t BootFlash_WriteMeta(const AppMeta_t *meta) { commits++; valid_app=1; assert(meta->state==APP_META_STATE_VALID); return 1; }
uint8_t BootFlash_ValidateApp(uint32_t *version,uint8_t *meta) { if(version)*version=0; if(meta)*meta=valid_app; return valid_app; }
uint8_t BootApp_IsVectorTableValid(uint32_t base) { return base==APP_FLASH_BASE; }

static void request(uint8_t cmd,uint16_t seq,const void *payload,uint16_t len,int corrupt) {
    rx[0]=0xAA; rx[1]=0x55; rx[2]=1; rx[3]=cmd;
    rx[4]=(uint8_t)seq; rx[5]=(uint8_t)(seq>>8); rx[6]=(uint8_t)len; rx[7]=(uint8_t)(len>>8);
    if(len)memcpy(rx+8,payload,len);
    uint16_t crc=Crc16_Ccitt(rx+2,6+len); rx[8+len]=(uint8_t)crc; rx[9+len]=(uint8_t)(crc>>8);
    if(corrupt)rx[8+len]^=1;
    rx_pos=0; rx_len=10+len; tx_len=0; BootOta_Poll(tick);
    assert(tx_len>=12);
    assert(Crc16_Ccitt(tx+2,tx_len-4)==(uint16_t)(tx[tx_len-2]|(tx[tx_len-1]<<8)));
}
int main(void) {
    const uint8_t vector[] = "123456789";
    for (size_t split=0; split<=9; split++) {
        uint16_t crc=Crc16_Ccitt(vector,split);
        assert(Crc16_CcittUpdate(crc,vector+split,9-split)==0x29B1);
    }
    BootOta_Init(BOOT_REASON_APP_INVALID,0,0);
    request(1,1,NULL,0,0); assert(tx[3]==OTA_RSP_ACK);
    OtaBeginReq_t begin={.total_size=APP_FLASH_SIZE+1,.chunk_size=512};
    request(2,2,&begin,sizeof(begin),0); assert(tx[3]==OTA_RSP_NACK && !erases);
    uint8_t data[516]; memset(data,0x42,sizeof(data)); memset(data,0,4);
    begin.total_size=512; begin.image_crc32=Crc32_Calc(data+4,512); begin.flags=0;
    request(2,3,&begin,sizeof(begin),1); assert(!erases);
    request(2,3,&begin,sizeof(begin),0); assert(erases==1);
    request(2,3,&begin,sizeof(begin),0); assert(erases==1 && tx[3]==OTA_RSP_ACK);
    begin.fw_version=1; request(2,3,&begin,sizeof(begin),0); assert(erases==1 && tx[3]==OTA_RSP_NACK);
    request(3,4,data,sizeof(data),0); assert(writes==1);
    request(3,4,data,sizeof(data),0); assert(writes==1 && tx[3]==OTA_RSP_ACK);
    request(4,5,NULL,0,0); assert(commits==1 && valid_app);
    request(4,5,NULL,0,0); assert(commits==1 && tx[3]==OTA_RSP_ACK);
    request(3,4,data,sizeof(data),0); assert(writes==1 && tx[3]==OTA_RSP_NACK);
    reset_event=1; BootOta_Poll(++tick); assert(s_ota.session==OTA_SESSION_IDLE && !s_request_valid);
    request(1,1,NULL,0,0); assert(tx[3]==OTA_RSP_ACK);
    request(5,2,NULL,0,0); assert(BootOta_IsRebootRequested());
    puts("boot_ota: partition bounds, CRC, BEGIN/DATA/VERIFY retries, conflicts and reconnect passed");
    return 0;
}
