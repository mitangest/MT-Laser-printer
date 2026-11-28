/**
  ******************************************************************************
  * @file    oled_menu.c
  * @brief   OLED 三级菜单、6 路实体按键事件路由与单页步进非阻塞刷新实现
  ******************************************************************************
  */

#include "oled_menu.h"
#include "app_config.h"
#include "bsp_input.h"
#include "bsp_oled_ssd1306.h"
#include "corexy_kinematics.h"
#include "motion_manager.h"
#include "motion_traj.h"
#include <stdio.h>
#include <string.h>

#define HOME_ITEM_COUNT 3U

typedef struct
{
    UiMenu_t              cur_menu;
    uint8_t               home_cursor;
    uint8_t               home_top_idx;
    DemoShape_t           demo_cursor;
    uint8_t               demo_top_idx;
    const char           *toast;
    uint32_t              toast_expire_ms;
    uint8_t               dirty;
    uint8_t               pos_dirty;
    uint32_t              last_coord_tick;
    uint8_t               last_lim_x;
    uint8_t               last_lim_y;
    MotionUrgentTelemCb_t urgent_cb;
} OledMenuCtx_t;

static OledMenuCtx_t s_ui;

static void NotifyUrgent(void)
{
    if (s_ui.urgent_cb != NULL)
    {
        s_ui.urgent_cb();
    }
}

static void FormatCoordMmRow(char *buf, size_t buf_sz, char axis, float mm)
{
    int32_t mm10 = CoreXYKin_RoundToInt32(mm * 10.0f);
    char num_str[16];

    if (mm10 < 0)
    {
        int32_t a = -mm10;
        (void)snprintf(num_str, sizeof(num_str), "-%ld.%ld", (long)(a / 10), (long)(a % 10));
    }
    else
    {
        (void)snprintf(num_str, sizeof(num_str), "%ld.%ld", (long)(mm10 / 10), (long)(mm10 % 10));
    }

    (void)snprintf(buf, buf_sz, "%c:%8s mm", axis, num_str);
}

static const char *HomeGetItemLabel(uint8_t idx, const MotionSnapshot_t *snap)
{
    switch (idx)
    {
    case 0U:
        return (snap->x_homed_ok != 0U) ? "1.X左限位[已完]" : "1.X左限位校准";
    case 1U:
        return (snap->y_homed_ok != 0U) ? "2.Y前限位[已完]" : "2.Y前限位校准";
    default:
        return ((snap->x_homed_ok != 0U) && (snap->y_homed_ok != 0U)) ? "3.XY连校 [已完]" : "3.XY双轴连校";
    }
}

/* 将当前菜单内容渲染到本地显存缓冲区（不直接发起 I2C 总线传输） */
static void RenderToFramebuffer(const MotionSnapshot_t *snap)
{
    char row1[32];
    char row2[32];
    char row3[32];

    if (s_ui.cur_menu == UI_MENU_COORD)
    {
        OLED_DrawRow(0U, (snap->locked != 0U) ? "1/3坐标   [锁轴]" : "1/3坐标   [松轴]", 1U);

        FormatCoordMmRow(row1, sizeof(row1), 'X', snap->x_mm);
        FormatCoordMmRow(row2, sizeof(row2), 'Y', snap->y_mm);
        OLED_DrawRow(1U, row1, 0U);
        OLED_DrawRow(2U, row2, 0U);

        if (snap->goto_active != 0U)
        {
            OLED_DrawRow(3U, "定位移动.. K4停", 0U);
        }
        else if (snap->hold_dir != COORD_HOLD_NONE)
        {
            CoordHoldDir_t disp_dir = (snap->hold_dir == COORD_HOLD_VEC)
                                          ? CoreXYKin_NearestOctant(snap->hold_ux, snap->hold_uy)
                                          : snap->hold_dir;
            if (disp_dir == COORD_HOLD_UP)         OLED_DrawRow(3U, "上移中.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_DOWN)  OLED_DrawRow(3U, "下移中.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_LEFT)  OLED_DrawRow(3U, "左移中.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_RIGHT) OLED_DrawRow(3U, "右移中.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_UL)    OLED_DrawRow(3U, "左上移.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_UR)    OLED_DrawRow(3U, "右上移.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_DL)    OLED_DrawRow(3U, "左下移.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_DR)    OLED_DrawRow(3U, "右下移.. 松手停", 0U);
            else                                   OLED_DrawRow(3U, "双轴移.. 松手停", 0U);
        }
        else if (s_ui.toast != NULL)
        {
            OLED_DrawRow(3U, s_ui.toast, 0U);
        }
        else
        {
            OLED_DrawRow(3U, (snap->origin_valid != 0U) ? "长按移动[已回0]" : "长按移动[未回0]", 0U);
        }
    }
    else if (s_ui.cur_menu == UI_MENU_HOME)
    {
        OLED_DrawRow(0U, (snap->locked != 0U) ? "2/3校准   [锁轴]" : "2/3校准   [松轴]", 1U);

        if (s_ui.home_cursor < s_ui.home_top_idx)
        {
            s_ui.home_top_idx = s_ui.home_cursor;
        }
        else if (s_ui.home_cursor > (uint8_t)(s_ui.home_top_idx + 1U))
        {
            s_ui.home_top_idx = (uint8_t)(s_ui.home_cursor - 1U);
        }

        uint8_t idx_a = s_ui.home_top_idx;
        uint8_t idx_b = (uint8_t)((s_ui.home_top_idx + 1U) % HOME_ITEM_COUNT);

        (void)snprintf(row1, sizeof(row1), "%c%s",
                       (s_ui.home_cursor == idx_a) ? '>' : ' ',
                       HomeGetItemLabel(idx_a, snap));
        (void)snprintf(row2, sizeof(row2), "%c%s",
                       (s_ui.home_cursor == idx_b) ? '>' : ' ',
                       HomeGetItemLabel(idx_b, snap));

        OLED_DrawRow(1U, row1, 0U);
        OLED_DrawRow(2U, row2, 0U);

        HomingState_t hs = snap->homing_state;
        if (hs == HOMING_BOOT_WAIT)
        {
            OLED_DrawRow(3U, "上电准备.. K4停", 0U);
        }
        else if (hs == HOMING_X_FAST)
        {
            OLED_DrawRow(3U, "左移找X.. K4中止", 0U);
        }
        else if ((hs == HOMING_X_BACKOFF_START) || (hs == HOMING_X_BACKOFF_WAIT))
        {
            OLED_DrawRow(3U, "右退释X.. K4中止", 0U);
        }
        else if ((hs == HOMING_X_SLOW) || (hs == HOMING_SETTLE_X_DONE))
        {
            OLED_DrawRow(3U, "慢触X零点 K4停", 0U);
        }
        else if ((hs == HOMING_Y_FAST) || (hs == HOMING_XY_WAIT_Y))
        {
            OLED_DrawRow(3U, "前移找Y.. K4中止", 0U);
        }
        else if ((hs == HOMING_Y_BACKOFF_START) || (hs == HOMING_Y_BACKOFF_WAIT))
        {
            OLED_DrawRow(3U, "下退释Y.. K4中止", 0U);
        }
        else if ((hs == HOMING_Y_SLOW) || (hs == HOMING_SETTLE_Y_DONE) || (hs == HOMING_SETTLE_XY_DONE))
        {
            OLED_DrawRow(3U, "慢触Y零点 K4停", 0U);
        }
        else if (s_ui.toast != NULL)
        {
            OLED_DrawRow(3U, s_ui.toast, 0U);
        }
        else if (hs == HOMING_DONE)
        {
            OLED_DrawRow(3U, "校准完成!", 0U);
        }
        else
        {
            (void)snprintf(row3, sizeof(row3), "X:%s Y:%s K4开始",
                           (snap->limit_x_trig != 0U) ? "撞" : "正",
                           (snap->limit_y_trig != 0U) ? "撞" : "正");
            OLED_DrawRow(3U, row3, 0U);
        }
    }
    else /* UI_MENU_DEMO */
    {
        OLED_DrawRow(0U, (snap->locked != 0U) ? "3/3演示   [锁轴]" : "3/3演示   [松轴]", 1U);

        if ((uint8_t)s_ui.demo_cursor < s_ui.demo_top_idx)
        {
            s_ui.demo_top_idx = (uint8_t)s_ui.demo_cursor;
        }
        else if ((uint8_t)s_ui.demo_cursor > (uint8_t)(s_ui.demo_top_idx + 1U))
        {
            s_ui.demo_top_idx = (uint8_t)((uint8_t)s_ui.demo_cursor - 1U);
        }

        uint8_t idx_a = s_ui.demo_top_idx;
        uint8_t idx_b = (uint8_t)((s_ui.demo_top_idx + 1U) % (uint8_t)DEMO_SHAPE_COUNT);

        (void)snprintf(row1, sizeof(row1), "%c%s",
                       ((uint8_t)s_ui.demo_cursor == idx_a) ? '>' : ' ',
                       MotionTraj_GetShapeName((DemoShape_t)idx_a));
        (void)snprintf(row2, sizeof(row2), "%c%s",
                       ((uint8_t)s_ui.demo_cursor == idx_b) ? '>' : ' ',
                       MotionTraj_GetShapeName((DemoShape_t)idx_b));

        OLED_DrawRow(1U, row1, 0U);
        OLED_DrawRow(2U, row2, 0U);

        if (s_ui.toast != NULL)
        {
            OLED_DrawRow(3U, s_ui.toast, 0U);
        }
        else if ((snap->demo_phase == DEMO_TO_CENTER) || (snap->demo_phase == DEMO_CENTER_SETTLE))
        {
            OLED_DrawRow(3U, "移至中心.. K4停", 0U);
        }
        else if (snap->demo_phase == DEMO_RAMP_OUT)
        {
            OLED_DrawRow(3U, "平滑复位原点中.", 0U);
        }
        else if (snap->demo_phase != DEMO_IDLE)
        {
            OLED_DrawRow(3U, "绘制中.. K4停止", 0U);
        }
        else if ((snap->limit_x_trig != 0U) && (snap->x_homed_ok == 0U))
        {
            OLED_DrawRow(3U, "X限位触发!先右退", 0U);
        }
        else if ((snap->limit_y_trig != 0U) && (snap->y_homed_ok == 0U))
        {
            OLED_DrawRow(3U, "Y限位触发!先下退", 0U);
        }
        else
        {
            OLED_DrawRow(3U, "K2/5选择 K4启停", 0U);
        }
    }
}

/* ======================== 实体 6 路按键统一事件分发 ======================== */

static void ProcessKeyEvents(uint32_t now)
{
    /* KEY1 (PA6)：全局最高优先级——使能锁轴 / 急停松轴翻转 */
    if (BspInput_ConsumeKeyEvent(BSP_KEY_1) != 0U)
    {
        MotionCmd_t cmd = { .type = MOTION_CMD_ENABLE_TOGGLE };
        (void)Motion_DispatchCmd(&cmd, now);
    }

    /* KEY3 (PB1)：三级菜单循环切换（运行中拦截提示） */
    if (BspInput_ConsumeKeyEvent(BSP_KEY_3) != 0U)
    {
        Motion_MarkUserInteracted();
        if (Motion_IsBusyForMenuSwitch() != 0U)
        {
            OledMenu_SetToast("先停止再切菜单!");
        }
        else
        {
            Motion_ClearHomingDoneFlag();
            s_ui.cur_menu = (UiMenu_t)(((uint8_t)s_ui.cur_menu + 1U) % (uint8_t)UI_MENU_COUNT);
            Motion_SetCoordMenuActive((s_ui.cur_menu == UI_MENU_COORD) ? 1U : 0U, 1U);
            s_ui.toast = NULL;
            s_ui.dirty = 1U;
            NotifyUrgent();
        }
    }

    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);

    /* 菜单 1（1/3坐标）：方向由 CoordHold 电平驱动；GOTO 运行中 K4 可中止 */
    if (s_ui.cur_menu == UI_MENU_COORD)
    {
        uint8_t k2 = BspInput_ConsumeKeyEvent(BSP_KEY_2);
        uint8_t k4 = BspInput_ConsumeKeyEvent(BSP_KEY_4);
        uint8_t k5 = BspInput_ConsumeKeyEvent(BSP_KEY_5);
        uint8_t k6 = BspInput_ConsumeKeyEvent(BSP_KEY_6);

        if ((snap.goto_active != 0U) && (k4 != 0U))
        {
            MotionCmd_t cmd = { .type = MOTION_CMD_GOTO_STOP };
            (void)Motion_DispatchCmd(&cmd, now);
            s_ui.dirty = 1U;
            NotifyUrgent();
        }
        else if ((k2 | k4 | k5 | k6) != 0U)
        {
            Motion_MarkUserInteracted();
        }
        return;
    }

    /* 菜单 2 / 菜单 3：单次按键选择与确认启停 */
    if (BspInput_ConsumeKeyEvent(BSP_KEY_2) != 0U)
    {
        Motion_MarkUserInteracted();
        if (s_ui.cur_menu == UI_MENU_HOME)
        {
            if (snap.mode == MOTION_MODE_HOMING)
            {
                OledMenu_SetToast("运行中!先按K4停");
            }
            else
            {
                Motion_ClearHomingDoneFlag();
                if (s_ui.home_cursor == 0U)
                {
                    s_ui.home_cursor  = HOME_ITEM_COUNT - 1U;
                    s_ui.home_top_idx = HOME_ITEM_COUNT - 2U;
                }
                else
                {
                    s_ui.home_cursor--;
                }
                s_ui.dirty = 1U;
            }
        }
        else if (s_ui.cur_menu == UI_MENU_DEMO)
        {
            if (snap.demo_phase != DEMO_IDLE)
            {
                OledMenu_SetToast("运行中!先按K4停");
            }
            else
            {
                if (s_ui.demo_cursor == (DemoShape_t)0)
                {
                    s_ui.demo_cursor  = (DemoShape_t)((uint8_t)DEMO_SHAPE_COUNT - 1U);
                    s_ui.demo_top_idx = (uint8_t)DEMO_SHAPE_COUNT - 2U;
                }
                else
                {
                    s_ui.demo_cursor = (DemoShape_t)((uint8_t)s_ui.demo_cursor - 1U);
                }
                s_ui.dirty = 1U;
            }
        }
    }

    if (BspInput_ConsumeKeyEvent(BSP_KEY_5) != 0U)
    {
        Motion_MarkUserInteracted();
        if (s_ui.cur_menu == UI_MENU_HOME)
        {
            if (snap.mode == MOTION_MODE_HOMING)
            {
                OledMenu_SetToast("运行中!先按K4停");
            }
            else
            {
                Motion_ClearHomingDoneFlag();
                uint8_t next = s_ui.home_cursor + 1U;
                if (next >= HOME_ITEM_COUNT)
                {
                    s_ui.home_cursor  = 0U;
                    s_ui.home_top_idx = 0U;
                }
                else
                {
                    s_ui.home_cursor = next;
                }
                s_ui.dirty = 1U;
            }
        }
        else if (s_ui.cur_menu == UI_MENU_DEMO)
        {
            if (snap.demo_phase != DEMO_IDLE)
            {
                OledMenu_SetToast("运行中!先按K4停");
            }
            else
            {
                uint8_t next = (uint8_t)s_ui.demo_cursor + 1U;
                if (next >= (uint8_t)DEMO_SHAPE_COUNT)
                {
                    s_ui.demo_cursor  = (DemoShape_t)0;
                    s_ui.demo_top_idx = 0U;
                }
                else
                {
                    s_ui.demo_cursor = (DemoShape_t)next;
                }
                s_ui.dirty = 1U;
            }
        }
    }

    if (BspInput_ConsumeKeyEvent(BSP_KEY_4) != 0U)
    {
        Motion_MarkUserInteracted();
        if (s_ui.cur_menu == UI_MENU_HOME)
        {
            MotionCmd_t cmd = {0};
            if (snap.mode == MOTION_MODE_HOMING)
            {
                cmd.type = MOTION_CMD_HOME_ABORT;
            }
            else
            {
                cmd.type     = MOTION_CMD_HOME_START;
                cmd.param_u8 = s_ui.home_cursor;
            }
            (void)Motion_DispatchCmd(&cmd, now);
        }
        else if (s_ui.cur_menu == UI_MENU_DEMO)
        {
            MotionCmd_t cmd = {0};
            if ((snap.demo_phase != DEMO_IDLE) && (snap.demo_phase != DEMO_RAMP_OUT))
            {
                cmd.type = MOTION_CMD_DEMO_STOP;
                (void)Motion_DispatchCmd(&cmd, now);
            }
            else if (snap.demo_phase == DEMO_IDLE)
            {
                cmd.type  = MOTION_CMD_DEMO_START;
                cmd.shape = s_ui.demo_cursor;
                (void)Motion_DispatchCmd(&cmd, now);
            }
        }
    }

    if (BspInput_ConsumeKeyEvent(BSP_KEY_6) != 0U)
    {
        Motion_MarkUserInteracted();
    }
}

/* ======================== 对外接口实现 ======================== */

void OledMenu_Init(MotionUrgentTelemCb_t urgent_telem_cb)
{
    memset(&s_ui, 0, sizeof(s_ui));
    s_ui.cur_menu   = UI_MENU_COORD;
    s_ui.urgent_cb  = urgent_telem_cb;
    s_ui.last_lim_x = BspInput_IsLimitXTriggered();
    s_ui.last_lim_y = BspInput_IsLimitYTriggered();
    s_ui.dirty      = 1U;
}

void OledMenu_SetToast(const char *msg)
{
    s_ui.toast = msg;
    if (msg != NULL)
    {
        s_ui.toast_expire_ms = HAL_GetTick() + UI_TOAST_DURATION_MS;
    }
    s_ui.dirty = 1U;
}

void OledMenu_MarkDirty(uint8_t mode)
{
    if (mode == 1U)
    {
        s_ui.pos_dirty = 1U;
        return;
    }

    s_ui.dirty = 1U;
    if (mode >= 2U)
    {
        MotionSnapshot_t snap;
        Motion_GetSnapshot(&snap);
        s_ui.dirty           = 0U;
        s_ui.pos_dirty       = 0U;
        s_ui.last_coord_tick = HAL_GetTick();
        RenderToFramebuffer(&snap);
        OLED_Refresh();
    }
}

void OledMenu_RequestMenu(UiMenu_t menu, uint8_t sub_idx, uint8_t wait_release)
{
    (void)wait_release;
    if (menu < UI_MENU_COUNT)
    {
        s_ui.cur_menu = menu;
        if (menu == UI_MENU_HOME)
        {
            if (sub_idx < HOME_ITEM_COUNT)
            {
                s_ui.home_cursor  = sub_idx;
                s_ui.home_top_idx = (sub_idx > 1U) ? 1U : 0U;
            }
        }
        else if (menu == UI_MENU_DEMO)
        {
            if (sub_idx < (uint8_t)DEMO_SHAPE_COUNT)
            {
                s_ui.demo_cursor = (DemoShape_t)sub_idx;
            }
        }
        s_ui.dirty = 1U;
    }
}

void OledMenu_SwitchFromRemote(int8_t menu_or_next)
{
    if (Motion_IsBusyForMenuSwitch() != 0U)
    {
        return;
    }

    if (menu_or_next < 0)
    {
        s_ui.cur_menu = (UiMenu_t)(((uint8_t)s_ui.cur_menu + 1U) % (uint8_t)UI_MENU_COUNT);
    }
    else if (menu_or_next < (int8_t)UI_MENU_COUNT)
    {
        s_ui.cur_menu = (UiMenu_t)menu_or_next;
    }
    else
    {
        return;
    }

    Motion_SetCoordMenuActive((s_ui.cur_menu == UI_MENU_COORD) ? 1U : 0U, 1U);
    s_ui.toast = NULL;
    s_ui.dirty = 1U;
    NotifyUrgent();
}

void OledMenu_Tick(uint32_t now)
{
    /* 1. 优先消费实体 6 路按键事件 */
    ProcessKeyEvents(now);

    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);

    /* 2. Toast 到期检查 */
    if ((s_ui.toast != NULL) && ((int32_t)(now - s_ui.toast_expire_ms) >= 0))
    {
        s_ui.toast = NULL;
        s_ui.dirty = 1U;
    }

    /* 3. 限位状态变化立即触发界面重绘 */
    if ((snap.limit_x_trig != s_ui.last_lim_x) || (snap.limit_y_trig != s_ui.last_lim_y))
    {
        s_ui.last_lim_x = snap.limit_x_trig;
        s_ui.last_lim_y = snap.limit_y_trig;
        s_ui.dirty      = 1U;
    }

    /* 4. 菜单 1 坐标节流与 <1.5mm 慢触瞬间防 I2C 抖动保护 */
    uint8_t near_touch_guard = ((snap.hold_dir != COORD_HOLD_NONE) &&
                                (((snap.hold_ux < -0.05f) && (snap.x_homed_ok != 0U) &&
                                  (snap.x_mm < 1.5f) && (snap.x_mm > -1.0f)) ||
                                 ((snap.hold_uy < -0.05f) && (snap.y_homed_ok != 0U) &&
                                  (snap.y_mm < 1.5f) && (snap.y_mm > -1.0f)))) ? 1U : 0U;

    if ((s_ui.cur_menu == UI_MENU_COORD) && (s_ui.pos_dirty != 0U))
    {
        if ((snap.hold_dir == COORD_HOLD_NONE) && (snap.goto_active == 0U))
        {
            s_ui.pos_dirty = 0U;
            s_ui.dirty     = 1U;
        }
        else if ((near_touch_guard == 0U) && ((now - s_ui.last_coord_tick) >= COORD_UI_REFRESH_MS))
        {
            s_ui.pos_dirty = 0U;
            s_ui.dirty     = 1U;
        }
    }

    /* 5. 若有内容变更，先渲染到本地显存 */
    if (s_ui.dirty != 0U)
    {
        s_ui.dirty           = 0U;
        s_ui.last_coord_tick = now;
        RenderToFramebuffer(&snap);
    }

    /* 6. 非阻塞单页步进刷新：每次调度最多刷 1 页 (~3.5ms)，避免 28ms 长阻塞影响运动插补 */
    if (OLED_HasDirtyPages() != 0U)
    {
        if (near_touch_guard == 0U)
        {
            (void)OLED_RefreshStep();
        }
    }
    else if ((snap.mode == MOTION_MODE_IDLE) && (OLED_IsOnline() == 0U))
    {
        /* 屏幕热插拔刚接上时在空闲态后台探测恢复显示 */
        OLED_Refresh();
    }
}

UiMenu_t OledMenu_GetCurMenu(void)
{
    return s_ui.cur_menu;
}

DemoShape_t OledMenu_GetDemoCursor(void)
{
    return s_ui.demo_cursor;
}

void OledMenu_SetDemoCursor(DemoShape_t shape)
{
    if (shape < DEMO_SHAPE_COUNT)
    {
        s_ui.demo_cursor = shape;
        s_ui.dirty       = 1U;
    }
}
