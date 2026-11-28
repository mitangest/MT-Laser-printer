/**
  ******************************************************************************
  * @file    esp_link.c
  * @brief   ESP32-B 反向控制指令协议解析与命令路由表实现
  ******************************************************************************
  */

#include "esp_link.h"
#include "app_config.h"
#include "bsp_uart_bus.h"
#include "motion_manager.h"
#include <ctype.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

typedef void (*EspCmdHandler_t)(const char *arg, uint32_t now);

typedef struct
{
    const char     *prefix;
    uint8_t         exact_match; /* 1=全字匹配, 0=前缀匹配 */
    EspCmdHandler_t handler;
} EspCmdRoute_t;

static EspLinkUiHooks_t s_ui_hooks;
static char             s_line_buf[ESP_LINE_MAX_LEN];
static char             s_upper_buf[ESP_LINE_MAX_LEN];
static uint16_t         s_line_len         = 0U;
static uint32_t         s_last_rx_byte_ms  = 0U;

/* ======================== 基础解析辅助 ======================== */

uint8_t EspLink_CalcXor(const char *s, size_t len)
{
    uint8_t cs = 0U;
    for (size_t i = 0U; i < len; i++)
    {
        cs ^= (uint8_t)s[i];
    }
    return cs;
}

static float ParseFloatSimple(const char *s, const char **end_out)
{
    float sign = 1.0f;
    float val  = 0.0f;
    while ((*s != '\0') && isspace((unsigned char)*s)) s++;
    if (*s == '-')
    {
        sign = -1.0f;
        s++;
    }
    else if (*s == '+')
    {
        s++;
    }
    while ((*s >= '0') && (*s <= '9'))
    {
        val = val * 10.0f + (float)(*s - '0');
        s++;
    }
    if (*s == '.')
    {
        float scale = 0.1f;
        s++;
        while ((*s >= '0') && (*s <= '9'))
        {
            val   += (float)(*s - '0') * scale;
            scale *= 0.1f;
            s++;
        }
    }
    if (end_out != NULL)
    {
        *end_out = s;
    }
    return sign * val;
}

static void DispatchMotion(const MotionCmd_t *cmd, uint32_t now)
{
    MotionCmd_t copy = *cmd;
    copy.from_remote = 1U;
    (void)Motion_DispatchCmd(&copy, now);
}

/* ======================== 各协议命令处理函数 ======================== */

static void Cmd_Estop(const char *arg, uint32_t now)
{
    (void)arg;
    MotionCmd_t cmd = { .type = MOTION_CMD_ESTOP };
    DispatchMotion(&cmd, now);
}

static void Cmd_Enable(const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};
    if ((strcmp(arg, "1") == 0) || (strcmp(arg, "ON") == 0))
    {
        cmd.type     = MOTION_CMD_ENABLE_SET;
        cmd.param_u8 = 1U;
    }
    else if ((strcmp(arg, "0") == 0) || (strcmp(arg, "OFF") == 0))
    {
        cmd.type     = MOTION_CMD_ENABLE_SET;
        cmd.param_u8 = 0U;
    }
    else
    {
        cmd.type = MOTION_CMD_ENABLE_TOGGLE;
    }
    DispatchMotion(&cmd, now);
}

static void Cmd_Hold(const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};

    if ((strncmp(arg, "STOP", 4) == 0) || (*arg == '0'))
    {
        cmd.type = MOTION_CMD_REM_HOLD_STOP;
        DispatchMotion(&cmd, now);
        return;
    }

    CoordHoldDir_t d = COORD_HOLD_NONE;
    const char *rpm_sep = strchr(arg, ',');
    float parsed_ux = 0.0f;
    float parsed_uy = 0.0f;

    if ((arg[0] == 'V') && (arg[1] == ','))
    {
        const char *next1 = NULL;
        float ux = ParseFloatSimple(arg + 2, &next1);
        if ((next1 != NULL) && (*next1 == ','))
        {
            const char *next2 = NULL;
            float uy = ParseFloatSimple(next1 + 1, &next2);
            rpm_sep = ((next2 != NULL) && (*next2 == ',')) ? next2 : NULL;
            float len = sqrtf(ux * ux + uy * uy);
            if (len > 0.1f)
            {
                parsed_ux = ux / len;
                parsed_uy = uy / len;
                d = COORD_HOLD_VEC;
            }
        }
    }
    else if ((strncmp(arg, "UL", 2) == 0) || (strncmp(arg, "LU", 2) == 0)) d = COORD_HOLD_UL;
    else if ((strncmp(arg, "UR", 2) == 0) || (strncmp(arg, "RU", 2) == 0)) d = COORD_HOLD_UR;
    else if ((strncmp(arg, "DL", 2) == 0) || (strncmp(arg, "LD", 2) == 0)) d = COORD_HOLD_DL;
    else if ((strncmp(arg, "DR", 2) == 0) || (strncmp(arg, "RD", 2) == 0)) d = COORD_HOLD_DR;
    else if (*arg == 'U')                                                  d = COORD_HOLD_UP;
    else if (*arg == 'D')                                                  d = COORD_HOLD_DOWN;
    else if (*arg == 'L')                                                  d = COORD_HOLD_LEFT;
    else if (*arg == 'R')                                                  d = COORD_HOLD_RIGHT;

    if (rpm_sep != NULL)
    {
        int rpm_in = atoi(rpm_sep + 1);
        if ((rpm_in >= 8) && (rpm_in <= (int)CIRCLE_MAX_RPM))
        {
            cmd.rpm = (uint16_t)rpm_in;
        }
    }

    if ((d != COORD_HOLD_NONE) || (cmd.rpm != 0U))
    {
        cmd.type     = MOTION_CMD_REM_HOLD_SET;
        cmd.hold_dir = d;
        cmd.x        = parsed_ux;
        cmd.y        = parsed_uy;
        DispatchMotion(&cmd, now);
    }
}

static void Cmd_ZHold(const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};

    if ((strncmp(arg, "STOP", 4) == 0) || (*arg == '0'))
    {
        cmd.type = MOTION_CMD_Z_HOLD_STOP;
        DispatchMotion(&cmd, now);
        return;
    }

    ZHoldDir_t zd = Z_HOLD_NONE;
    if ((*arg == 'U') || (*arg == 'F'))      zd = Z_HOLD_UP;
    else if ((*arg == 'D') || (*arg == 'R')) zd = Z_HOLD_DOWN;

    const char *rpm_sep = strchr(arg, ',');
    if (rpm_sep != NULL)
    {
        int rpm_in = atoi(rpm_sep + 1);
        if ((rpm_in >= 8) && (rpm_in <= (int)Z_HOLD_MAX_RPM))
        {
            cmd.rpm = (uint16_t)rpm_in;
        }
    }

    if ((zd != Z_HOLD_NONE) || (cmd.rpm != 0U))
    {
        cmd.type  = MOTION_CMD_Z_HOLD_SET;
        cmd.z_dir = zd;
        DispatchMotion(&cmd, now);
    }
}

static void Cmd_ZZero(const char *arg, uint32_t now)
{
    (void)arg;
    MotionCmd_t cmd = { .type = MOTION_CMD_Z_ZERO };
    DispatchMotion(&cmd, now);
}

static void Cmd_Stop(const char *arg, uint32_t now)
{
    (void)arg;
    MotionCmd_t cmd = { .type = MOTION_CMD_STOP_ALL };
    DispatchMotion(&cmd, now);
}

static void Cmd_GotoPreset(float x, float y, uint16_t rpm, uint32_t now)
{
    MotionCmd_t cmd = {
        .type = MOTION_CMD_GOTO_ABS,
        .x    = x,
        .y    = y,
        .rpm  = rpm
    };
    DispatchMotion(&cmd, now);
}

static void Cmd_GotoZero(const char *arg, uint32_t now)   { (void)arg; Cmd_GotoPreset(0.0f, 0.0f, 80U, now); }
static void Cmd_GotoCenter(const char *arg, uint32_t now) { (void)arg; Cmd_GotoPreset(0.5f * COREXY_MAX_X_MM, 0.5f * COREXY_MAX_Y_MM, 85U, now); }
static void Cmd_GotoMax(const char *arg, uint32_t now)    { (void)arg; Cmd_GotoPreset(COREXY_MAX_X_MM, COREXY_MAX_Y_MM, 85U, now); }

static void Cmd_GotoXMax(const char *arg, uint32_t now)
{
    (void)arg;
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    Cmd_GotoPreset(COREXY_MAX_X_MM, snap.y_mm, 85U, now);
}

static void Cmd_GotoYMax(const char *arg, uint32_t now)
{
    (void)arg;
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    Cmd_GotoPreset(snap.x_mm, COREXY_MAX_Y_MM, 85U, now);
}

static void Cmd_GotoAbs(const char *arg, uint32_t now)
{
    const char *next = NULL;
    float tx = ParseFloatSimple(arg, &next);
    if ((next != NULL) && (*next == ','))
    {
        const char *next2 = NULL;
        float ty = ParseFloatSimple(next + 1, &next2);
        uint16_t rpm = 80U;
        if ((next2 != NULL) && (*next2 == ','))
        {
            int r = atoi(next2 + 1);
            if ((r >= 8) && (r <= (int)CIRCLE_MAX_RPM)) rpm = (uint16_t)r;
        }
        Cmd_GotoPreset(tx, ty, rpm, now);
    }
}

static void Cmd_StepRel(const char *arg, uint32_t now)
{
    const char *next = NULL;
    float dx = ParseFloatSimple(arg, &next);
    if ((next != NULL) && (*next == ','))
    {
        const char *next2 = NULL;
        float dy = ParseFloatSimple(next + 1, &next2);
        uint16_t rpm = 65U;
        if ((next2 != NULL) && (*next2 == ','))
        {
            int r = atoi(next2 + 1);
            if ((r >= 8) && (r <= (int)CIRCLE_MAX_RPM)) rpm = (uint16_t)r;
        }
        MotionCmd_t cmd = {
            .type = MOTION_CMD_GOTO_REL,
            .x    = dx,
            .y    = dy,
            .rpm  = rpm
        };
        DispatchMotion(&cmd, now);
    }
}

static void Cmd_Home(const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};
    if (strcmp(arg, "STOP") == 0)
    {
        cmd.type = MOTION_CMD_HOME_ABORT;
        DispatchMotion(&cmd, now);
    }
    else if (strcmp(arg, "X") == 0)
    {
        cmd.type     = MOTION_CMD_HOME_START;
        cmd.param_u8 = 0U;
        DispatchMotion(&cmd, now);
    }
    else if (strcmp(arg, "Y") == 0)
    {
        cmd.type     = MOTION_CMD_HOME_START;
        cmd.param_u8 = 1U;
        DispatchMotion(&cmd, now);
    }
    else if (strcmp(arg, "XY") == 0)
    {
        cmd.type     = MOTION_CMD_HOME_START;
        cmd.param_u8 = 2U;
        DispatchMotion(&cmd, now);
    }
}

static void Cmd_Demo(const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};
    if (strncmp(arg, "STOP", 4) == 0)
    {
        cmd.type = MOTION_CMD_DEMO_STOP;
        DispatchMotion(&cmd, now);
    }
    else if (strncmp(arg, "START", 5) == 0)
    {
        DemoShape_t shape = (s_ui_hooks.get_demo_cursor != NULL)
                                ? s_ui_hooks.get_demo_cursor()
                                : DEMO_SHAPE_CIRCLE;
        const char *comma = strchr(arg, ',');
        if (comma != NULL)
        {
            int idx = atoi(comma + 1);
            if ((idx >= 0) && (idx < (int)DEMO_SHAPE_COUNT))
            {
                shape = (DemoShape_t)idx;
                if (s_ui_hooks.set_demo_cursor != NULL)
                {
                    s_ui_hooks.set_demo_cursor(shape);
                }
            }
        }
        cmd.type  = MOTION_CMD_DEMO_START;
        cmd.shape = shape;
        DispatchMotion(&cmd, now);
    }
}

static void Cmd_Shape(const char *arg, uint32_t now)
{
    (void)now;
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    if (snap.demo_phase == DEMO_IDLE)
    {
        int idx = atoi(arg);
        if ((idx >= 0) && (idx < (int)DEMO_SHAPE_COUNT))
        {
            if (s_ui_hooks.set_demo_cursor != NULL)
            {
                s_ui_hooks.set_demo_cursor((DemoShape_t)idx);
            }
        }
    }
}

static void Cmd_Menu(const char *arg, uint32_t now)
{
    (void)now;
    if ((Motion_IsBusyForMenuSwitch() != 0U) || (s_ui_hooks.switch_menu == NULL))
    {
        return;
    }

    if (strcmp(arg, "NEXT") == 0)
    {
        s_ui_hooks.switch_menu(-1);
    }
    else
    {
        int m = atoi(arg);
        if ((m >= 0) && (m < (int)UI_MENU_COUNT))
        {
            s_ui_hooks.switch_menu((int8_t)m);
        }
    }
}

/* ======================== 命令路由表 ======================== */

static const EspCmdRoute_t s_cmd_routes[] = {
    { "ESTOP",       1U, Cmd_Estop      },
    { "EN=",         0U, Cmd_Enable     },
    { "HOLD=",       0U, Cmd_Hold       },
    { "Z_HOLD=",     0U, Cmd_ZHold      },
    { "Z_ZERO",      1U, Cmd_ZZero      },
    { "GOTO_STOP",   1U, Cmd_Stop       },
    { "STOP",        1U, Cmd_Stop       },
    { "GOTO_ZERO",   1U, Cmd_GotoZero   },
    { "GOTO_CENTER", 1U, Cmd_GotoCenter },
    { "GOTO_XMAX",   1U, Cmd_GotoXMax   },
    { "GOTO_YMAX",   1U, Cmd_GotoYMax   },
    { "GOTO_MAX",    1U, Cmd_GotoMax    },
    { "GOTO=",       0U, Cmd_GotoAbs    },
    { "STEP=",       0U, Cmd_StepRel    },
    { "HOME=",       0U, Cmd_Home       },
    { "DEMO=",       0U, Cmd_Demo       },
    { "SHAPE=",      0U, Cmd_Shape      },
    { "MENU=",       0U, Cmd_Menu       }
};

static void HandleLine(char *raw_line, uint32_t now)
{
    while ((*raw_line != '\0') && isspace((unsigned char)*raw_line)) raw_line++;
    size_t len = strlen(raw_line);
    while ((len > 0U) && isspace((unsigned char)raw_line[len - 1U])) raw_line[--len] = '\0';
    if (len == 0U) return;

    /* 若带 $...*CS 帧头与异或校验则严格校验，同时兼容裸 CMD,... 调试文本 */
    char *body = raw_line;
    if (body[0] == '$')
    {
        body++;
        char *star = strrchr(body, '*');
        if (star != NULL)
        {
            *star = '\0';
            uint8_t calc_cs = EspLink_CalcXor(body, strlen(body));
            uint8_t recv_cs = (uint8_t)strtoul(star + 1, NULL, 16);
            if (calc_cs != recv_cs)
            {
                return;
            }
        }
    }

    if (strncmp(body, "CMD,", 4) == 0)
    {
        body += 4;
    }

    size_t blen = strlen(body);
    if (blen >= sizeof(s_upper_buf))
    {
        blen = sizeof(s_upper_buf) - 1U;
    }
    for (size_t i = 0U; i < blen; i++)
    {
        s_upper_buf[i] = (char)toupper((unsigned char)body[i]);
    }
    s_upper_buf[blen] = '\0';

    Motion_MarkUserInteracted();

    const size_t route_cnt = sizeof(s_cmd_routes) / sizeof(s_cmd_routes[0]);
    for (size_t i = 0U; i < route_cnt; i++)
    {
        const EspCmdRoute_t *r = &s_cmd_routes[i];
        size_t plen = strlen(r->prefix);
        if (r->exact_match != 0U)
        {
            if (strcmp(s_upper_buf, r->prefix) == 0)
            {
                r->handler("", now);
                return;
            }
        }
        else
        {
            if (strncmp(s_upper_buf, r->prefix, plen) == 0)
            {
                r->handler(s_upper_buf + plen, now);
                return;
            }
        }
    }
}

/* ======================== 对外生命周期与轮询接口 ======================== */

void EspLink_Init(const EspLinkUiHooks_t *ui_hooks)
{
    memset(&s_ui_hooks, 0, sizeof(s_ui_hooks));
    if (ui_hooks != NULL)
    {
        s_ui_hooks = *ui_hooks;
    }
    s_line_len        = 0U;
    s_last_rx_byte_ms = HAL_GetTick();
}

void EspLink_ProcessRx(uint32_t now)
{
    BspUart_EnsureRxArmed(BSP_UART_ESP);

    uint8_t b = 0U;
    while (BspUart_ReadByte(BSP_UART_ESP, &b) != 0U)
    {
        char c = (char)b;
        s_last_rx_byte_ms = now;

        if ((c == '\n') || (c == '\r'))
        {
            if (s_line_len > 0U)
            {
                s_line_buf[s_line_len] = '\0';
                HandleLine(s_line_buf, now);
                s_line_len = 0U;
            }
        }
        else if (s_line_len < (ESP_LINE_MAX_LEN - 1U))
        {
            s_line_buf[s_line_len++] = c;
        }
        else
        {
            s_line_len = 0U;
        }
    }

    if ((s_line_len > 0U) && ((now - s_last_rx_byte_ms) >= 60U))
    {
        s_line_buf[s_line_len] = '\0';
        HandleLine(s_line_buf, now);
        s_line_len = 0U;
    }
}
