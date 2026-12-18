# MT Laser printer — 云端远程网页控制台与订单审核系统

本目录包含 **MT Laser printer** 的多角色远程网页系统（统一登录入口 + 管理员全权控制台 + 普通用户只读监控与下单工作台 + aiohttp/SQLite 鉴权审核服务端），完整同步 PC 桌面端（`pc_client/`）的深炭黑工业控制台 UI 与 `-56.0 mm` 物理空台板基准。

## 目录结构

```text
web/
├── index.html                   # 统一登录入口页（未登录门户）
├── admin.html                   # 管理员全权控制台（设备全权控制 + 订单审核 + 上游 RDK 桥接）
├── user.html                    # 普通用户工作台（仅 2D 排版下单 + 我的订单 + 只读状态与摄像头）
├── css/style.css                # 工业深色主题样式（四象限工作区 + 登录页 + 订单审核卡）
├── js/
│   ├── config.js                # 40W 材料工艺建议、端点与物理基准配置
│   ├── api.js                   # 会话认证 / 订单审核 / RDK X5 实时遥测与控制客户端
│   ├── canvas.js                # 2D 排版与绘图画布（含预览快照与工程序列化/反序列化）
│   ├── login.js                 # 登录页逻辑
│   ├── user_app.js              # 普通用户端逻辑（严禁包含任何硬件控制调用）
│   └── app.js                   # 管理员端逻辑（设备控制 + 订单审核 + 上游桥接）
├── server/
│   ├── app.py                   # aiohttp 服务端（PBKDF2 认证、页面守卫、RBAC 强制拦截、订单审核、上游代理）
│   ├── db.py                    # SQLite 数据层（users / sessions / orders / kv_config / audit_logs）
│   ├── init_accounts.py         # 账号初始化工具（从 JSON/stdin 导入，仓库无明文密码）
│   └── requirements.txt         # Python 依赖（aiohttp）
├── deploy/
│   ├── edge-tunnel-8080.conf    # Nginx 本地 127.0.0.1:8080 反向代理配置（对接 Cloudflare Tunnel）
│   └── mt-laser-web.service     # systemd 守护进程配置
└── tests/
    └── test_web_server.py       # 后端 RBAC 越权拦截、订单审核闭环与前端 DOM 完整性单测
```

## 角色权限矩阵

| 功能模块 | 普通用户 (`user`) | 管理员 (`admin`) |
| --- | :---: | :---: |
| 查看设备实时坐标、温度、进度与围栏 | 只读 | 完整读写 |
| 查看机舱实时摄像头视频流（流畅 / 高清） | 只读观看 & 抓拍对位底图 | 观看 + 硬件瞄准/采点 |
| 2D 画布导入位图/SVG/绘图排版与参数设置 | 允许 | 允许 |
| 提交打印订单 / 查看本人订单 / 撤回待审订单 | 允许 | 允许 |
| 审核所有用户订单（批准打印 / 入队 / 驳回 / 载入画布复查） | 后端 403 拦截 | 允许 |
| ESTOP 急停 / XYZ 运动 / 5%弱光 / 排烟风扇 / 围栏修改 / 原始指令 | 后端 403 拦截 | 允许 |
| 配置云端上游 RDK X5 实机桥接与查看注册账号 | 后端 403 拦截 | 允许 |

## 本地运行与测试

```bash
# 运行后端 RBAC 与订单审核自动化单测
python -m unittest discover -s web/tests -v

# 本地开发启动服务端（默认监听 127.0.0.1:8085）
python web/server/app.py --host 127.0.0.1 --port 8085 --web-root web --db ./tmp_mt_laser.db --uploads ./tmp_uploads
```

## 云端部署说明（Cloudflare Tunnel + Nginx + systemd）

1. 将 `web/` 同步至 `/opt/mt-laser-web/` 并创建虚拟环境安装 `server/requirements.txt`。
2. 通过标准输入调用 `python server/init_accounts.py --db /var/lib/mt-laser-web/mt_laser.db` 初始化管理员与普通用户账号（使用 PBKDF2-HMAC-SHA256 加盐哈希落盘）。
3. 安装 `deploy/mt-laser-web.service` 并启用 `systemctl enable --now mt-laser-web`。
4. 将 `deploy/edge-tunnel-8080.conf` 部署至 Nginx 站点配置并执行 `nginx -t && systemctl reload nginx`，即可通过 Cloudflare Tunnel 绑定的域名 HTTPS 访问。
