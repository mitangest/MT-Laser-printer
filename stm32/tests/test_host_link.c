/* Exercise the real routing and framing code with a simulated USB stream. */
#include <assert.h>
#include <setjmp.h>
#include <stdio.h>
#include <string.h>
#include "crc_util.h"
#include "bsp_buzzer.h"
#include "bsp_sht4x.h"
#include "bsp_ws2812.h"
#include "app_buzzer.h"
#include "app_rgb.h"
#include "print_control.h"
#include "raster_engine.h"
#include "../App/comm/host_link.c"
#include "../App/comm/telemetry.c"

static unsigned bz_boot_beeps, bz_off_calls;
static uint16_t bz_last_freq;
static uint32_t bz_last_ms;
HAL_StatusTypeDef BspBuzzer_Init(void) { return HAL_OK; }
uint8_t BspBuzzer_IsReady(void) { return 1U; }
HAL_StatusTypeDef BspBuzzer_SetTone(uint16_t f, uint16_t d) { (void)f; (void)d; return HAL_OK; }
HAL_StatusTypeDef BspBuzzer_On(uint16_t f) { bz_last_freq = f; return HAL_OK; }
void BspBuzzer_Off(void) { bz_off_calls++; }
uint8_t BspBuzzer_IsActive(void) { return 0U; }
uint16_t BspBuzzer_GetFreqHz(void) { return bz_last_freq; }
void BspBuzzer_BeepBlocking(uint16_t f, uint32_t ms) { bz_boot_beeps++; bz_last_freq = f; bz_last_ms = ms; HAL_Delay(ms); }

uint8_t BspWs2812_IsReady(void) { return 1U; }
uint8_t BspWs2812_IsBusy(void) { return 0U; }
HAL_StatusTypeDef BspWs2812_SetAll(uint8_t r, uint8_t g, uint8_t b) { (void)r; (void)g; (void)b; return HAL_OK; }
void BspWs2812_SetBrightness(uint8_t brightness) { (void)brightness; }
HAL_StatusTypeDef BspWs2812_Show(void) { return HAL_OK; }

static uint32_t tick;
static unsigned moves, stops;
static MotionCmd_t last_motion;
static uint8_t connect_event, disconnect_event, overflow_event;
static uint8_t  fan_state, reserved_io_ready = 1;
static uint16_t laser_duty;
static unsigned all_off_calls, nvm_save_calls;
static BspSht4xReading_t sim_sht;
static MotionSnapshot_t  sim_snap;
static unsigned print_abort_calls, aim_clear_calls, ota_reset_calls;
static uint8_t  nvm_valid_flag, sim_over_temp, allow_ota_reset;
static jmp_buf  ota_jmp;
static XYOvercurrentConfig_t xy_oc_cfg = {
    .oc_ma = XY_OC_DEFAULT_MA,
    .oc_ms = XY_OC_DEFAULT_MS,
    .skew_e5 = XY_SKEW_DEFAULT_E5,
    .shaper_hz_x10 = XY_SHAPER_HZ_DEFAULT_X10,
    .raster_lag_x10 = XY_RASTER_LAG_DEFAULT_X10,
    .raster_bl_um = XY_RASTER_BL_DEFAULT_UM
};
static ZCurrentConfig_t z_cfg = {
    .home_rpm = Z_HOME_DEFAULT_RPM,
    .home_sl_rpm = Z_HOME_DEFAULT_SL_RPM,
    .home_sl_ma = Z_HOME_DEFAULT_SL_MA,
    .home_sl_ms = Z_HOME_DEFAULT_SL_MS,
    .home_timeout_ms = Z_HOME_DEFAULT_TIMEOUT_MS,
    .home_backoff_mm = Z_HOME_DEFAULT_BACKOFF_MM,
    .probe_rpm = Z_PROBE_DEFAULT_RPM,
    .probe_ma = Z_PROBE_DEFAULT_MA,
    .probe_ms = Z_PROBE_DEFAULT_MS,
    .probe_max_mm = Z_PROBE_DEFAULT_MAX_MM,
    .probe_retract_mm = Z_PROBE_DEFAULT_RETRACT_MM
};
static char input[4096], output[8192];
static size_t input_len, input_pos, output_len;

uint32_t HAL_GetTick(void) { return tick; }
void HAL_Delay(uint32_t ms) { tick += ms; }
void NVIC_SystemReset(void) {
    if (allow_ota_reset) {
        ota_reset_calls++;
        longjmp(ota_jmp, 1);
    }
    assert(!"unexpected reset");
}
void BootMailbox_WriteRequest(BootReason_t reason, uint32_t baud) { (void)reason; (void)baud; }
HAL_StatusTypeDef BspUart_FlushTx(BspUartCh_t ch, uint32_t ms) { (void)ch; (void)ms; return HAL_OK; }
HAL_StatusTypeDef BspReservedIO_SetLaserDuty(uint16_t permille) {
    if (!reserved_io_ready || permille > BSP_RESERVED_DUTY_MAX) return HAL_ERROR;
    laser_duty = permille;
    return HAL_OK;
}
uint16_t BspReservedIO_GetLaserDuty(void) { return laser_duty; }
HAL_StatusTypeDef BspReservedIO_SetFanEnable(uint8_t enable) {
    if (!reserved_io_ready) return HAL_ERROR;
    fan_state = (enable != 0U) ? 1U : 0U;
    return HAL_OK;
}
uint8_t BspReservedIO_GetFanEnable(void) { return fan_state; }
void BspReservedIO_AllOff(void) { laser_duty = 0U; fan_state = 0U; all_off_calls++; }
void BspUsbCdc_Poll(uint32_t now) { (void)now; }
uint8_t BspUsbCdc_ConsumeConnectEvent(void) { uint8_t v=connect_event; connect_event=0; return v; }
uint8_t BspUsbCdc_ConsumeDisconnectEvent(void) { uint8_t v=disconnect_event; disconnect_event=0; return v; }
uint8_t BspUsbCdc_ConsumeRxFault(void) { uint8_t v=overflow_event; overflow_event=0; return v; }
uint8_t BspUsbCdc_ReadByte(uint8_t *b) { if (input_pos == input_len) return 0; *b=(uint8_t)input[input_pos++]; return 1; }
uint8_t BspUsbCdc_SendAsync(const uint8_t *data, uint16_t len) {
    assert(output_len + len < sizeof(output)); memcpy(output+output_len,data,len); output_len+=len; output[output_len]=0; return 1;
}
uint8_t BspUsbCdc_FlushTx(uint32_t ms) { (void)ms; return 1; }
void BspUsbCdc_DeInitForReset(uint32_t ms) { (void)ms; }
uint8_t BspUsbCdc_IsTxReady(void) { return 1U; }
void BspSht4x_GetReading(BspSht4xReading_t *out) { if (out) *out = sim_sht; }
int32_t CoreXYKin_RoundToInt32(float val) { return (val >= 0.0f) ? (int32_t)(val + 0.5f) : (int32_t)(val - 0.5f); }
HAL_StatusTypeDef Motion_DispatchCmd(const MotionCmd_t *cmd, uint32_t now) {
    (void)now;
    last_motion = *cmd;
    if (cmd->type == MOTION_CMD_ESTOP) stops++;
    else if (cmd->type == MOTION_CMD_AIM_SET) {
        if (cmd->param_u8 == 0U) laser_duty = 0U;
        else laser_duty = cmd->rpm;
    } else {
        if (PrintControl_IsActive()) return HAL_BUSY;
        moves++;
    }
    return HAL_OK;
}
static uint8_t sim_last_engine = 0U;
PrintResult_t Motion_PrintBegin(const PrintJob_t *job) {
    PrintResult_t r = PrintControl_Begin(job);
    if (r == PRINT_RESULT_OK) sim_last_engine = 0U;
    return r;
}
PrintResult_t Motion_PrintSubmit(const PrintSegment_t *seg) { return PrintControl_Submit(seg); }
PrintResult_t Motion_PrintStart(uint32_t job_id) { return PrintControl_Start(job_id); }
PrintResult_t Motion_PrintPause(uint32_t job_id) {
    return RasterEngine_IsActive() ? RasterEngine_Pause(job_id) : PrintControl_Pause(job_id);
}
PrintResult_t Motion_PrintResume(uint32_t job_id) {
    return RasterEngine_IsActive() ? RasterEngine_Resume(job_id) : PrintControl_Resume(job_id);
}
PrintResult_t Motion_PrintFinishInput(uint32_t job_id) { return PrintControl_FinishInput(job_id); }
void Motion_PrintAbort(void) { print_abort_calls++; PrintControl_Abort(); RasterEngine_Abort(); }
void Motion_PrintGetStatus(PrintStatus_t *out) {
    if (RasterEngine_IsActive() || (!PrintControl_IsActive() && sim_last_engine == 1U)) RasterEngine_GetPrintStatus(out);
    else PrintControl_GetStatus(out);
}
PrintResult_t Motion_PrintSetMinPower(uint16_t min_p) { return PrintControl_SetMinPower(min_p); }
void Motion_PrintNotifyFault(PrintFaultCode_t f, const char *d) {
    if (PrintControl_IsActive()) PrintControl_NotifyFault(f, d);
    if (RasterEngine_IsActive()) RasterEngine_NotifyFault(f, d);
}
uint8_t Motion_PrintIsActive(void) { return (PrintControl_IsActive() || RasterEngine_IsActive()) ? 1U : 0U; }
PrintResult_t Motion_RasterBegin(const RasterSessionCfg_t *cfg) {
    PrintResult_t r = RasterEngine_Begin(cfg);
    if (r == PRINT_RESULT_OK) sim_last_engine = 1U;
    return r;
}
PrintResult_t Motion_RasterSubmitRow(const RasterRowHeader_t *hdr, const char *hex, uint8_t *done, uint16_t *rx) {
    return RasterEngine_SubmitRow(hdr, hex, done, rx);
}
PrintResult_t Motion_RasterSubmitRowCont(uint32_t job, uint32_t row, uint16_t off, const char *hex, uint8_t *done, uint16_t *rx) {
    return RasterEngine_SubmitRowCont(job, row, off, hex, done, rx);
}
PrintResult_t Motion_RasterFinishInput(uint32_t job_id) { return RasterEngine_FinishInput(job_id); }
void Motion_ClearAim(void) { aim_clear_calls++; }
void Motion_TouchAimActivity(uint32_t now) { (void)now; }
void Motion_UpdateTemperature(int16_t t, uint8_t v, uint32_t now) { (void)t; (void)v; (void)now; }
uint8_t Motion_IsOverTemp(void) { return sim_over_temp; }
void Motion_MarkUserInteracted(void) {}
void Motion_GetSnapshot(MotionSnapshot_t *out) { if (out) *out = sim_snap; }
uint8_t Motion_IsAllEnabled(void) { return 0; }
void Motion_GetZConfig(ZCurrentConfig_t *out_cfg) { if (out_cfg) *out_cfg = z_cfg; }
HAL_StatusTypeDef Motion_SetZConfig(const ZCurrentConfig_t *cfg) {
    if (!cfg || cfg->home_rpm < Z_HOME_MIN_RPM || cfg->home_rpm > Z_HOME_MAX_RPM ||
        cfg->home_sl_ma < Z_HOME_MIN_SL_MA || cfg->home_sl_ma > Z_HOME_MAX_SL_MA ||
        cfg->home_sl_ms < Z_HOME_MIN_SL_MS || cfg->home_sl_ms > Z_HOME_MAX_SL_MS ||
        cfg->probe_ma < Z_PROBE_MIN_MA || cfg->probe_ma > Z_PROBE_MAX_MA ||
        cfg->probe_ms < Z_PROBE_MIN_MS || cfg->probe_ms > Z_PROBE_MAX_MS ||
        cfg->probe_retract_mm < 0.0f || cfg->probe_retract_mm > Z_PROBE_MAX_RETRACT_MM) {
        return HAL_ERROR;
    }
    z_cfg = *cfg;
    return HAL_OK;
}
void Motion_GetXYOvercurrentConfig(XYOvercurrentConfig_t *out_cfg) { if (out_cfg) *out_cfg = xy_oc_cfg; }
uint8_t Motion_ValidateXYOvercurrentConfig(const XYOvercurrentConfig_t *cfg) {
    return (cfg && cfg->oc_ma >= XY_OC_MIN_MA && cfg->oc_ma <= XY_OC_MAX_MA &&
            cfg->oc_ms >= XY_OC_MIN_MS && cfg->oc_ms <= XY_OC_MAX_MS &&
            cfg->skew_e5 >= XY_SKEW_MIN_E5 && cfg->skew_e5 <= XY_SKEW_MAX_E5 &&
            cfg->shaper_hz_x10 >= XY_SHAPER_HZ_MIN_X10 && cfg->shaper_hz_x10 <= XY_SHAPER_HZ_MAX_X10 &&
            cfg->raster_lag_x10 <= XY_RASTER_LAG_MAX_X10 &&
            cfg->raster_bl_um <= XY_RASTER_BL_MAX_UM) ? 1U : 0U;
}
HAL_StatusTypeDef Motion_SetXYOvercurrentConfig(const XYOvercurrentConfig_t *cfg) {
    if (!Motion_ValidateXYOvercurrentConfig(cfg)) return HAL_ERROR;
    xy_oc_cfg = *cfg;
    return HAL_OK;
}
static MotorPidSnapshot_t stub_pid = {
    .m1_microsteps = 64U, .m2_microsteps = 64U,
    .m1_pid_valid = 1U, .m1_kp = 62000UL, .m1_ki = 100UL, .m1_kd = 62000UL,
    .m2_pid_valid = 1U, .m2_kp = 62000UL, .m2_ki = 100UL, .m2_kd = 62000UL
};
static uint8_t stub_pid_last_mask = 0U, stub_pid_last_save = 0U;
HAL_StatusTypeDef Motion_ReadXYPid(MotorPidSnapshot_t *out) {
    if (!out) return HAL_ERROR;
    *out = stub_pid;
    return HAL_OK;
}
HAL_StatusTypeDef Motion_SetXYPid(uint8_t mask, uint8_t save_flash,
                                  uint32_t kp, uint32_t ki, uint32_t kd,
                                  MotorPidSnapshot_t *out) {
    stub_pid_last_mask = mask;
    stub_pid_last_save = save_flash;
    if (mask & 1U) { stub_pid.m1_kp = kp; stub_pid.m1_ki = ki; stub_pid.m1_kd = kd; }
    if (mask & 2U) { stub_pid.m2_kp = kp; stub_pid.m2_ki = ki; stub_pid.m2_kd = kd; }
    if (out) *out = stub_pid;
    return HAL_OK;
}
static MotorDrvSnapshot_t stub_drv = {
    .m1_cfg_valid = 1U, .m1_ver_valid = 1U, .m1_fw_ver = 0x7DU, .m1_hw_ver = 0x6FU,
    .m1_pul_mode = 2U, .m1_microsteps = 16U, .m1_mstep_interp = 1U,
    .m1_open_ma = 1000U, .m1_limit_ma = 2000U, .m1_pos_win_ddeg = 8U,
    .m2_cfg_valid = 1U, .m2_ver_valid = 1U, .m2_fw_ver = 0x7DU, .m2_hw_ver = 0x6FU,
    .m2_pul_mode = 2U, .m2_microsteps = 16U, .m2_mstep_interp = 1U,
    .m2_open_ma = 1000U, .m2_limit_ma = 2000U, .m2_pos_win_ddeg = 8U
};
static uint8_t stub_drv_last_save = 0U;
HAL_StatusTypeDef Motion_ReadXYDrvConfig(MotorDrvSnapshot_t *out) {
    if (!out) return HAL_ERROR;
    *out = stub_drv;
    return HAL_OK;
}
HAL_StatusTypeDef Motion_SetXYMicrostep(uint16_t mstep, uint8_t save_flash, MotorDrvSnapshot_t *out) {
    if ((mstep != 8U) && (mstep != 16U) && (mstep != 32U) && (mstep != 64U) && (mstep != 128U)) return HAL_ERROR;
    stub_drv_last_save = save_flash;
    stub_drv.m1_microsteps = mstep;
    stub_drv.m2_microsteps = mstep;
    stub_pid.m1_microsteps = mstep;
    stub_pid.m2_microsteps = mstep;
    if (out) *out = stub_drv;
    return HAL_OK;
}
HAL_StatusTypeDef Motion_SetXYLoopMode(uint8_t mode_closed, uint16_t open_ma, uint8_t save_flash, MotorDrvSnapshot_t *out) {
    if ((open_ma != 0U) && ((open_ma < 400U) || (open_ma > 1800U))) return HAL_ERROR;
    stub_drv_last_save = save_flash;
    stub_drv.m1_pul_mode = mode_closed ? 2U : 1U;
    stub_drv.m2_pul_mode = mode_closed ? 2U : 1U;
    if (!mode_closed && open_ma > 0U) {
        stub_drv.m1_open_ma = open_ma;
        stub_drv.m2_open_ma = open_ma;
    }
    if (out) *out = stub_drv;
    return HAL_OK;
}
uint8_t AppNvm_HasValidRecord(void) { return nvm_valid_flag; }
uint8_t AppNvm_SaveThresholds(const ZCurrentConfig_t *z, const XYOvercurrentConfig_t *xy) {
    (void)z; (void)xy;
    nvm_save_calls++;
    nvm_valid_flag = 1U;
    return 1U;
}

static void feed(const char *data, size_t n) {
    assert(n <= sizeof(input)); memcpy(input,data,n); input_pos=0; input_len=n;
    while (input_pos < input_len) HostLink_ProcessRx(tick);
}
static void send_command(uint32_t seq, const char *cmd) {
    char body[256], frame[320]; snprintf(body,sizeof(body),"CMD,%lu,%s",(unsigned long)seq,cmd);
    size_t n=HostProto_Encode(frame,sizeof(frame),body); assert(n); feed(frame,n);
}
static void clear_output(void) { output_len=0; output[0]=0; }

int main(void) {
    assert(Crc16_Ccitt((const uint8_t *)"123456789",9)==0x29B1);
    HostLink_Init(); connect_event=1; HostLink_ProcessRx(0);
    send_command(1,"STEP=1,2"); assert(moves==0 && strstr(output,"HELLO_REQUIRED"));
    send_command(1,"HELLO"); assert(s_session_ready);
    clear_output(); send_command(2,"STEP=1,2"); assert(moves==1);
    char response[320]; strcpy(response,output);
    clear_output(); send_command(2,"STEP=1,2"); assert(moves==1 && !strcmp(response,output));
    clear_output(); send_command(2,"STEP=9,9"); assert(moves==1 && strstr(output,"SEQ_CONFLICT"));
    clear_output(); send_command(1,"STEP=1,2"); assert(moves==1 && strstr(output,"STALE_SEQ"));
    send_command(3,"GOTO=1,2JUNK"); send_command(4,"HOLD=UPJUNK");
    send_command(5,"Z_HOLD=UPJUNK"); send_command(6,"DEMO=STARTJUNK");
    send_command(7,"GOTO=1,2,9999999999999999999999999999"); assert(moves==1);
    char frame[320]; size_t n=HostProto_Encode(frame,sizeof(frame),"CMD,8,STEP=1,2");
    frame[10]^=1; feed(frame,n); assert(moves==1);
    feed("STEP=1,2\n",9); assert(moves==1);
    n=HostProto_Encode(frame,sizeof(frame),"CMD,8,STEP=1,2");
    feed(frame,8); tick=251; feed(frame+8,n-8); assert(moves==1);
    send_command(8,"STEP=1,2"); assert(moves==2);
    char garbage[400]; memset(garbage,'X',sizeof(garbage)); feed(garbage,sizeof(garbage));
    send_command(9,"STEP=1,2"); assert(moves==2); /* Entire suffix discarded. */
    send_command(9,"STEP=1,2"); assert(moves==3);
    tick=1251; HostLink_ProcessRx(tick); assert(stops && !s_session_ready && !Telemetry_IsEnabled());
    send_command(9,"STEP=1,2"); assert(moves==3);
    send_command(10,"HELLO"); send_command(11,"STEP=1,2"); assert(moves==4);
    unsigned before=stops; disconnect_event=1; HostLink_ProcessRx(tick); assert(stops>before && !s_session_ready);
    connect_event=1; HostLink_ProcessRx(tick); send_command(1,"HELLO");
    send_command(2,"TEL=ON"); assert(Telemetry_IsEnabled());
    overflow_event=1; HostLink_ProcessRx(tick); assert(!s_session_ready && !Telemetry_IsEnabled());
    feed("\n",1); send_command(3,"HELLO"); assert(s_session_ready);
    /* Sequence overflow, embedded NUL, and malformed CRC never dispatch. */
    n=HostProto_Encode(frame,sizeof(frame),"CMD,4294967296,STEP=1,2"); feed(frame,n); assert(moves==4);
    n=HostProto_Encode(frame,sizeof(frame),"CMD,4,STEP=1,2"); frame[12]=0; feed(frame,n); assert(moves==4);
    float f; int32_t i;
    assert(!ParseFloatStrict("NAN",&f,NULL)); assert(!ParseFloatStrict("1E9",&f,NULL));
    assert(!ParseIntStrict("8JUNK",&i,NULL));
    /* ESTOP must execute exactly once per frame, including retry/stale cases. */
    before=stops; clear_output(); send_command(4,"ESTOP");
    assert(stops==before+1 && strstr(output,"ACK,4,ESTOP"));
    before=stops; send_command(4,"ESTOP"); assert(stops==before+1);
    before=stops; clear_output(); send_command(2,"ESTOP");
    assert(stops==before+1 && strstr(output,"STALE_SEQ"));
    before=stops; clear_output(); send_command(5,"PING"); send_command(5,"ESTOP");
    assert(stops==before+1 && strstr(output,"SEQ_CONFLICT"));
    send_command(6,"GOTO=12.5,-3.25");
    assert(last_motion.type==MOTION_CMD_GOTO_ABS && last_motion.rpm==80);
    assert(last_motion.x==12.5f && last_motion.y==-3.25f && last_motion.from_remote);
    send_command(7,"STEP=-1,2");
    assert(last_motion.type==MOTION_CMD_GOTO_REL && last_motion.rpm==65);
    send_command(8,"STEP=1,2,60"); assert(last_motion.rpm==60);
    unsigned previous_moves=moves;
    clear_output(); send_command(9,"GOTO=1,"); assert(strstr(output,"BAD_Y"));
    send_command(10,"STEP=1,2,60,1"); send_command(11,"GOTO=1,2,");
    assert(moves==previous_moves);
    tick+=1000; HostLink_ProcessRx(tick);
    before=stops; send_command(12,"ESTOP"); assert(stops==before+1 && !s_session_ready);
    /* Removed preset commands must never dispatch motion, even with valid args. */
    send_command(13,"HELLO");
    previous_moves=moves; before=stops;
    clear_output(); send_command(14,"DEMO=START,0"); assert(strstr(output,"NAK,14,CMD,2,UNKNOWN"));
    clear_output(); send_command(15,"DEMO=STOP"); assert(strstr(output,"NAK,15,CMD,2,UNKNOWN"));
    clear_output(); send_command(16,"SHAPE=3"); assert(strstr(output,"NAK,16,CMD,2,UNKNOWN"));
    clear_output(); send_command(17,"PRINT_BEGIN=1"); assert(strstr(output,"NAK,17,PRINT_BEGIN,3,BAD_BEGIN_ARG"));
    assert(moves==previous_moves && stops==before);
    /* Fan GPIO level switch, laser PWM, 64-LED WS2812B RGB, SHT4x TEMP, XY/Z HOME & Z current probe. */
    AppRgb_Init();
    PrintControl_Init();
    clear_output(); send_command(18,"INFO"); assert(strstr(output,"LIM=1") && strstr(output,"LASER=1") && strstr(output,"FAN=1") && strstr(output,"RGB=1") && strstr(output,"TEMP=1") && strstr(output,"Z_CUR=1") && strstr(output,"XY_OC=1") && strstr(output,"NVM=1") && strstr(output,"Z_PITCH=12.0") && strstr(output,"PRINT=1,PQUEUE=64,PVER=3,AIM=1,RASTER=1,RQUEUE=16") && strstr(output,"MDRV=1,SHZ=1,RY=1,RLAG=1,G8=1,R45=1,JOB=1,BUZZ=1") && strlen(output) < HOST_FRAME_CAPACITY);
    clear_output(); send_command(19,"FAN=1"); assert(fan_state==1 && strstr(output,"ACK,19,FAN,EN=1"));
    clear_output(); send_command(20,"FAN=TOGGLE"); assert(fan_state==0 && strstr(output,"ACK,20,FAN,EN=0"));
    clear_output(); send_command(21,"FAN=ON"); assert(fan_state==1 && strstr(output,"ACK,21,FAN,EN=1"));
    clear_output(); send_command(22,"FAN=BAD"); assert(fan_state==1 && strstr(output,"NAK,22,FAN,3,EXPECT_1_0_TOGGLE"));
    clear_output(); send_command(23,"LASER=250"); assert(laser_duty==250 && strstr(output,"ACK,23,LASER,PWR=250"));
    clear_output(); send_command(24,"LASER=1001"); assert(laser_duty==250 && strstr(output,"NAK,24,LASER,3,EXPECT_0_1000"));
    clear_output(); send_command(25,"LASER=-1"); assert(laser_duty==250 && strstr(output,"NAK,25,LASER,3,EXPECT_0_1000"));
    clear_output(); send_command(26,"LASER=50JUNK"); assert(laser_duty==250 && strstr(output,"NAK,26,LASER,3,EXPECT_0_1000"));
    clear_output(); send_command(27,"STOP"); assert(laser_duty==0 && fan_state==1 && strstr(output,"ACK,27,STOP"));
    clear_output(); send_command(28,"LASER=500"); assert(laser_duty==500);
    clear_output(); send_command(29,"LASER=OFF"); assert(laser_duty==0 && strstr(output,"ACK,29,LASER,PWR=0"));
    clear_output(); send_command(30,"LASER=400"); assert(laser_duty==400);
    clear_output(); send_command(31,"ESTOP"); assert(laser_duty==0 && strstr(output,"ACK,31,ESTOP"));
    {
        AppRgbSnapshot_t rs;
        AppRgb_GetSnapshot(&rs);
        assert(rs.estop_latched==1U && rs.override_state==APP_RGB_OVR_ESTOP && rs.eff_r==255U && rs.eff_g==0U && rs.eff_b==0U);
    }
    clear_output(); send_command(32,"RGB=RESUME"); assert(strstr(output,"ACK,32,RGB,") && strstr(output,"OVR=NONE"));
    clear_output(); send_command(33,"RGB=SOLID,255,200,120,180"); assert(strstr(output,"ACK,33,RGB,MODE=SOLID,HEX=FFC878,BRI=180,OVR=NONE"));
    clear_output(); send_command(34,"RGB=BREATH,147,51,234"); assert(strstr(output,"ACK,34,RGB,MODE=BREATH,HEX=9333EA,BRI=180,OVR=NONE"));
    clear_output(); send_command(35,"RGB=BRI,100"); assert(strstr(output,"ACK,35,RGB,MODE=BREATH,HEX=9333EA,BRI=100,OVR=NONE"));
    clear_output(); send_command(36,"RGB=AUTO,90"); assert(strstr(output,"ACK,36,RGB,MODE=AUTO,") && strstr(output,"BRI=90"));
    clear_output(); send_command(37,"RGB=OFF"); assert(strstr(output,"ACK,37,RGB,MODE=OFF,HEX=000000"));
    clear_output(); send_command(38,"RGB=SOLID,256,0,0"); assert(strstr(output,"NAK,38,RGB,3,BAD_RGB_ARG"));
    clear_output(); send_command(39,"RGB=BAD"); assert(strstr(output,"NAK,39,RGB,3,BAD_RGB_ARG"));
    clear_output(); send_command(40,"LASER=300"); assert(laser_duty==300 && fan_state==1);
    /* HOME 自动回零前强制关光，默认/XYZ 触发一键回零，支持 XY/X/Y/Z，拒绝非法参数 */
    clear_output(); send_command(41,"HOME=BAD"); assert(strstr(output,"NAK,41,HOME,3,EXPECT_XYZ_XY_X_Y_Z") && laser_duty==300);
    clear_output(); send_command(42,"HOME=Z"); assert(strstr(output,"ACK,42,HOME,AXES=Z") && laser_duty==0 && last_motion.type==MOTION_CMD_Z_HOME);
    clear_output(); send_command(43,"LASER=250"); assert(laser_duty==250);
    clear_output(); send_command(44,"Z_HOME"); assert(strstr(output,"ACK,44,Z_HOME,RPM=40,MA=300,MS=60") && laser_duty==0 && last_motion.type==MOTION_CMD_Z_HOME);
    clear_output(); send_command(45,"LASER=250"); assert(laser_duty==250);
    clear_output(); send_command(46,"Z_PROBE"); assert(strstr(output,"NAK,46,Z_PROBE,5,PROBE_DISABLED") && laser_duty==0);
    clear_output(); send_command(47,"Z_CFG"); assert(strstr(output,"ACK,47,Z_CFG,HRPM=40,HMA=300,HMS=60,HSLR=300,HTMO=20000,HBACK=2.0,PRPM=25,PMA=250,PMS=60,PMAX=56.0,PRET=2.0,XYMA=900,XYMS=80,PITCH=12.0,NVM=0,SKEW=0.0000,SHZ=10.0,RLAG=2.0,RBL=0.00") && strlen(output) < HOST_FRAME_CAPACITY);
    clear_output(); send_command(48,"Z_CFG=HRPM=50,HMA=687,HMS=15,PMA=53,PMS=1,PRET=3.5,XYMA=973,XYMS=199,SKEW=0.0280,SHZ=14.5,RLAG=7.5,RBL=0.28"); assert(strstr(output,"ACK,48,Z_CFG,HRPM=50,HMA=687,HMS=15,") && strstr(output,"PMA=53,PMS=1") && strstr(output,"XYMA=973,XYMS=199") && strstr(output,"NVM=1,SKEW=0.0280,SHZ=14.5,RLAG=7.5,RBL=0.28") && xy_oc_cfg.shaper_hz_x10==145U && xy_oc_cfg.raster_lag_x10==75U && xy_oc_cfg.raster_bl_um==280U && nvm_save_calls==1 && strlen(output) < HOST_FRAME_CAPACITY);
    clear_output(); send_command(49,"Z_CFG=HMA=1001"); assert(strstr(output,"NAK,49,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(50,"Z_CFG=XYMA=49"); assert(strstr(output,"NAK,50,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(51,"Z_CFG=XYMS=201"); assert(strstr(output,"NAK,51,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(52,"Z_CFG=HMS=0"); assert(strstr(output,"NAK,52,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(53,"Z_CFG=SKEW=0.1500"); assert(strstr(output,"NAK,53,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(54,"Z_CFG=BADKEY=10"); assert(strstr(output,"NAK,54,Z_CFG,3,UNKNOWN_Z_KEY"));
    clear_output(); send_command(55,"Z_CFG=SKEW=-0.0150"); assert(strstr(output,"ACK,55,Z_CFG,") && strstr(output,"SKEW=-0.0150") && xy_oc_cfg.skew_e5==-1500);
    clear_output(); send_command(56,"MPID"); assert(strstr(output,"ACK,56,MPID,M1MS=64,M2MS=64,M1V=1,M1KP=62000,M1KI=100,M1KD=62000,M2V=1,M2KP=62000,M2KI=100,M2KD=62000"));
    clear_output(); send_command(57,"MPID=KP=10000,KI=5,KD=0,SAVE=0,M=XY"); assert(strstr(output,"ACK,57,MPID,") && strstr(output,"M1KP=10000,M1KI=5,M1KD=0") && stub_pid_last_mask==3U && stub_pid_last_save==0U);
    clear_output(); send_command(58,"MPID=KP=500,KI=50,KD=45000"); assert(strstr(output,"NAK,58,MPID,3,MPID_RANGE"));
    clear_output(); send_command(59,"HOME=XYZ"); assert(strstr(output,"ACK,59,HOME,AXES=XYZ") && laser_duty==0 && last_motion.type==MOTION_CMD_HOME && last_motion.param_u8==HOME_AXES_XYZ);
    clear_output(); send_command(60,"HOME"); assert(strstr(output,"ACK,60,HOME,AXES=XYZ") && last_motion.type==MOTION_CMD_HOME && last_motion.param_u8==HOME_AXES_XYZ);
    clear_output(); send_command(61,"HOME=XY"); assert(strstr(output,"ACK,61,HOME,AXES=XY") && last_motion.type==MOTION_CMD_HOME && last_motion.param_u8==HOME_AXES_XY);
    clear_output(); send_command(62,"HOME=X"); assert(strstr(output,"ACK,62,HOME,AXES=X") && last_motion.param_u8==HOME_AXES_X);
    clear_output(); send_command(63,"LASER=300"); assert(laser_duty==300 && fan_state==1);
    tick+=1000; HostLink_ProcessRx(tick); assert(laser_duty==0 && fan_state==0 && !s_session_ready);
    {
        AppRgbSnapshot_t rs;
        AppRgb_GetSnapshot(&rs);
        assert(rs.estop_latched==1U);
    }
    send_command(64,"HELLO"); send_command(65,"FAN=1"); send_command(66,"LASER=150");
    assert(laser_duty==150 && fan_state==1);
    /* 故障警报蜂鸣器安全指令：支持 ALARM / BEEP / OFF，且可被 ESTOP 与 USB 断连自动静音 */
    AppBuzzer_Init();
    clear_output(); send_command(67,"BUZZ=ALARM"); assert(strstr(output,"ACK,67,BUZZ,MODE=ALARM"));
    AppBuzzer_Tick(100U); assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_REPEAT && AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(300U); assert(AppBuzzer_IsSounding() == 0U);
    AppBuzzer_Tick(700U); assert(AppBuzzer_IsSounding() == 1U);
    clear_output(); send_command(68,"BUZZ=OFF"); assert(strstr(output,"ACK,68,BUZZ,MODE=OFF"));
    AppBuzzer_Tick(725U); assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_IDLE && AppBuzzer_IsSounding() == 0U);
    clear_output(); send_command(69,"BUZZ=BEEP"); assert(strstr(output,"ACK,69,BUZZ,MODE=BEEP"));
    AppBuzzer_Tick(800U); assert(AppBuzzer_GetMode() == APP_BUZZER_MODE_ONESHOT && AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(1300U); assert(AppBuzzer_IsSounding() == 0U);
    clear_output(); send_command(70,"BUZZ=BAD"); assert(strstr(output,"NAK,70,BUZZ,3,EXPECT_ALARM_BEEP_OFF"));
    clear_output(); send_command(71,"BUZZ=ALARM"); AppBuzzer_Tick(1400U); assert(AppBuzzer_IsSounding() == 1U);
    clear_output(); send_command(72,"ESTOP"); AppBuzzer_Tick(1425U); assert(AppBuzzer_IsSounding() == 0U);
    clear_output(); send_command(73,"BUZZ=ALARM"); AppBuzzer_Tick(1500U); assert(AppBuzzer_IsSounding() == 1U);
    disconnect_event=1; HostLink_ProcessRx(tick); AppBuzzer_Tick(1525U); assert(laser_duty==0 && fan_state==0 && !s_session_ready && AppBuzzer_IsSounding()==0U);

    /* AIM 5% 弱光瞄准、Z_GOTO、PRINT_* 3 段批解析、打印期互斥与 OTA_ENTER 优先中止打印 */
    connect_event=1; HostLink_ProcessRx(tick);
    send_command(1,"HELLO");
    clear_output(); send_command(2,"AIM=ON,50"); assert(strstr(output,"ACK,2,AIM,EN=1,PWR=50") && laser_duty==50);
    clear_output(); send_command(3,"AIM=ON,51"); assert(strstr(output,"NAK,3,AIM,3,EXPECT_5_50"));
    clear_output(); send_command(4,"AIM=ON,4");  assert(strstr(output,"NAK,4,AIM,3,EXPECT_5_50"));
    /* 激光开启时禁止 Z_GOTO */
    clear_output(); send_command(5,"Z_GOTO=-15.5,40"); assert(strstr(output,"NAK,5,Z_GOTO,5,LASER_ON"));
    clear_output(); send_command(6,"AIM=OFF"); assert(strstr(output,"ACK,6,AIM,EN=0,PWR=0") && laser_duty==0);
    clear_output(); send_command(7,"Z_GOTO=-56.0,40"); assert(strstr(output,"ACK,7,Z_GOTO,Z=-56.00,RPM=40") && last_motion.type==MOTION_CMD_Z_GOTO);
    clear_output(); send_command(8,"Z_GOTO=-56.1,40"); assert(strstr(output,"NAK,8,Z_GOTO,3,Z_RANGE"));
    clear_output(); send_command(9,"Z_GOTO=0.2,40");   assert(strstr(output,"NAK,9,Z_GOTO,3,Z_RANGE"));

    /* PRINT_BEGIN + 3 段批 PRINT_SEG + PRINT_STAT + PRINT_START + 打印期拒绝手动命令 + OTA_ENTER 优先中止 */
    PrintControl_Init();
    RasterEngine_Init();
    AppBuzzer_Init();
    clear_output(); send_command(10,"PRINT_BEGIN=7,3,120"); assert(strstr(output,"ACK,10,PRINT_BEGIN,JOB=7,CAP=64,FREE=64,ST=BUF,X=0,Y=0,Z=0"));
    AppBuzzer_Tick(100U); assert(AppBuzzer_IsSounding() == 0U);
    clear_output(); send_command(11,"PRINT_SEG=7,1,10000,0,0,40000,500,1,20000,0,0,40000,500,1,20000,10000,0,40000,0,1");
    assert(strstr(output,"ACK,11,PRINT_SEG,JOB=7,ACC=3,FREE=61"));
    /* 重复提交同内容幂等；篡改返回 3,SEG_CONFLICT */
    clear_output(); send_command(12,"PRINT_SEG=7,3,20000,10000,0,40000,0,1");
    assert(strstr(output,"ACK,12,PRINT_SEG,JOB=7,ACC=3,FREE=61"));
    clear_output(); send_command(13,"PRINT_SEG=7,3,20000,10000,0,40000,100,1");
    assert(strstr(output,"NAK,13,PRINT_SEG,3,SEG_CONFLICT"));
    clear_output(); send_command(14,"PRINT_STAT");
    assert(strstr(output,"ACK,14,PRINT_STAT,ST=BUF,JOB=7,ACC=3,ACT=0,DONE=0,FREE=61,CLOSED=0,FLT=0"));
    clear_output(); send_command(15,"PRINT_START=7");
    assert(strstr(output,"ACK,15,PRINT_START,JOB=7,ST=RUN"));
    /* 首次 PRINT_START 触发 0.5 s 短鸣，满 500 ms 自动静音 */
    AppBuzzer_Tick(200U); assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_SHORT_BEEP_FREQ_HZ);
    AppBuzzer_Tick(700U); assert(AppBuzzer_IsSounding() == 0U);
    /* 打印期间手动点动与手动激光必须被互斥拒绝 */
    clear_output(); send_command(16,"STEP=1,1"); assert(strstr(output,"NAK,16,STEP,4,MOTION_BUSY"));
    clear_output(); send_command(17,"LASER=200"); assert(strstr(output,"NAK,17,LASER,4,PRINT_ACTIVE"));
    clear_output(); send_command(18,"PRINT_PAUSE=7"); assert(strstr(output,"ACK,18,PRINT_PAUSE,JOB=7,ST=PAUSING"));
    clear_output(); send_command(19,"PRINT_FIN=7"); assert(strstr(output,"ACK,19,PRINT_FIN,JOB=7,CLOSED=1"));
    /* OTA_ENTER 必须优先调用 PrintControl_Abort() 并发送 ACK + OTA_REBOOT 后软复位（且不再发声） */
    allow_ota_reset = 1U;
    unsigned prev_aborts = print_abort_calls;
    clear_output();
    if (setjmp(ota_jmp) == 0) {
        send_command(20,"OTA_ENTER");
        assert(!"OTA_ENTER must call NVIC_SystemReset");
    }
    allow_ota_reset = 0U;
    assert(ota_reset_calls == 1U && print_abort_calls == prev_aborts + 1U);
    assert(bz_boot_beeps == 0U && bz_last_ms == 0U);
    assert(!PrintControl_IsActive());
    assert(strstr(output,"ACK,20,OTA_ENTER,TRANSPORT=USB,PID=5741") && strstr(output,"EVT,OTA_REBOOT,ENTERING_BL"));

    /* 硬件光栅 ENG_BEGIN / ENG_ROW (B/G) / ENG_CONT / ENG_FIN / PRINT_ABORT 路由测试 */
    RasterEngine_Init();
    PrintControl_Init();
    AppBuzzer_Init();
    clear_output(); send_command(21,"ENG_BEGIN=9,2,90,300,4000,250,0");
    assert(strstr(output,"ACK,21,ENG_BEGIN,JOB=9,CAP=16,FREE=16,ST=BUF,X=0,Y=0,Z=0"));
    /* 首次 ENG_BEGIN 触发 0.5 s 短鸣，满 500 ms 静音 */
    AppBuzzer_Tick(1000U); assert(AppBuzzer_IsSounding() == 1U && AppBuzzer_GetCurrentFreqHz() == APP_BUZZER_SHORT_BEEP_FREQ_HZ);
    AppBuzzer_Tick(1500U); assert(AppBuzzer_IsSounding() == 0U);
    clear_output(); send_command(22,"ENG_ROW=9,1,10000,20000,150,8,0,G,048C");
    assert(strstr(output,"ACK,22,ENG_ROW,JOB=9,ROW=1,DONE_ROW=0,RCV=4,ACC=0,FREE=16"));
    clear_output(); send_command(23,"ENG_CONT=9,1,4,F840");
    assert(strstr(output,"ACK,23,ENG_CONT,JOB=9,ROW=1,DONE_ROW=1,RCV=8,ACC=1,FREE=15"));
    clear_output(); send_command(24,"ENG_ROW=9,2,10150,20000,150,8,1,B,A5");
    assert(strstr(output,"ACK,24,ENG_ROW,JOB=9,ROW=2,DONE_ROW=1,RCV=8,ACC=2,FREE=14"));
    clear_output(); send_command(25,"ENG_FIN=9");
    assert(strstr(output,"ACK,25,ENG_FIN,JOB=9,CLOSED=1"));
    clear_output(); send_command(26,"PRINT_STAT");
    assert(strstr(output,"ACK,26,PRINT_STAT,ST=RUN,JOB=9,ACC=2,"));
    clear_output(); send_command(27,"PRINT_ABORT");
    assert(strstr(output,"ACK,27,PRINT_ABORT,ST=ABORTED") && !RasterEngine_IsActive());
    AppBuzzer_Tick(1700U); assert(AppBuzzer_IsSounding() == 0U);

    /* MDRV 驱动诊断查询、细分切换、开/闭环模式切换与 SHZ 越界校验 */
    clear_output(); send_command(28,"Z_CFG=SHZ=4.9"); assert(strstr(output,"NAK,28,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(29,"Z_CFG=SHZ=30.5"); assert(strstr(output,"NAK,29,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(30,"MDRV");
    assert(strstr(output,"ACK,30,MDRV,M1CV=1,M1FW=125,M1HW=111,M1PM=2,M1MS=16,M1IP=1,M1OM=1000,M1LM=2000,M1PW=8,M2CV=1") && strlen(output) < HOST_FRAME_CAPACITY);
    clear_output(); send_command(31,"MDRV=MS=32,SAVE=0");
    assert(strstr(output,"ACK,31,MDRV,") && strstr(output,"M1MS=32") && strstr(output,"M2MS=32") && stub_drv_last_save==0U);
    clear_output(); send_command(32,"MDRV=MS=24");
    assert(strstr(output,"NAK,32,MDRV,3,MDRV_RANGE"));
    clear_output(); send_command(33,"MDRV=MODE=OPEN,OMA=1000,SAVE=0");
    assert(strstr(output,"ACK,33,MDRV,") && strstr(output,"M1PM=1") && strstr(output,"M1OM=1000") && strstr(output,"M2PM=1") && stub_drv_last_save==0U);
    clear_output(); send_command(34,"MDRV=MODE=OPEN,OMA=300");
    assert(strstr(output,"NAK,34,MDRV,3,MDRV_RANGE"));
    clear_output(); send_command(35,"MDRV=MODE=CLOSED,SAVE=0");
    assert(strstr(output,"ACK,35,MDRV,") && strstr(output,"M1PM=2") && strstr(output,"M2PM=2"));

    /* Y/D45/D135 硬件光栅 ENG_BEGIN 第 8 字段 scan_axis=1..3、非法轴(4)拒绝与行程越界拦截 */
    RasterEngine_Init();
    clear_output(); send_command(36,"ENG_BEGIN=11,2,90,300,4000,250,0,4");
    assert(strstr(output,"NAK,36,ENG_BEGIN,3,BAD_ENG_AXIS"));
    clear_output(); send_command(37,"ENG_BEGIN=11,2,90,300,4000,250,0,1");
    assert(strstr(output,"ACK,37,ENG_BEGIN,JOB=11,CAP=16,FREE=16"));
    clear_output(); send_command(38,"ENG_ROW=11,1,20000,250000,200,10,0,G,FFFFFFFFFF");
    assert(strstr(output,"ACK,38,ENG_ROW,JOB=11,ROW=1,DONE_ROW=1,RCV=10,ACC=1,FREE=15"));
    clear_output(); send_command(39,"ENG_ROW=11,2,179000,250000,200,10,0,G,FFFFFFFFFF");
    assert(strstr(output,"NAK,39,ENG_ROW,3,BAD_PRINT_ARG"));
    clear_output(); send_command(40,"ENG_ROW=11,2,20000,250200,200,10,1,G,FFFFFFFFFF");
    assert(strstr(output,"ACK,40,ENG_ROW,JOB=11,ROW=2,DONE_ROW=1,RCV=10,ACC=2,FREE=14"));
    clear_output(); send_command(41,"ENG_FIN=11");
    assert(strstr(output,"ACK,41,ENG_FIN,JOB=11,CLOSED=1"));
    clear_output(); send_command(42,"PRINT_ABORT");
    assert(strstr(output,"ACK,42,PRINT_ABORT,ST=ABORTED") && !RasterEngine_IsActive());

    /* RLAG 0.1 ms 连续相位延迟边界设置与越界拦截 */
    clear_output(); send_command(43,"Z_CFG=RLAG=0.0"); assert(strstr(output,"ACK,43,Z_CFG,") && strstr(output,"RLAG=0.0") && xy_oc_cfg.raster_lag_x10==0U);
    clear_output(); send_command(44,"Z_CFG=RLAG=25.5"); assert(strstr(output,"NAK,44,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(45,"Z_CFG=RLAG=-0.5"); assert(strstr(output,"NAK,45,Z_CFG,3,Z_CFG_RANGE"));

    /* 256 级 8-bit 真灰度 ('8') ENG_ROW / ENG_CONT 拼包与奇数半字节非法拦截 */
    RasterEngine_Init();
    clear_output(); send_command(46,"ENG_BEGIN=12,1,60,300,4000,0,0,1");
    assert(strstr(output,"ACK,46,ENG_BEGIN,JOB=12"));
    clear_output(); send_command(47,"ENG_ROW=12,1,20000,30000,100,4,0,8,001"); /* 奇数 hex 字符拒绝 */
    assert(strstr(output,"NAK,47,ENG_ROW,3,BAD_PRINT_ARG"));
    clear_output(); send_command(48,"ENG_ROW=12,1,20000,30000,100,4,0,8,002A");
    assert(strstr(output,"ACK,48,ENG_ROW,JOB=12,ROW=1,DONE_ROW=0,RCV=2,ACC=0,FREE=16"));
    clear_output(); send_command(49,"ENG_CONT=12,1,2,80FF");
    assert(strstr(output,"ACK,49,ENG_CONT,JOB=12,ROW=1,DONE_ROW=1,RCV=4,ACC=1,FREE=15"));
    clear_output(); send_command(50,"PRINT_ABORT");
    assert(strstr(output,"ACK,50,PRINT_ABORT,ST=ABORTED") && !RasterEngine_IsActive());

    /* RBL 0.00..3.00 mm 持久化双向回差设置、帧长上限与越界拦截 */
    clear_output(); send_command(51,"Z_CFG=RBL=0.00"); assert(strstr(output,"ACK,51,Z_CFG,") && strstr(output,"RBL=0.00") && xy_oc_cfg.raster_bl_um==0U);
    clear_output(); send_command(52,"Z_CFG=RBL=3.05"); assert(strstr(output,"NAK,52,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(53,"Z_CFG=RBL=-0.10"); assert(strstr(output,"NAK,53,Z_CFG,3,Z_CFG_RANGE"));
    clear_output(); send_command(54,"Z_CFG=RBL=0.42"); assert(strstr(output,"ACK,54,Z_CFG,") && strstr(output,"RBL=0.42") && xy_oc_cfg.raster_bl_um==420U && strlen(output) < HOST_FRAME_CAPACITY);

    /* 蜂鸣器 0.5 s 打印开始触发：幂等重试不重复鸣叫、PRINT_RESUME 不误鸣、PRINT_ABORT 立即静音 */
    PrintControl_Init();
    RasterEngine_Init();
    AppBuzzer_Init();
    clear_output(); send_command(55,"ENG_BEGIN=13,1,60,300,4000,0,0,0"); assert(strstr(output,"ACK,55,ENG_BEGIN,JOB=13"));
    AppBuzzer_Tick(2000U); assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(2500U); assert(AppBuzzer_IsSounding() == 0U);
    clear_output(); send_command(56,"ENG_BEGIN=13,1,60,300,4000,0,0,0"); assert(strstr(output,"ACK,56,ENG_BEGIN,JOB=13"));
    AppBuzzer_Tick(2600U); assert(AppBuzzer_IsSounding() == 0U);
    clear_output(); send_command(57,"PRINT_ABORT"); assert(strstr(output,"ACK,57,PRINT_ABORT,ST=ABORTED"));

    clear_output(); send_command(58,"PRINT_BEGIN=14,1,100"); assert(strstr(output,"ACK,58,PRINT_BEGIN,JOB=14"));
    clear_output(); send_command(59,"PRINT_SEG=14,1,10000,0,0,40000,500,1"); assert(strstr(output,"ACK,59,PRINT_SEG,JOB=14"));
    clear_output(); send_command(60,"PRINT_START=14"); assert(strstr(output,"ACK,60,PRINT_START,JOB=14,ST=RUN"));
    AppBuzzer_Tick(3000U); assert(AppBuzzer_IsSounding() == 1U);
    clear_output(); send_command(61,"PRINT_ABORT"); assert(strstr(output,"ACK,61,PRINT_ABORT,ST=ABORTED"));
    AppBuzzer_Tick(3025U); assert(AppBuzzer_IsSounding() == 0U); /* 中止打印立刻静音 */

    clear_output(); send_command(62,"PRINT_BEGIN=15,1,100"); assert(strstr(output,"ACK,62,PRINT_BEGIN,JOB=15"));
    clear_output(); send_command(63,"PRINT_SEG=15,1,10000,0,0,40000,500,1"); assert(strstr(output,"ACK,63,PRINT_SEG,JOB=15"));
    clear_output(); send_command(64,"PRINT_START=15"); assert(strstr(output,"ACK,64,PRINT_START,JOB=15,ST=RUN"));
    AppBuzzer_Tick(4000U); assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(4500U); assert(AppBuzzer_IsSounding() == 0U);
    clear_output(); send_command(65,"PRINT_START=15"); assert(strstr(output,"ACK,65,PRINT_START,JOB=15,ST=RUN"));
    AppBuzzer_Tick(4600U); assert(AppBuzzer_IsSounding() == 0U); /* 幂等重发不重鸣 */
    clear_output(); send_command(66,"PRINT_PAUSE=15"); assert(strstr(output,"ACK,66,PRINT_PAUSE,JOB=15"));
    PrintControl_Tick(4610U);
    PrintControl_Tick(4620U);
    clear_output(); send_command(67,"PRINT_RESUME=15"); assert(strstr(output,"ACK,67,PRINT_RESUME,JOB=15,ST=RUN"));
    AppBuzzer_Tick(4700U); assert(AppBuzzer_IsSounding() == 0U); /* 暂停后恢复不误鸣 */
    clear_output(); send_command(68,"PRINT_ABORT"); assert(strstr(output,"ACK,68,PRINT_ABORT,ST=ABORTED"));

    /* D45 (scan_axis=2) 与 D135 (scan_axis=3) 256 级斜向扫描会话放行与越界拦截 */
    RasterEngine_Init();
    clear_output(); send_command(69,"ENG_BEGIN=16,1,60,300,4000,0,0,2");
    assert(strstr(output,"ACK,69,ENG_BEGIN,JOB=16"));
    clear_output(); send_command(70,"ENG_ROW=16,1,179000,10000,500,8,0,8,0020406080A0C0FF");
    assert(strstr(output,"NAK,70,ENG_ROW,3,BAD_PRINT_ARG"));
    clear_output(); send_command(71,"ENG_ROW=16,1,20000,10000,500,4,0,8,104080FF");
    assert(strstr(output,"ACK,71,ENG_ROW,JOB=16,ROW=1,DONE_ROW=1,RCV=4,ACC=1,FREE=15"));
    clear_output(); send_command(72,"PRINT_ABORT");
    assert(strstr(output,"ACK,72,PRINT_ABORT,ST=ABORTED") && !RasterEngine_IsActive());

    RasterEngine_Init();
    clear_output(); send_command(73,"ENG_BEGIN=17,1,60,300,4000,0,0,3");
    assert(strstr(output,"ACK,73,ENG_BEGIN,JOB=17"));
    clear_output(); send_command(74,"ENG_ROW=17,1,1000,10000,500,8,0,8,0020406080A0C0FF");
    assert(strstr(output,"NAK,74,ENG_ROW,3,BAD_PRINT_ARG"));
    clear_output(); send_command(75,"ENG_ROW=17,1,30000,10000,500,4,1,8,104080FF");
    assert(strstr(output,"ACK,75,ENG_ROW,JOB=17,ROW=1,DONE_ROW=1,RCV=4,ACC=1,FREE=15"));
    clear_output(); send_command(76,"PRINT_ABORT");
    assert(strstr(output,"ACK,76,PRINT_ABORT,ST=ABORTED") && !RasterEngine_IsActive());

    /* 打印任务级会话 JOB=START/END/ABORT：整任务仅开始/结束各响 1 声，中途多对象 ENG_BEGIN/PRINT_START 不重复鸣叫且灯效锁定 JOB */
    PrintControl_Init();
    RasterEngine_Init();
    AppBuzzer_Init();
    AppRgb_Init();
    clear_output(); send_command(77,"JOB=BAD");
    assert(strstr(output,"NAK,77,JOB,3,EXPECT_START_END_ABORT"));
    clear_output(); send_command(78,"JOB=START");
    assert(strstr(output,"ACK,78,JOB,ST=START") && HostLink_IsJobSessionActive() == 1U && AppRgb_IsJobActive() == 1U);
    AppBuzzer_Tick(5000U); assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(5500U); assert(AppBuzzer_IsSounding() == 0U);
    /* 任务内依次执行光栅 + 矢量两个对象：均不得重复触发蜂鸣器 */
    clear_output(); send_command(79,"ENG_BEGIN=18,1,60,300,4000,0,0,0");
    assert(strstr(output,"ACK,79,ENG_BEGIN,JOB=18"));
    AppBuzzer_Tick(5600U); assert(AppBuzzer_IsSounding() == 0U);
    RasterEngine_Init();
    clear_output(); send_command(80,"PRINT_BEGIN=19,1,100");
    assert(strstr(output,"ACK,80,PRINT_BEGIN,JOB=19"));
    clear_output(); send_command(81,"PRINT_SEG=19,1,10000,0,0,40000,500,1");
    assert(strstr(output,"ACK,81,PRINT_SEG,JOB=19"));
    clear_output(); send_command(82,"PRINT_START=19");
    assert(strstr(output,"ACK,82,PRINT_START,JOB=19,ST=RUN"));
    AppBuzzer_Tick(5700U); assert(AppBuzzer_IsSounding() == 0U);
    {
        AppRgbSnapshot_t rs;
        AppRgb_GetSnapshot(&rs);
        assert(rs.override_state == APP_RGB_OVR_JOB);
    }
    PrintControl_Init();
    /* 整任务结束：JOB=END 触发唯一一次 0.5 s 完成短鸣，并退出 JOB 灯光锁定 */
    clear_output(); send_command(83,"JOB=END");
    assert(strstr(output,"ACK,83,JOB,ST=END") && HostLink_IsJobSessionActive() == 0U && AppRgb_IsJobActive() == 0U);
    AppBuzzer_Tick(6000U); assert(AppBuzzer_IsSounding() == 1U);
    AppBuzzer_Tick(6500U); assert(AppBuzzer_IsSounding() == 0U);
    /* 重复 JOB=END 不二次鸣叫 */
    clear_output(); send_command(84,"JOB=END");
    assert(strstr(output,"ACK,84,JOB,ST=END"));
    AppBuzzer_Tick(6600U); assert(AppBuzzer_IsSounding() == 0U);
    /* JOB=ABORT 立即静音并退出作业态 */
    clear_output(); send_command(85,"JOB=START");
    AppBuzzer_Tick(7000U); assert(AppBuzzer_IsSounding() == 1U);
    clear_output(); send_command(86,"JOB=ABORT");
    assert(strstr(output,"ACK,86,JOB,ST=ABORT") && HostLink_IsJobSessionActive() == 0U && AppRgb_IsJobActive() == 0U);
    AppBuzzer_Tick(7025U); assert(AppBuzzer_IsSounding() == 0U);

    /* 阶段 M2：遥测帧 SHT4x 相对湿度 RH 字段格式、边界钳位、故障 NA 与极限帧长验证 */
    Telemetry_Init();
    memset(&sim_snap, 0, sizeof(sim_snap));
    sim_snap.state_code = "IDLE";
    /* 1. 传感器有效读数（24.6°C / 48.5%RH） */
    sim_sht.valid = 1U;
    sim_sht.temp_deci_c = 246;
    sim_sht.rh_deci_pct = 485;
    clear_output();
    Telemetry_ForceSendNow();
    assert(strstr(output, "TEL,") && strstr(output, ",TEMP=24.6,") && strstr(output, ",RH=48.5*") && strlen(output) < HOST_FRAME_CAPACITY);

    /* 2. 边界值：0.0%、100.0% 及异常越界自动钳位到 [0.0, 100.0] */
    sim_sht.temp_deci_c = -52;
    sim_sht.rh_deci_pct = -15;
    clear_output();
    Telemetry_ForceSendNow();
    assert(strstr(output, ",TEMP=-5.2,") && strstr(output, ",RH=0.0*") && strlen(output) < HOST_FRAME_CAPACITY);

    sim_sht.rh_deci_pct = 1234;
    clear_output();
    Telemetry_ForceSendNow();
    assert(strstr(output, ",RH=100.0*") && strlen(output) < HOST_FRAME_CAPACITY);

    /* 3. 传感器故障/未连接：TEMP=NA, RH=NA */
    sim_sht.valid = 0U;
    clear_output();
    Telemetry_ForceSendNow();
    assert(strstr(output, ",TEMP=NA,") && strstr(output, ",RH=NA*") && strlen(output) < HOST_FRAME_CAPACITY);

    /* 4. 极限打印运行态超长字段校验：保证整帧严格 < HOST_FRAME_CAPACITY (320 B) */
    sim_sht.valid = 1U;
    sim_sht.temp_deci_c = -400;
    sim_sht.rh_deci_pct = 1000;
    sim_snap.x_mm = 280.0f;
    sim_snap.y_mm = 180.0f;
    sim_snap.z_turns = -4.7f;
    sim_snap.z_mm = -56.0f;
    sim_snap.z_current_valid = 1U;
    sim_snap.z_current_ma = 1000U;
    sim_snap.z_probe_valid = 1U;
    sim_snap.z_probe_mm = -56.0f;
    sim_snap.m1_current_valid = 1U;
    sim_snap.m1_current_ma = 1000U;
    sim_snap.m2_current_valid = 1U;
    sim_snap.m2_current_ma = 1000U;
    sim_snap.state_code = "PRINT_RUN";
    sim_snap.print_state = (uint8_t)PRINT_STATE_RUNNING;
    sim_snap.print_job_id = 999999UL;
    sim_snap.print_accepted = 999999UL;
    sim_snap.print_completed = 999999UL;
    sim_snap.print_queue_free = 64UL;
    sim_snap.aim_active = 1U;
    clear_output();
    Telemetry_ForceSendNow();
    assert(strstr(output, "PR=RUN,PJ=999999,PA=999999,PC=999999,PF=64,AIM=1,RH=100.0*") && strlen(output) < HOST_FRAME_CAPACITY);

    /* INFO 宣告 PVER=3 且帧长严格 < HOST_FRAME_CAPACITY；PRINT_MIN_PWR 逐层切换底限协议与边界拦截验证 */
    clear_output(); send_command(87, "INFO");
    assert(strstr(output, "PVER=3") && strlen(output) < HOST_FRAME_CAPACITY);
    PrintControl_Init();
    clear_output(); send_command(88, "PRINT_MIN_PWR=20,260");
    assert(strstr(output, "NAK,88,PRINT_MIN_PWR,5,BAD_STATE"));
    clear_output(); send_command(89, "PRINT_BEGIN=20,2,260");
    assert(strstr(output, "ACK,89,PRINT_BEGIN,JOB=20"));
    clear_output(); send_command(90, "PRINT_MIN_PWR=20,1001");
    assert(strstr(output, "NAK,90,PRINT_MIN_PWR,3,BAD_MIN_PWR"));
    clear_output(); send_command(91, "PRINT_MIN_PWR=99,180");
    assert(strstr(output, "NAK,91,PRINT_MIN_PWR,3,SEG_CONFLICT"));
    clear_output(); send_command(92, "PRINT_MIN_PWR=20,0");
    assert(strstr(output, "ACK,92,PRINT_MIN_PWR,JOB=20,MIN=0"));
    clear_output(); send_command(93, "PRINT_ABORT");
    assert(strstr(output, "ACK,93,PRINT_ABORT,ST=ABORTED"));

    puts("host_link: CRC, fragmentation, timeout, overflow, retries, sequence conflicts, strict arguments, AIM/Z_GOTO/PRINT_*/PRINT_MIN_PWR/ENG_*/JOB/MDRV/SHZ/RLAG/RBL, telemetry RH & OTA abort passed");
    return 0;
}
