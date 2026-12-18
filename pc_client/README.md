# MT-Laser Studio · PC 桌面切片与局域网监控客户端

面向 40W 450 nm CoreXY 激光雕刻/切割机的跨平台桌面端软件（Windows / Linux / macOS），与 RDK X5 触屏中枢共享统一的 `.mtjob` 切片与多边形围栏安全校验库。

## 核心能力

- **多格式导入**：支持纯 Python SVG（含贝塞尔/圆弧自适应离散，弦高 `<= 0.05 mm`）、位图（PNG/JPG/BMP 灰度化 + 阈值 / Floyd-Steinberg / Atkinson 抖动 + 双向 Zigzag RLE + `6 mm` Overscan）及 LightBurn / LaserGRBL GRBL G-code 子集。
- **40W 料板 × 内容两级动态调光**：内置 3mm/5mm 椴木、牛皮纸、黑色亚克力、2mm 皮革、阳极氧化铝 6 大工艺档案与 `P_cap` 功率安全上限，并一键生成 40W 功率 × 速度测试网格。
- **路径优化与多遍下沉**：`< 0.05 mm` 微段过滤、共线合并、闭合轮廓内孔优先拓扑排序、最近邻 + 2-opt TSP 空移优化，以及严格钳位 `Z >= -56.0 mm` 的多遍切割 Z 步进。
- **严格围栏安全拦截**：画布实时同步 RDK X5 绿色矩形/异形围栏，**任意带光越界子段精确加粗标红（`#ef4444`）**，且强制禁用导出、「仅加入 RDK 队列」与「发送并自动打印」按钮（绝不静默裁剪）。
- **局域网发现、配对与监控**：mDNS（`_mtlaser._tcp.local.`）自动发现 + 6 位 PIN 配对免密持久化、10 Hz WebSocket 状态同步、流畅 10fps / 高清 2fps 摄像头 MJPEG 拉流与断线重连、摄像头拍照叠加画布底图、**单次任务延时摄影开关（默认关闭）**及历史 MP4 下载。

## 快速运行

在仓库根目录执行：

```powershell
pip install -r pc_client/requirements.txt
python -m pc_client.main --host 10.42.0.101 --port 8090
```

## 运行单元测试

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m unittest discover -s pc_client/tests -v
```

## Windows 打包独立可执行文件

确保已安装 `pyinstaller`，然后在 PowerShell 执行：

```powershell
.\pc_client\build_windows.ps1
```

产物将输出至 `pc_client/dist/MT-Laser-Studio.exe`（自动打包共享的 `rdk_x5/mt_laser_device/mt_job.py` 协议与围栏几何校验模块）。
