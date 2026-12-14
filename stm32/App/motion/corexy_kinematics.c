/**
  ******************************************************************************
  * @file    corexy_kinematics.c
  * @brief   CoreXY 正交坐标映射、磁编码器绝对脉冲环与双电机协同驱动实现
  ******************************************************************************
  */

#include "corexy_kinematics.h"
#include "app_config.h"
#include "bsp_uart_bus.h"
#include "emm42_motor.h"
#include <math.h>
#include <string.h>

static CoreXYKinState_t s_kin;
static uint32_t         s_last_tx_ms;
static uint8_t          s_has_tx_ts;

void CoreXYKin_Init(void)
{
    memset(&s_kin, 0, sizeof(s_kin));
    s_last_tx_ms = 0U;
    s_has_tx_ts  = 0U;
}

CoreXYKinState_t *CoreXYKin_GetStateMut(void)
{
    return &s_kin;
}

const CoreXYKinState_t *CoreXYKin_GetState(void)
{
    return &s_kin;
}

int32_t CoreXYKin_RoundToInt32(float val)
{
    return (val >= 0.0f) ? (int32_t)(val + 0.5f) : (int32_t)(val - 0.5f);
}

CoordHoldDir_t CoreXYKin_NearestOctant(float ux, float uy)
{
    if ((fabsf(ux) < 0.05f) && (fabsf(uy) < 0.05f))
    {
        return COORD_HOLD_NONE;
    }

    float deg = atan2f(uy, ux) * (180.0f / MATH_PI_F);
    if (deg < 0.0f)
    {
        deg += 360.0f;
    }

    uint8_t idx = (uint8_t)(((int32_t)(deg + 22.5f) / 45) & 7);
    static const CoordHoldDir_t k_oct[8] = {
        COORD_HOLD_RIGHT, COORD_HOLD_DR, COORD_HOLD_DOWN, COORD_HOLD_DL,
        COORD_HOLD_LEFT,  COORD_HOLD_UL, COORD_HOLD_UP,   COORD_HOLD_UR
    };
    return k_oct[idx];
}

void CoreXYKin_DirToUnitVec(CoordHoldDir_t dir, float rem_ux, float rem_uy,
                            float *out_ux, float *out_uy)
{
    const float diag = 0.70710678f;
    switch (dir)
    {
    case COORD_HOLD_UP:
        *out_ux =  0.0f; *out_uy = -1.0f;
        break;
    case COORD_HOLD_DOWN:
        *out_ux =  0.0f; *out_uy =  1.0f;
        break;
    case COORD_HOLD_LEFT:
        *out_ux = -1.0f; *out_uy =  0.0f;
        break;
    case COORD_HOLD_RIGHT:
        *out_ux =  1.0f; *out_uy =  0.0f;
        break;
    case COORD_HOLD_UL:
        *out_ux = -diag; *out_uy = -diag;
        break;
    case COORD_HOLD_UR:
        *out_ux =  diag; *out_uy = -diag;
        break;
    case COORD_HOLD_DL:
        *out_ux = -diag; *out_uy =  diag;
        break;
    case COORD_HOLD_DR:
        *out_ux =  diag; *out_uy =  diag;
        break;
    case COORD_HOLD_VEC:
        *out_ux = rem_ux;
        *out_uy = rem_uy;
        break;
    default:
        *out_ux = 0.0f;
        *out_uy = 0.0f;
        break;
    }
}

uint8_t CoreXYKin_CheckCoordDispChanged(void)
{
    int32_t disp_x10 = CoreXYKin_RoundToInt32(s_kin.cur_x_mm * 10.0f);
    int32_t disp_y10 = CoreXYKin_RoundToInt32(s_kin.cur_y_mm * 10.0f);
    if ((disp_x10 != s_kin.last_disp_x_mm10) || (disp_y10 != s_kin.last_disp_y_mm10))
    {
        s_kin.last_disp_x_mm10 = disp_x10;
        s_kin.last_disp_y_mm10 = disp_y10;
        return 1U;
    }
    return 0U;
}

static void CalcTargetPulses(float rel_x_mm, float rel_y_mm,
                             int32_t *out_p1, int32_t *out_p2)
{
    /* 依据 COREXY_INVERT_X / COREXY_INVERT_Y 统一映射工作台正交位移到双电机绝对脉冲：
     * COREXY_INVERT_X=1, COREXY_INVERT_Y=0 时：
     *   右(+X): M1=-1, M2=-1 | 左(-X): M1=+1, M2=+1
     *   下(+Y): M1=-1, M2=+1 | 上(-Y): M1=+1, M2=-1
     */
    float eff_x = (COREXY_INVERT_X != 0U) ? (-rel_x_mm) : rel_x_mm;
    float eff_y = (COREXY_INVERT_Y != 0U) ? (-rel_y_mm) : rel_y_mm;

    uint32_t ppr1 = Emm42Motor_GetPulsesPerRev(MOTOR_1);
    uint32_t ppr2 = Emm42Motor_GetPulsesPerRev(MOTOR_2);

    *out_p1 = CoreXYKin_RoundToInt32(((eff_x - eff_y) / COREXY_BELT_MM_PER_REV) * (float)ppr1);
    *out_p2 = CoreXYKin_RoundToInt32(((eff_x + eff_y) / COREXY_BELT_MM_PER_REV) * (float)ppr2);
}

void CoreXYKin_SyncCmdAbsPulsesToCurrent(void)
{
    float rel_x_mm = s_kin.cur_x_mm - s_kin.abs_anchor_x_mm;
    float rel_y_mm = s_kin.cur_y_mm - s_kin.abs_anchor_y_mm;

    CalcTargetPulses(rel_x_mm, rel_y_mm,
                     &s_kin.last_cmd_abs_p[MOTOR_1],
                     &s_kin.last_cmd_abs_p[MOTOR_2]);
}

void CoreXYKin_SyncZeroAnchorHere(void)
{
    uint32_t now = HAL_GetTick();
    (void)BspUart_FlushTx(BSP_UART_M1, 5U);
    (void)BspUart_FlushTx(BSP_UART_M2, 5U);
    if ((s_has_tx_ts != 0U) && ((uint32_t)(now - s_last_tx_ms) < 3U))
    {
        /* 与前序 0x27 / 0xF3 / 0xFE 保留 >=3 ms 串口 IDLE 间隙，防止 0x0A 粘包被驱动丢弃 */
        HAL_Delay(3U);
    }
    HAL_StatusTypeDef r1 = Emm42Motor_ClearPosition(MOTOR_1);
    HAL_StatusTypeDef r2 = Emm42Motor_ClearPosition(MOTOR_2);
    (void)BspUart_FlushTx(BSP_UART_M1, 5U);
    (void)BspUart_FlushTx(BSP_UART_M2, 5U);
    s_last_tx_ms = HAL_GetTick();
    s_has_tx_ts  = 1U;
    if ((r1 == HAL_OK) && (r2 == HAL_OK))
    {
        s_kin.abs_anchor_x_mm         = s_kin.cur_x_mm;
        s_kin.abs_anchor_y_mm         = s_kin.cur_y_mm;
        s_kin.last_cmd_abs_p[MOTOR_1] = 0;
        s_kin.last_cmd_abs_p[MOTOR_2] = 0;
        s_kin.reanchor_after_estop_ms = 0U;
    }
}

void CoreXYKin_ScheduleReanchorAfterEstop(uint32_t now)
{
    s_kin.reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
}

void CoreXYKin_ClearPendingReanchor(void)
{
    s_kin.reanchor_after_estop_ms = 0U;
}

void CoreXYKin_ProcessPendingReanchor(uint32_t now, uint8_t system_is_idle)
{
    if ((s_kin.reanchor_after_estop_ms != 0U) &&
        (system_is_idle != 0U) &&
        ((int32_t)(now - s_kin.reanchor_after_estop_ms) >= 0))
    {
        /* 仅当尚未标定任何限位时重锚定；若已标定零点则保留硬件编码器真实 (0,0) 基准 */
        if ((s_kin.x_homed_ok == 0U) && (s_kin.y_homed_ok == 0U))
        {
            CoreXYKin_SyncZeroAnchorHere();
        }
        else
        {
            CoreXYKin_SyncCmdAbsPulsesToCurrent();
            s_kin.reanchor_after_estop_ms = 0U;
        }
    }
}

HAL_StatusTypeDef CoreXYKin_MoveToAbsTargetMM(float target_x_mm, float target_y_mm,
                                              uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    float rel_x_mm = target_x_mm - s_kin.abs_anchor_x_mm;
    float rel_y_mm = target_y_mm - s_kin.abs_anchor_y_mm;

    int32_t target_p1 = 0;
    int32_t target_p2 = 0;
    CalcTargetPulses(rel_x_mm, rel_y_mm, &target_p1, &target_p2);

    int32_t  dp1     = target_p1 - s_kin.last_cmd_abs_p[MOTOR_1];
    int32_t  dp2     = target_p2 - s_kin.last_cmd_abs_p[MOTOR_2];
    uint32_t abs_dp1 = (dp1 >= 0) ? (uint32_t)dp1 : (uint32_t)(-dp1);
    uint32_t abs_dp2 = (dp2 >= 0) ? (uint32_t)dp2 : (uint32_t)(-dp2);

    uint16_t rpm1 = rpm;
    uint16_t rpm2 = rpm;
    if ((abs_dp1 > 0U) && (abs_dp2 > 0U))
    {
        if (abs_dp1 > abs_dp2)
        {
            rpm2 = (uint16_t)((((float)rpm * (float)abs_dp2) / (float)abs_dp1) + 0.5f);
            if (rpm2 == 0U) rpm2 = 1U;
        }
        else if (abs_dp2 > abs_dp1)
        {
            rpm1 = (uint16_t)((((float)rpm * (float)abs_dp1) / (float)abs_dp2) + 0.5f);
            if (rpm1 == 0U) rpm1 = 1U;
        }
    }

    uint8_t  dir1 = (target_p1 > 0) ? 1U : 0U;
    uint8_t  dir2 = (target_p2 > 0) ? 1U : 0U;
    uint32_t mag1 = (target_p1 >= 0) ? (uint32_t)target_p1 : (uint32_t)(-target_p1);
    uint32_t mag2 = (target_p2 >= 0) ? (uint32_t)target_p2 : (uint32_t)(-target_p2);

    HAL_StatusTypeDef r1 = HAL_OK;
    HAL_StatusTypeDef r2 = HAL_OK;
    uint8_t sent_any     = 0U;

    if ((force_send != 0U) || (abs_dp1 > 0U))
    {
        r1 = Emm42Motor_MovePulses(MOTOR_1, dir1, rpm1, acc, mag1, 1U);
        if (r1 == HAL_OK)
        {
            s_kin.last_cmd_abs_p[MOTOR_1] = target_p1;
            sent_any                      = 1U;
        }
    }

    if ((force_send != 0U) || (abs_dp2 > 0U))
    {
        r2 = Emm42Motor_MovePulses(MOTOR_2, dir2, rpm2, acc, mag2, 1U);
        if (r2 == HAL_OK)
        {
            s_kin.last_cmd_abs_p[MOTOR_2] = target_p2;
            sent_any                      = 1U;
        }
    }

    if (sent_any != 0U)
    {
        s_last_tx_ms = HAL_GetTick();
        s_has_tx_ts  = 1U;
    }

    return ((r1 == HAL_OK) && (r2 == HAL_OK)) ? HAL_OK : HAL_ERROR;
}

HAL_StatusTypeDef CoreXYKin_MoveToAbsCurrentMM(uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    return CoreXYKin_MoveToAbsTargetMM(s_kin.cur_x_mm, s_kin.cur_y_mm, rpm, acc, force_send);
}

void CoreXYKin_NoteTx(uint32_t now)
{
    s_last_tx_ms = now;
    s_has_tx_ts  = 1U;
}

uint8_t CoreXYKin_HasTxTimestamp(void)
{
    return s_has_tx_ts;
}

uint32_t CoreXYKin_GetLastTxMs(void)
{
    return s_last_tx_ms;
}

HAL_StatusTypeDef CoreXYKin_DualMoveAngleDeg(uint8_t dir1, float angle1_deg,
                                             uint8_t dir2, float angle2_deg,
                                             uint16_t rpm, uint8_t acc)
{
    HAL_StatusTypeDef r1 = HAL_OK;
    HAL_StatusTypeDef r2 = HAL_OK;

    if (angle1_deg > 0.0f)
    {
        r1 = Emm42Motor_MoveAngleDeg(MOTOR_1, dir1, angle1_deg, rpm, acc, 0U);
    }
    if (angle2_deg > 0.0f)
    {
        r2 = Emm42Motor_MoveAngleDeg(MOTOR_2, dir2, angle2_deg, rpm, acc, 0U);
    }

    return ((r1 == HAL_OK) && (r2 == HAL_OK)) ? HAL_OK : HAL_ERROR;
}
