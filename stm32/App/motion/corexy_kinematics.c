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
static uint32_t         s_last_curve_move_ms;

void CoreXYKin_Init(void)
{
    memset(&s_kin, 0, sizeof(s_kin));
    s_last_tx_ms         = 0U;
    s_has_tx_ts          = 0U;
    s_last_curve_move_ms = 0U;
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

float CoreXYKin_MotorSpeedScale(float ux, float uy)
{
    float s1 = fabsf(ux - uy);
    float s2 = fabsf(ux + uy);
    float s  = (s1 > s2) ? s1 : s2;
    return (s > 0.01f) ? s : 1.0f;
}

uint32_t CoreXYKin_CalcCurveMoveTimeMs(float motor_dist_mm, uint16_t dom_rpm, uint8_t acc)
{
    if ((motor_dist_mm <= 0.0f) || (dom_rpm == 0U))
    {
        return 0U;
    }
    float v_mm_ms = ((float)dom_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
    float total_ms;
    if (acc == 0U)
    {
        total_ms = motor_dist_mm / v_mm_ms;
    }
    else
    {
        float t_acc_ms = (float)(256U - (uint32_t)acc) * 0.05f * (float)dom_rpm;
        if (motor_dist_mm >= (v_mm_ms * t_acc_ms))
        {
            total_ms = (motor_dist_mm / v_mm_ms) + t_acc_ms;
        }
        else
        {
            total_ms = 2.0f * sqrtf((motor_dist_mm * t_acc_ms) / v_mm_ms);
        }
    }
    return (uint32_t)(total_ms + 0.999f);
}

void CoreXYKin_EvalCurveState(float elapsed_ms, float total_dist_mm, float total_ms,
                              float cruise_v_mms, float t_acc_ms,
                              float *out_dist_mm, float *out_vel_mms)
{
    if ((total_dist_mm <= 0.0f) || (total_ms <= 0.0f) || (cruise_v_mms <= 0.0f))
    {
        if (out_dist_mm != NULL) *out_dist_mm = total_dist_mm;
        if (out_vel_mms != NULL) *out_vel_mms = 0.0f;
        return;
    }
    if (elapsed_ms <= 0.0f)
    {
        if (out_dist_mm != NULL) *out_dist_mm = 0.0f;
        if (out_vel_mms != NULL) *out_vel_mms = (t_acc_ms <= 0.01f) ? cruise_v_mms : 0.0f;
        return;
    }
    if (elapsed_ms >= total_ms)
    {
        if (out_dist_mm != NULL) *out_dist_mm = total_dist_mm;
        if (out_vel_mms != NULL) *out_vel_mms = 0.0f;
        return;
    }

    float v_mm_ms = cruise_v_mms * 0.001f;
    float dist    = 0.0f;
    float vel_mms = 0.0f;

    if (t_acc_ms <= 0.01f)
    {
        dist    = v_mm_ms * elapsed_ms;
        vel_mms = cruise_v_mms;
    }
    else
    {
        float half_t = 0.5f * total_ms;
        float a_mm_ms2 = v_mm_ms / t_acc_ms; /* mm / ms^2 */
        if (t_acc_ms >= half_t)
        {
            /* 三角加减速剖面（短段未达巡航即减速） */
            if (elapsed_ms <= half_t)
            {
                dist    = 0.5f * a_mm_ms2 * elapsed_ms * elapsed_ms;
                vel_mms = (a_mm_ms2 * elapsed_ms) * 1000.0f;
            }
            else
            {
                float tr = total_ms - elapsed_ms;
                dist    = total_dist_mm - (0.5f * a_mm_ms2 * tr * tr);
                vel_mms = (a_mm_ms2 * tr) * 1000.0f;
            }
        }
        else
        {
            /* 标准梯形加减速剖面：匀加速 -> 恒速巡航 -> 匀减速 */
            if (elapsed_ms <= t_acc_ms)
            {
                dist    = 0.5f * a_mm_ms2 * elapsed_ms * elapsed_ms;
                vel_mms = (a_mm_ms2 * elapsed_ms) * 1000.0f;
            }
            else if (elapsed_ms >= (total_ms - t_acc_ms))
            {
                float tr = total_ms - elapsed_ms;
                dist    = total_dist_mm - (0.5f * a_mm_ms2 * tr * tr);
                vel_mms = (a_mm_ms2 * tr) * 1000.0f;
            }
            else
            {
                float d_acc = 0.5f * v_mm_ms * t_acc_ms;
                dist    = d_acc + (v_mm_ms * (elapsed_ms - t_acc_ms));
                vel_mms = cruise_v_mms;
            }
        }
    }

    if (dist < 0.0f) dist = 0.0f;
    if (dist > total_dist_mm) dist = total_dist_mm;
    if (vel_mms < 0.0f) vel_mms = 0.0f;
    if (vel_mms > cruise_v_mms) vel_mms = cruise_v_mms;

    if (out_dist_mm != NULL) *out_dist_mm = dist;
    if (out_vel_mms != NULL) *out_vel_mms = vel_mms;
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
    /* Klipper [skew_correction] 风格 XY 正交斜切软件补偿：
     *   当物理机器打印件沿左下↔右上 (BD>AC) 拉长、左上内角 TL>90° 时，skew_xy = +tan(Δθ) > 0；
     *   在 +Y 向下移动时反向叠加 +skew_xy * rel_y_mm 的 X 补偿，抵消机械平行四边形斜切。
     *   已校准原点时严格钳位补偿后物理 X ∈ [0, COREXY_MAX_X_MM]，绝不越界撞限位。
     */
    float comp_rel_x = rel_x_mm;
    if ((s_kin.skew_bypass == 0U) && (fabsf(s_kin.skew_xy) > 1e-6f))
    {
        comp_rel_x = rel_x_mm + (s_kin.skew_xy * rel_y_mm);
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
        if (s_kin.x_homed_ok != 0U)
        {
            float phys_x = s_kin.abs_anchor_x_mm + comp_rel_x;
            if (phys_x < 0.0f)
            {
                comp_rel_x = -s_kin.abs_anchor_x_mm;
            }
            else if (phys_x > COREXY_MAX_X_MM)
            {
                comp_rel_x = COREXY_MAX_X_MM - s_kin.abs_anchor_x_mm;
            }
        }
#endif
    }

    /* 依据 COREXY_INVERT_X / COREXY_INVERT_Y 统一映射工作台正交位移到双电机绝对脉冲：
     * COREXY_INVERT_X=1, COREXY_INVERT_Y=0 时：
     *   右(+X): M1=-1, M2=-1 | 左(-X): M1=+1, M2=+1
     *   下(+Y): M1=-1, M2=+1 | 上(-Y): M1=+1, M2=-1
     */
    float eff_x = (COREXY_INVERT_X != 0U) ? (-comp_rel_x) : comp_rel_x;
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
    uint8_t  acc1 = acc;
    uint8_t  acc2 = acc;
    if ((abs_dp1 > 0U) && (abs_dp2 > 0U))
    {
        if (abs_dp1 > abs_dp2)
        {
            float rpm2_f = ((float)rpm * (float)abs_dp2) / (float)abs_dp1;
            /* 极低从轴转速 (<6 RPM，常见于 45°/135° 斜线叠加微小 skew_xy 补偿时约 1.1~1.5 RPM)：
             * 向下四舍五入为 1 RPM 会使从轴耗时暴涨近 50%、在主轴已停稳于图案边缘后仍独自蠕动拖延关光；
             * 改为 ceilf 向上取整确保从轴不晚于主轴完成，彻底消除 45° 边缘停顿烧穿。 */
            rpm2 = (rpm2_f < 6.0f) ? (uint16_t)ceilf(rpm2_f) : (uint16_t)(rpm2_f + 0.5f);
            if (rpm2 == 0U) rpm2 = 1U;
            if (rpm2 > rpm) rpm2 = rpm;
            if (acc > 0U)
            {
                /* 同步从电机加速斜率使 (256-acc2)*rpm2 == (256-acc1)*rpm1，保证任意斜角直线在加减速段不弯弧 */
                float delta2 = ((float)(256U - (uint32_t)acc) * (float)rpm1) / (float)rpm2;
                int32_t a2   = 256 - (int32_t)(delta2 + 0.5f);
                if (a2 < 1)   a2 = 1;
                if (a2 > 255) a2 = 255;
                acc2 = (uint8_t)a2;
            }
        }
        else if (abs_dp2 > abs_dp1)
        {
            float rpm1_f = ((float)rpm * (float)abs_dp1) / (float)abs_dp2;
            rpm1 = (rpm1_f < 6.0f) ? (uint16_t)ceilf(rpm1_f) : (uint16_t)(rpm1_f + 0.5f);
            if (rpm1 == 0U) rpm1 = 1U;
            if (rpm1 > rpm) rpm1 = rpm;
            if (acc > 0U)
            {
                float delta1 = ((float)(256U - (uint32_t)acc) * (float)rpm2) / (float)rpm1;
                int32_t a1   = 256 - (int32_t)(delta1 + 0.5f);
                if (a1 < 1)   a1 = 1;
                if (a1 > 255) a1 = 255;
                acc1 = (uint8_t)a1;
            }
        }
    }

    /* 精确同步双电机真实曲线最大耗时 max(t_m1, t_m2)：涵盖 skew_xy 正交斜切补偿与从电机整数 RPM 舍入造成的实际加长 */
    {
        uint32_t ppr1 = Emm42Motor_GetPulsesPerRev(MOTOR_1);
        uint32_t ppr2 = Emm42Motor_GetPulsesPerRev(MOTOR_2);
        float d1_mm = (ppr1 > 0U) ? (((float)abs_dp1 / (float)ppr1) * COREXY_BELT_MM_PER_REV) : 0.0f;
        float d2_mm = (ppr2 > 0U) ? (((float)abs_dp2 / (float)ppr2) * COREXY_BELT_MM_PER_REV) : 0.0f;
        uint32_t t1_ms = (abs_dp1 > 0U) ? CoreXYKin_CalcCurveMoveTimeMs(d1_mm, rpm1, acc1) : 0U;
        uint32_t t2_ms = (abs_dp2 > 0U) ? CoreXYKin_CalcCurveMoveTimeMs(d2_mm, rpm2, acc2) : 0U;
        s_last_curve_move_ms = (t1_ms >= t2_ms) ? t1_ms : t2_ms;
    }

    uint8_t  dir1 = (target_p1 > 0) ? 1U : 0U;
    uint8_t  dir2 = (target_p2 > 0) ? 1U : 0U;
    uint32_t mag1 = (target_p1 >= 0) ? (uint32_t)target_p1 : (uint32_t)(-target_p1);
    uint32_t mag2 = (target_p2 >= 0) ? (uint32_t)target_p2 : (uint32_t)(-target_p2);

    HAL_StatusTypeDef r1 = HAL_OK;
    HAL_StatusTypeDef r2 = HAL_OK;
    uint8_t send1 = ((force_send != 0U) || (abs_dp1 > 0U)) ? 1U : 0U;
    uint8_t send2 = ((force_send != 0U) || (abs_dp2 > 0U)) ? 1U : 0U;
    uint8_t queued1 = 0U;
    uint8_t queued2 = 0U;

    /* 单次强制下发 0xFD 前保证与前序 0x3A/0x27 帧间存在 >=3 ms 纯串口 IDLE 间隙，物理级杜绝 Emm42 粘包丢帧 */
    if ((force_send != 0U) && ((send1 != 0U) || (send2 != 0U)))
    {
        uint8_t need_idle_gap = 0U;
        if ((BspUart_IsTxReady(BSP_UART_M1) == 0U) || (BspUart_IsTxReady(BSP_UART_M2) == 0U))
        {
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            need_idle_gap = 1U;
        }
        else if ((s_has_tx_ts != 0U) && ((uint32_t)(HAL_GetTick() - s_last_tx_ms) < 3U))
        {
            need_idle_gap = 1U;
        }
        if (need_idle_gap != 0U)
        {
            HAL_Delay(3U);
        }
    }

    /* 先将双电机 0xFD 帧装入各自串口环，再由 BspUart_KickDualTx 亚微秒级同时发射，消除 CoreXY 双轴相位差 */
    if (send1 != 0U)
    {
        r1 = Emm42Motor_QueueMovePulses(MOTOR_1, dir1, rpm1, acc1, mag1, 1U);
        if (r1 == HAL_OK)
        {
            s_kin.last_cmd_abs_p[MOTOR_1] = target_p1;
            queued1                       = 1U;
        }
    }

    if (send2 != 0U)
    {
        r2 = Emm42Motor_QueueMovePulses(MOTOR_2, dir2, rpm2, acc2, mag2, 1U);
        if (r2 == HAL_OK)
        {
            s_kin.last_cmd_abs_p[MOTOR_2] = target_p2;
            queued2                       = 1U;
        }
    }

    if ((queued1 != 0U) || (queued2 != 0U))
    {
        BspUart_KickDualTx(BSP_UART_M1, BSP_UART_M2);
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

uint32_t CoreXYKin_GetLastCurveMoveMs(void)
{
    return s_last_curve_move_ms;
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

void CoreXYKin_SetSkewXY(float skew_xy)
{
    if (!isfinite(skew_xy))
    {
        s_kin.skew_xy = 0.0f;
        return;
    }
    float lim = (float)XY_SKEW_MAX_E5 * 1e-5f;
    if (skew_xy > lim) skew_xy = lim;
    if (skew_xy < -lim) skew_xy = -lim;
    s_kin.skew_xy = skew_xy;
}

float CoreXYKin_GetSkewXY(void)
{
    return s_kin.skew_xy;
}

void CoreXYKin_SetSkewBypass(uint8_t bypass)
{
    s_kin.skew_bypass = (bypass != 0U) ? 1U : 0U;
}
