/**
 * MT Laser printer 远程网页控制台全局配置文件
 * ---------------------------------------------------------------------------
 * 与 PC 桌面端 (pc_client/) 保持一致的 40W 材料档案、物理基准 (-56.0 mm) 与工作台尺寸。
 * 部署到服务器时，可修改下方默认地址，或直接在右上角「接口配置」弹窗中动态配置（持久化至 localStorage）。
 */
window.APP_CONFIG = {
  /**
   * 通信模式：
   * - 'auto' : 自动探测后端（优先 RDK X5 /api/v1/health，其次通用 REST，无响应自动降级仿真模式）
   * - 'rdk'  : 直连 RDK X5 局域网接口（支持 6 位 PIN 配对 + Bearer Token + /api/v1/ws）
   * - 'rest' : 通用 HTTP REST 轮询模式
   * - 'ws'   : 通用 WebSocket 实时推送 + REST 控制
   * - 'mock' : 纯前端离线仿真演示模式
   */
  transportMode: 'auto',

  /** 后端 HTTP API 基址；同源部署留空 ''，直连 RDK 可填如 'http://10.42.0.101:8090' */
  apiBaseUrl: '',

  /** WebSocket 实时遥测地址；留空按后端类型自动推导 (/api/v1/ws 或 /ws/telemetry) */
  wsUrl: '',

  /** 摄像头实时流与单帧快照接口 */
  cameraStreamUrl: '/api/v1/camera/stream',
  cameraSnapshotUrl: '/api/v1/camera/snapshot',

  /** 轮询周期与看门狗心跳 (ms) */
  pollIntervalMs: 2500,
  diagPollIntervalMs: 3500,
  holdHeartbeatMs: 180,
  requestTimeoutMs: 10000,

  /** 后端 REST 接口映射（兼容 RDK X5 实机接口与通用网关接口） */
  endpoints: {
    health:          '/api/v1/health',
    authLogin:       '/api/v1/auth/login',
    authLogout:      '/api/v1/auth/logout',
    authMe:          '/api/v1/auth/me',
    orders:          '/api/v1/orders',
    adminUsers:      '/api/v1/admin/users',
    adminUpstream:   '/api/v1/admin/upstream',
    adminBridge:     '/api/v1/admin/bridge',
    adminBridgeRotate: '/api/v1/admin/bridge/rotate',
    adminMqttTrace:  '/api/v1/admin/mqtt/trace',
    adminWebhook:    '/api/v1/admin/webhook',
    iotEvents:       '/api/v1/iot/events',
    iotOverview:     '/api/v1/iot/overview',
    iotTimeseries:   '/api/v1/iot/timeseries',
    iotMqttTrace:    '/api/v1/iot/mqtt_trace',
    adminFirmware:   '/api/v1/admin/firmware',
    adminOtaStart:   '/api/v1/admin/ota/start',
    adminOtaTasks:   '/api/v1/admin/ota/tasks',
    adminVisionStatus: '/api/v1/admin/vision/status',
    adminVisionConfig: '/api/v1/admin/vision/config',
    adminVisionTestFrame: '/api/v1/admin/vision/test_frame',
    slicePreview:    '/api/v1/slice/preview',
    sliceInspectMtjob: '/api/v1/slice/inspect_mtjob',
    sliceRepackMtjob: '/api/v1/slice/repack_mtjob',
    devices:         '/api/v1/devices',
    pair:            '/api/v1/pair',
    deviceInfo:      '/api/v1/device/info',
    deviceStatus:    '/api/v1/device/status',
    diagnostics:     '/api/v1/device/diagnostics',
    jog:             '/api/v1/control/jog',
    calHeight:       '/api/v1/calibration/height',
    calRegion:       '/api/v1/calibration/region',
    jobs:            '/api/v1/jobs',
    command:         '/api/v1/command',
    jobControl:      '/api/v1/job/control',
    cameraStream:    '/api/v1/camera/stream',
    cameraSnapshot:  '/api/v1/camera/snapshot',
    timelapseMedia:  '/api/v1/media/timelapse',
    logs:            '/api/v1/logs',
  },

  /** 机械平台与物理基准（与 STM32 / RDK / PC 端严格一致） */
  machine: {
    deviceId: 'MT_LP_F407VG_01',
    name: 'MT Laser printer',
    maxX: 280.0,
    maxY: 180.0,
    zBedMm: -56.0,
    zMinMm: -56.0,
    zMaxMm: 0.0,
    beltMmPerRev: 40.0,
    maxRpm: 180,
    maxZRpm: 120,
    demoShapes: [
      { id: 0, name: '圆形',     code: 'CIRCLE',    desc: '平滑闭环圆轨迹' },
      { id: 1, name: '正三角形', code: 'TRIANGLE',  desc: '等边三角形轮廓演示' },
      { id: 2, name: '等腰梯形', code: 'TRAPEZOID', desc: '等腰梯形轮廓演示' },
      { id: 3, name: '正方形',   code: 'SQUARE',    desc: '标准正方形包络测试' },
      { id: 4, name: '菱形',     code: 'DIAMOND',   desc: '45° 斜向双轴协同菱形' },
      { id: 5, name: '横八字形', code: 'FIGURE8',   desc: '利萨茹 ∞ 连续平滑轨迹' },
      { id: 6, name: '五角星',   code: 'STAR',      desc: '多折角高精度路径测试' },
    ],
  },

  /** 40W 450nm 料板工艺建议库（与 pc_client/slicer/material_presets.py 同步，仅提供建议，不截断对象独立功率） */
  materialPresets: {
    '3mm 椴木板': {
      thicknessMm: 3.0,
      raster_engrave: { power: 550, speed: 30.0, minPower: 0, passes: 1, zStep: 0.0 },
      vector_engrave: { power: 650, speed: 35.0, minPower: 0, passes: 1, zStep: 0.0 },
      fill_engrave:   { power: 700, speed: 40.0, minPower: 0, passes: 1, zStep: 0.0 },
      score_halfcut:  { power: 850, speed: 18.0, minPower: 0, passes: 1, zStep: 0.0 },
      through_cut:    { power: 1000, speed: 5.0, minPower: 0, passes: 2, zStep: 0.0 },
    },
    '5mm 椴木/胶合板': {
      thicknessMm: 5.0,
      raster_engrave: { power: 520, speed: 55.0, minPower: 0, passes: 1, zStep: 0.0 },
      vector_engrave: { power: 580, speed: 45.0, minPower: 0, passes: 1, zStep: 0.0 },
      fill_engrave:   { power: 580, speed: 50.0, minPower: 0, passes: 1, zStep: 0.0 },
      score_halfcut:  { power: 800, speed: 18.0, minPower: 0, passes: 1, zStep: 0.0 },
      through_cut:    { power: 1000, speed: 4.0, minPower: 0, passes: 3, zStep: 1.5 },
    },
    '瓦楞纸板 (3mm)': {
      thicknessMm: 3.0,
      raster_engrave: { power: 260, speed: 45.0, minPower: 0, passes: 1, zStep: 0.0 },
      vector_engrave: { power: 320, speed: 40.0, minPower: 0, passes: 1, zStep: 0.0 },
      fill_engrave:   { power: 320, speed: 45.0, minPower: 0, passes: 1, zStep: 0.0 },
      score_halfcut:  { power: 600, speed: 15.0, minPower: 0, passes: 1, zStep: 0.0 },
      through_cut:    { power: 900, speed: 3.0,  minPower: 0, passes: 2, zStep: 0.0 },
    },
    '牛皮纸 / 卡纸': {
      thicknessMm: 0.4,
      raster_engrave: { power: 220, speed: 60.0, minPower: 0, passes: 1, zStep: 0.0 },
      vector_engrave: { power: 250, speed: 60.0, minPower: 0, passes: 1, zStep: 0.0 },
      fill_engrave:   { power: 250, speed: 60.0, minPower: 0, passes: 1, zStep: 0.0 },
      score_halfcut:  { power: 320, speed: 35.0, minPower: 0, passes: 1, zStep: 0.0 },
      through_cut:    { power: 520, speed: 12.0, minPower: 0, passes: 2, zStep: 0.0 },
    },
    '3mm 黑色亚克力': {
      thicknessMm: 3.0,
      raster_engrave: { power: 450, speed: 55.0, minPower: 0, passes: 1, zStep: 0.0 },
      vector_engrave: { power: 550, speed: 45.0, minPower: 0, passes: 1, zStep: 0.0 },
      fill_engrave:   { power: 520, speed: 50.0, minPower: 0, passes: 1, zStep: 0.0 },
      score_halfcut:  { power: 750, speed: 25.0, minPower: 0, passes: 1, zStep: 0.0 },
      through_cut:    { power: 950, speed: 10.0, minPower: 0, passes: 1, zStep: 0.0 },
    },
    '皮革 (2mm)': {
      thicknessMm: 2.0,
      raster_engrave: { power: 320, speed: 60.0, minPower: 0, passes: 1, zStep: 0.0 },
      vector_engrave: { power: 380, speed: 55.0, minPower: 0, passes: 1, zStep: 0.0 },
      fill_engrave:   { power: 380, speed: 55.0, minPower: 0, passes: 1, zStep: 0.0 },
      score_halfcut:  { power: 550, speed: 35.0, minPower: 0, passes: 1, zStep: 0.0 },
      through_cut:    { power: 750, speed: 20.0, minPower: 0, passes: 1, zStep: 0.0 },
    },
    '阳极氧化铝': {
      thicknessMm: 1.0,
      raster_engrave: { power: 650, speed: 50.0, minPower: 0, passes: 1, zStep: 0.0 },
      vector_engrave: { power: 750, speed: 40.0, minPower: 0, passes: 1, zStep: 0.0 },
      fill_engrave:   { power: 720, speed: 45.0, minPower: 0, passes: 1, zStep: 0.0 },
      score_halfcut:  { power: 850, speed: 30.0, minPower: 0, passes: 1, zStep: 0.0 },
      through_cut:    { power: 950, speed: 25.0, minPower: 0, passes: 1, zStep: 0.0 },
    },
  },
};
