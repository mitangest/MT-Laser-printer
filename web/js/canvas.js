/**
 * MT Laser printer 2D 交互式排版、矢量绘图与安全围栏画布引擎
 * ---------------------------------------------------------------------------
 * 与 PC 桌面端 pc_client/ui/canvas.py 保持一致的核心体验：
 * - 280 × 180 mm 工作台（左上原点 (0,0)，20/40mm 网格刻度，X/Y 限位翠绿边，实时激光头光斑）
 * - 无滚动条漫游：右键按住拖动画布平移、滚轮以指针为中心缩放、抓手工具平移
 * - 多图排版：左键拖图移动、8 手柄缩放（支持锁比例）、无损裁剪模式、组合整体联动
 * - 基础图形与手绘：直线/矩形/圆角/圆与椭圆/三角/多边/星形/折线/自由手绘/橡皮擦 + 撤销重做
 * - 打印板安全围栏拖拽调节 + 实时越界精确加粗标红拦截
 */

export const PROCESS_COLORS = {
  vector_engrave: '#F59E0B',
  fill_engrave:   '#FB923C',
  score_halfcut:  '#A855F7',
  through_cut:    '#38BDF8',
  raster_engrave: '#9CA3AF',
};

export const PROCESS_TAGS = {
  vector_engrave: '线雕',
  fill_engrave:   '深雕',
  score_halfcut:  '半切',
  through_cut:    '切割',
  raster_engrave: '光栅',
};

let _uidSeq = 1;
function nextUid(prefix = 'obj') {
  _uidSeq += 1;
  return `${prefix}_${Date.now().toString(36)}_${_uidSeq}`;
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function pointInPoly(x, y, poly) {
  let inside = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const xi = poly[i][0], yi = poly[i][1];
    const xj = poly[j][0], yj = poly[j][1];
    const intersect = ((yi > y) !== (yj > y)) && (x <= ((xj - xi) * (y - yi)) / (yj - yi + 1e-12) + xi);
    if (intersect) inside = !inside;
  }
  return inside;
}

function distPtToSeg(px, py, ax, ay, bx, by) {
  const dx = bx - ax, dy = by - ay;
  const len2 = dx * dx + dy * dy;
  if (len2 < 1e-9) return Math.hypot(px - ax, py - ay);
  const t = clamp(((px - ax) * dx + (py - ay) * dy) / len2, 0, 1);
  return Math.hypot(px - (ax + t * dx), py - (ay + t * dy));
}

function rdpSimplify(pts, eps) {
  if (pts.length <= 2) return pts;
  let maxD = 0, idx = 0;
  const a = pts[0], b = pts[pts.length - 1];
  for (let i = 1; i < pts.length - 1; i++) {
    const d = distPtToSeg(pts[i][0], pts[i][1], a[0], a[1], b[0], b[1]);
    if (d > maxD) { maxD = d; idx = i; }
  }
  if (maxD > eps) {
    const left = rdpSimplify(pts.slice(0, idx + 1), eps);
    const right = rdpSimplify(pts.slice(idx), eps);
    return left.slice(0, -1).concat(right);
  }
  return [a, b];
}

/** 根据归一化局部路径生成基础图形 [0..w, 0..h] */
export function buildShapeLocalPaths(shapeKind, w, h, opts = {}) {
  const cw = Math.max(1, w);
  const ch = Math.max(1, h);
  if (shapeKind === 'line') {
    return [{ points: [[0, ch * 0.5], [cw, ch * 0.5]], closed: false }];
  }
  if (shapeKind === 'rect') {
    return [{ points: [[0, 0], [cw, 0], [cw, ch], [0, ch], [0, 0]], closed: true }];
  }
  if (shapeKind === 'round_rect') {
    const r = clamp(Number(opts.cornerRadius ?? 4), 0, Math.min(cw, ch) * 0.49);
    if (r < 0.2) return buildShapeLocalPaths('rect', cw, ch);
    const pts = [];
    const arc = (cx, cy, a0, a1) => {
      const steps = 8;
      for (let i = 0; i <= steps; i++) {
        const a = a0 + (a1 - a0) * (i / steps);
        pts.push([cx + r * Math.cos(a), cy + r * Math.sin(a)]);
      }
    };
    arc(cw - r, r, -Math.PI / 2, 0);
    arc(cw - r, ch - r, 0, Math.PI / 2);
    arc(r, ch - r, Math.PI / 2, Math.PI);
    arc(r, r, Math.PI, Math.PI * 1.5);
    pts.push(pts[0]);
    return [{ points: pts, closed: true }];
  }
  if (shapeKind === 'ellipse') {
    const pts = [];
    const n = 48;
    for (let i = 0; i <= n; i++) {
      const a = (i / n) * Math.PI * 2;
      pts.push([cw * 0.5 + cw * 0.5 * Math.cos(a), ch * 0.5 + ch * 0.5 * Math.sin(a)]);
    }
    return [{ points: pts, closed: true }];
  }
  if (shapeKind === 'triangle') {
    return [{ points: [[cw * 0.5, 0], [cw, ch], [0, ch], [cw * 0.5, 0]], closed: true }];
  }
  if (shapeKind === 'polygon_reg') {
    const sides = clamp(Math.round(Number(opts.sides ?? 6)), 3, 16);
    const pts = [];
    for (let i = 0; i <= sides; i++) {
      const a = -Math.PI / 2 + (i / sides) * Math.PI * 2;
      pts.push([cw * 0.5 + cw * 0.5 * Math.cos(a), ch * 0.5 + ch * 0.5 * Math.sin(a)]);
    }
    return [{ points: pts, closed: true }];
  }
  if (shapeKind === 'star') {
    const pts = [];
    for (let i = 0; i <= 10; i++) {
      const a = -Math.PI / 2 + (i / 10) * Math.PI * 2;
      const rad = i % 2 === 0 ? 0.5 : 0.21;
      pts.push([cw * 0.5 + cw * rad * Math.cos(a), ch * 0.5 + ch * rad * Math.sin(a)]);
    }
    return [{ points: pts, closed: true }];
  }
  return buildShapeLocalPaths('rect', cw, ch);
}

export class WorkspaceCanvas2D {
  constructor(canvasEl, machineCfg, callbacks = {}) {
    this.canvas = canvasEl;
    this.ctx = canvasEl.getContext('2d');
    this.maxX = Number(machineCfg.maxX) || 280.0;
    this.maxY = Number(machineCfg.maxY) || 180.0;
    this.cb = callbacks;

    // 视图变换（mm -> px：px = viewOffsetX + mm * viewScale）
    this.viewW = 600;
    this.viewH = 400;
    this.viewScale = 2.0;
    this.viewOffsetX = 40;
    this.viewOffsetY = 56;
    this._fittedOnce = false;

    // 业务对象与交互状态
    this.objects = [];
    this.selectedId = null;
    this.selectedGroupId = null;
    this.toolMode = 'select';
    this.drawProc = 'vector_engrave';
    this.drawCornerRadius = 4.0;
    this.drawPolySides = 6;
    this.freehandSmooth = 2;
    this.freehandAutoClose = 3.0;
    this.lockAspect = true;
    this.cropMode = false;
    this.fenceEditMode = false;

    // 打印板安全围栏（默认启用 15..245 × 15..165，null 表示全幅面）
    this.regionPolygon = [[15, 15], [245, 15], [245, 165], [15, 165]];
    this.underlayImg = null;

    // 激光头遥测与轨迹
    this.head = { x: this.maxX / 2, y: this.maxY / 2, laserPower: 0, limitX: false, limitY: false, state: 'IDLE' };
    this.trail = [];
    this.maxTrailPoints = 500;
    this.oobIds = new Set();
    this.lastValidation = { ok: false, summary: '尚未导入图稿' };

    // 撤销 / 重做栈（最多 40 步）
    this._undoStack = [];
    this._redoStack = [];
    this._maxHistory = 40;

    // 指针拖拽状态机
    this._drag = null;
    this._polylinePts = [];
    this._hoverPtMm = null;

    this._bindEvents();
    this.resize();
    this.fitBed();
    this.validateAndNotify();
  }

  /* ==================== 坐标转换与视口控制 ==================== */

  resize() {
    const parent = this.canvas.parentElement;
    if (!parent) return;
    const rect = parent.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.canvas.width = Math.round(rect.width * dpr);
    this.canvas.height = Math.round(rect.height * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.viewW = rect.width;
    this.viewH = rect.height;
    if (!this._fittedOnce) {
      this._fittedOnce = true;
      this.fitBed();
    } else {
      this.render();
    }
  }

  fitBed() {
    const padX = 36;
    const padTop = 52; // 顶部预留给 HUD 芯片，绝不遮挡 0..280 标尺
    const padBottom = 22;
    const availW = Math.max(80, this.viewW - padX * 2);
    const availH = Math.max(60, this.viewH - padTop - padBottom);
    this.viewScale = Math.min(availW / this.maxX, availH / this.maxY);
    const bedW = this.maxX * this.viewScale;
    const bedH = this.maxY * this.viewScale;
    this.viewOffsetX = (this.viewW - bedW) * 0.5;
    this.viewOffsetY = padTop + (availH - bedH) * 0.5;
    this.render();
  }

  zoomBy(factor, pivotPx = null) {
    const nextScale = clamp(this.viewScale * factor, 0.45, 16.0);
    const px = pivotPx ? pivotPx.x : this.viewW * 0.5;
    const py = pivotPx ? pivotPx.y : this.viewH * 0.5;
    const mmX = (px - this.viewOffsetX) / this.viewScale;
    const mmY = (py - this.viewOffsetY) / this.viewScale;
    this.viewScale = nextScale;
    this.viewOffsetX = px - mmX * this.viewScale;
    this.viewOffsetY = py - mmY * this.viewScale;
    this.render();
  }

  mmToPx(xMm, yMm) {
    return { x: this.viewOffsetX + xMm * this.viewScale, y: this.viewOffsetY + yMm * this.viewScale };
  }

  clientToPx(clientX, clientY) {
    const r = this.canvas.getBoundingClientRect();
    return { x: clientX - r.left, y: clientY - r.top };
  }

  clientToMm(clientX, clientY) {
    const p = this.clientToPx(clientX, clientY);
    return { x: (p.x - this.viewOffsetX) / this.viewScale, y: (p.y - this.viewOffsetY) / this.viewScale };
  }

  /* ==================== 撤销 / 重做历史 ==================== */

  _snapshotState() {
    return {
      objects: this.objects.map((o) => ({
        ...o,
        img: o.img || null,
        cropBox: o.cropBox ? [...o.cropBox] : [0, 0, 1, 1],
        rasterParams: o.rasterParams ? { ...o.rasterParams } : null,
        presetParams: o.presetParams ? { ...o.presetParams } : null,
        paths: o.paths ? o.paths.map((p) => ({ closed: p.closed, points: p.points.map((pt) => [pt[0], pt[1]]) })) : null,
      })),
      selectedId: this.selectedId,
      selectedGroupId: this.selectedGroupId,
    };
  }

  _pushUndo() {
    this._undoStack.push(this._snapshotState());
    if (this._undoStack.length > this._maxHistory) this._undoStack.shift();
    this._redoStack = [];
    this._emitHistory();
  }

  _restoreState(snap) {
    this.objects = snap.objects.map((o) => ({
      ...o,
      img: o.img || null,
      cropBox: o.cropBox ? [...o.cropBox] : [0, 0, 1, 1],
      rasterParams: o.rasterParams ? { ...o.rasterParams } : null,
      presetParams: o.presetParams ? { ...o.presetParams } : null,
      paths: o.paths ? o.paths.map((p) => ({ closed: p.closed, points: p.points.map((pt) => [pt[0], pt[1]]) })) : null,
    }));
    this.selectedId = snap.selectedId;
    this.selectedGroupId = snap.selectedGroupId;
    this._emitHistory();
    this.notifyChanged();
  }

  undo() {
    if (!this._undoStack.length) return false;
    this._redoStack.push(this._snapshotState());
    this._restoreState(this._undoStack.pop());
    return true;
  }

  redo() {
    if (!this._redoStack.length) return false;
    this._undoStack.push(this._snapshotState());
    this._restoreState(this._redoStack.pop());
    return true;
  }

  _emitHistory() {
    this.cb.onHistoryChanged?.(this._undoStack.length > 0, this._redoStack.length > 0);
  }

  /* ==================== 对象查询与组合操作 ==================== */

  getObject(id) {
    return this.objects.find((o) => o.id === id) || null;
  }

  selectedObject() {
    return this.selectedId ? this.getObject(this.selectedId) : null;
  }

  getGroupMembers(gid) {
    return gid ? this.objects.filter((o) => o.groupId === gid) : [];
  }

  getActiveMembers() {
    if (this.selectedGroupId) {
      const m = this.getGroupMembers(this.selectedGroupId);
      if (m.length) return m;
    }
    const sel = this.selectedObject();
    if (!sel) return [];
    if (sel.groupId) return this.getGroupMembers(sel.groupId);
    return [sel];
  }

  getObjectBounds(o) {
    return { x0: o.x, y0: o.y, x1: o.x + o.w, y1: o.y + o.h, w: o.w, h: o.h };
  }

  getSelectionBounds() {
    const members = this.getActiveMembers();
    if (!members.length) return null;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const o of members) {
      x0 = Math.min(x0, o.x);
      y0 = Math.min(y0, o.y);
      x1 = Math.max(x1, o.x + o.w);
      y1 = Math.max(y1, o.y + o.h);
    }
    return { x0, y0, x1, y1, w: x1 - x0, h: y1 - y0 };
  }

  selectObject(id) {
    this.selectedGroupId = null;
    this.selectedId = id;
    if (!id || this.getObject(id)?.kind !== 'raster') {
      this.cropMode = false;
    }
    this.cb.onSelectionChanged?.(this.selectedObject(), null);
    this.render();
  }

  selectGroup(gid) {
    const members = this.getGroupMembers(gid);
    if (members.length < 2) return;
    this.selectedGroupId = gid;
    this.selectedId = members[0].id;
    this.cropMode = false;
    this.cb.onSelectionChanged?.(null, gid);
    this.render();
  }

  groupObjects(ids, groupName = '') {
    const valid = ids.map((id) => this.getObject(id)).filter(Boolean);
    if (valid.length < 2) return null;
    this._pushUndo();
    const gid = nextUid('grp');
    const name = groupName || `${valid[0].name.replace(/\.[^.]+$/, '')}_组合`;
    valid.forEach((o) => {
      o.groupId = gid;
      o.groupName = name;
    });
    this.selectedGroupId = gid;
    this.selectedId = valid[0].id;
    this.notifyChanged();
    return gid;
  }

  ungroupActive() {
    const gid = this.selectedGroupId || this.selectedObject()?.groupId;
    if (!gid) return false;
    const members = this.getGroupMembers(gid);
    if (!members.length) return false;
    this._pushUndo();
    members.forEach((o) => { o.groupId = null; o.groupName = ''; });
    this.selectedGroupId = null;
    this.selectedId = members[0].id;
    this.notifyChanged();
    return true;
  }

  renameGroup(gid, newName) {
    const members = this.getGroupMembers(gid);
    if (!members.length) return;
    const clean = String(newName || '').trim() || '组合';
    members.forEach((o) => { o.groupName = clean; });
    this.notifyChanged();
  }

  /* ==================== 对象增删改查 ==================== */

  _defaultPlace(w, h) {
    const idx = this.objects.length % 6;
    const shift = idx * 6;
    if (this.regionPolygon && this.regionPolygon.length >= 3) {
      const xs = this.regionPolygon.map((p) => p[0]);
      const ys = this.regionPolygon.map((p) => p[1]);
      const cx = (Math.min(...xs) + Math.max(...xs)) * 0.5;
      const cy = (Math.min(...ys) + Math.max(...ys)) * 0.5;
      return {
        x: clamp(Number((cx - w * 0.5 + shift).toFixed(1)), 2, Math.max(2, this.maxX - w)),
        y: clamp(Number((cy - h * 0.5 + shift).toFixed(1)), 2, Math.max(2, this.maxY - h)),
      };
    }
    return { x: 25 + shift, y: 25 + shift };
  }

  addRasterImage(imgEl, name, widthMm = 60, matDefaults = null) {
    this._pushUndo();
    const aspect = (imgEl.naturalHeight || imgEl.height || 1) / Math.max(1, imgEl.naturalWidth || imgEl.width || 1);
    const w = clamp(widthMm, 10, 220);
    const h = Number(clamp(w * aspect, 10, 150).toFixed(1));
    const pos = this._defaultPlace(w, h);
    const rasDef = matDefaults?.raster_engrave || { power: 550, speed: 30.0 };
    const obj = {
      id: nextUid('ras'),
      kind: 'raster',
      name: name || `位图_${this.objects.length + 1}`,
      x: pos.x,
      y: pos.y,
      w,
      h,
      baseW: w,
      baseH: h,
      rotation: 0,
      img: imgEl,
      srcW: imgEl.naturalWidth || imgEl.width || 0,
      srcH: imgEl.naturalHeight || imgEl.height || 0,
      cropBox: [0, 0, 1, 1],
      groupId: null,
      groupName: '',
      rasterParams: {
        power: rasDef.power,
        speed: rasDef.speed,
        mode: 'grayscale_256',
        gamma: 1.0,
        dotGain: 0,
        sharpen: 0.0,
        preserveNativeRes: true,
        islandMode: false,
        lineInterval: 0.15,
        overscan: 6.0,
        backlash: 0.0,
        scanAxis: 'x',
        bidirectional: false,
        customLocked: false,
      },
    };
    this.objects.push(obj);
    this.selectedGroupId = null;
    this.selectedId = obj.id;
    this.notifyChanged();
    return obj;
  }

  addVectorObject({ name, shapeKind = 'custom', x, y, w, h, paths, processType, cornerRadius = 0, matDefaults = null, groupId = null, groupName = '' }) {
    this._pushUndo();
    const pt = processType || this.drawProc || 'vector_engrave';
    const def = matDefaults?.[pt] || { power: 650, speed: 35.0, minPower: 0, passes: 1, zStep: 0.0 };
    const pos = (x !== undefined && y !== undefined) ? { x, y } : this._defaultPlace(w, h);
    const obj = {
      id: nextUid('vec'),
      kind: 'vector',
      shapeKind,
      name: name || `图形_${this.objects.length + 1}`,
      x: Number(pos.x.toFixed(1)),
      y: Number(pos.y.toFixed(1)),
      w: Math.max(1, Number(w.toFixed(1))),
      h: Math.max(1, Number(h.toFixed(1))),
      baseW: Math.max(1, Number(w.toFixed(1))),
      baseH: Math.max(1, Number(h.toFixed(1))),
      rotation: 0,
      cornerRadius,
      paths: paths || buildShapeLocalPaths(shapeKind, w, h, { cornerRadius }),
      processType: pt,
      power: def.power,
      minPower: def.minPower ?? 0,
      speed: def.speed,
      passes: def.passes ?? 1,
      zStep: def.zStep ?? 0.0,
      customLocked: false,
      groupId,
      groupName,
    };
    this.objects.push(obj);
    this.selectedGroupId = null;
    this.selectedId = obj.id;
    this.notifyChanged();
    return obj;
  }

  addPresetCalibration(axis = 'x') {
    this._pushUndo();
    const w = axis === 'y' ? 32 : 52;
    const h = axis === 'y' ? 52 : 32;
    const pos = this._defaultPlace(w, h);
    const obj = {
      id: nextUid('cal'),
      kind: 'preset',
      name: `双向对齐标尺_${axis.toUpperCase()}`,
      x: pos.x,
      y: pos.y,
      w,
      h,
      baseW: w,
      baseH: h,
      rotation: 0,
      groupId: null,
      groupName: '',
      presetParams: { power: 300, speed: 40.0, overscan: 6.0, scanAxis: axis },
    };
    this.objects.push(obj);
    this.selectedGroupId = null;
    this.selectedId = obj.id;
    this.notifyChanged();
    return obj;
  }

  addTestGrid(matDefaults = null) {
    const paths = [];
    const cell = 10, gap = 3;
    const powers = [200, 400, 600, 800, 1000];
    const speeds = [15, 25, 40, 60];
    for (let r = 0; r < 4; r++) {
      for (let c = 0; c < 5; c++) {
        const x0 = c * (cell + gap);
        const y0 = r * (cell + gap);
        const pwr = powers[c];
        const spd = speeds[r];
        paths.push({ closed: true, power_permille: pwr, speed_mm_s: spd, points: [[x0, y0], [x0 + cell, y0], [x0 + cell, y0 + cell], [x0, y0 + cell], [x0, y0]] });
        paths.push({ closed: false, power_permille: pwr, speed_mm_s: spd, points: [[x0 + 1, y0 + cell * 0.5], [x0 + cell - 1, y0 + cell * 0.5]] });
      }
    }
    return this.addVectorObject({
      name: '40W_功率速度测试网格',
      shapeKind: 'custom',
      w: 5 * cell + 4 * gap,
      h: 4 * cell + 3 * gap,
      paths,
      processType: 'vector_engrave',
      matDefaults,
    });
  }

  duplicateSelected() {
    const members = this.getActiveMembers();
    if (!members.length) return;
    this._pushUndo();
    const newGid = members.length > 1 ? nextUid('grp') : null;
    const clones = members.map((o) => ({
      ...o,
      id: nextUid(o.kind === 'raster' ? 'ras' : 'vec'),
      name: `${o.name}_副本`,
      x: Number(clamp(o.x + 8, 0, Math.max(0, this.maxX - o.w)).toFixed(1)),
      y: Number(clamp(o.y + 8, 0, Math.max(0, this.maxY - o.h)).toFixed(1)),
      cropBox: o.cropBox ? [...o.cropBox] : [0, 0, 1, 1],
      rasterParams: o.rasterParams ? { ...o.rasterParams } : null,
      presetParams: o.presetParams ? { ...o.presetParams } : null,
      paths: o.paths ? o.paths.map((p) => ({ closed: p.closed, points: p.points.map((pt) => [pt[0], pt[1]]) })) : null,
      groupId: newGid,
      groupName: newGid ? `${o.groupName || '组合'}_副本` : '',
    }));
    this.objects.push(...clones);
    this.selectedGroupId = newGid;
    this.selectedId = clones[0].id;
    this.notifyChanged();
  }

  removeSelected() {
    const toRemove = new Set();
    if (this.selectedGroupId) {
      this.getGroupMembers(this.selectedGroupId).forEach((o) => toRemove.add(o.id));
    } else if (this.selectedId) {
      toRemove.add(this.selectedId);
    }
    if (!toRemove.size) return;
    this._pushUndo();
    this.objects = this.objects.filter((o) => !toRemove.has(o.id));
    this._cleanupSingletons();
    this.selectedGroupId = null;
    this.selectedId = this.objects.length ? this.objects[this.objects.length - 1].id : null;
    this.cropMode = false;
    this.notifyChanged();
  }

  moveSelectedOrder(delta) {
    if (!this.selectedId) return;
    const idx = this.objects.findIndex((o) => o.id === this.selectedId);
    if (idx < 0) return;
    const target = clamp(idx + delta, 0, this.objects.length - 1);
    if (target === idx) return;
    this._pushUndo();
    const [item] = this.objects.splice(idx, 1);
    this.objects.splice(target, 0, item);
    this.notifyChanged();
  }

  clearAll() {
    if (!this.objects.length) return;
    this._pushUndo();
    this.objects = [];
    this.selectedId = null;
    this.selectedGroupId = null;
    this.cropMode = false;
    this.notifyChanged();
  }

  /** 导出缩放后的当前画布快照（用于订单审核预览图） */
  exportPreviewDataUrl(maxWidth = 640) {
    try {
      const src = this.canvas;
      if (!src || !src.width || !src.height) return '';
      const scale = Math.min(1, maxWidth / src.width);
      const off = document.createElement('canvas');
      off.width = Math.max(1, Math.round(src.width * scale));
      off.height = Math.max(1, Math.round(src.height * scale));
      const ctx = off.getContext('2d');
      ctx.fillStyle = '#0D0E10';
      ctx.fillRect(0, 0, off.width, off.height);
      ctx.drawImage(src, 0, 0, off.width, off.height);
      return off.toDataURL('image/jpeg', 0.82);
    } catch {
      return '';
    }
  }

  /** 导出位图对象的白底合成高保真图片 Data URL（支持裁剪与分辨率上限） */
  getRasterDataUrl(obj, maxSide = 1200, applyCrop = false) {
    if (!obj || obj.kind !== 'raster' || !obj.img) return '';
    try {
      const nw = obj.img.naturalWidth || obj.img.width || 1;
      const nh = obj.img.naturalHeight || obj.img.height || 1;
      let sx = 0, sy = 0, sw = nw, sh = nh;
      if (applyCrop && Array.isArray(obj.cropBox) && obj.cropBox.length === 4) {
        const [cl, ct, cr, cb] = obj.cropBox;
        sx = Math.max(0, Math.floor(cl * nw));
        sy = Math.max(0, Math.floor(ct * nh));
        sw = Math.max(1, Math.round((cr - cl) * nw));
        sh = Math.max(1, Math.round((cb - ct) * nh));
      }
      const s = Math.min(1, maxSide / Math.max(sw, sh));
      const off = document.createElement('canvas');
      off.width = Math.max(1, Math.round(sw * s));
      off.height = Math.max(1, Math.round(sh * s));
      const ctx = off.getContext('2d');
      ctx.fillStyle = '#FFFFFF';
      ctx.fillRect(0, 0, off.width, off.height);
      ctx.drawImage(obj.img, sx, sy, sw, sh, 0, 0, off.width, off.height);
      return off.width * off.height <= 420000
        ? off.toDataURL('image/png')
        : off.toDataURL('image/jpeg', 0.92);
    } catch {
      return '';
    }
  }

  /** 将画布所有对象序列化为可跨端高精度切片与复现的 JSON 数组 */
  exportProjectObjects() {
    return this.objects.map((o) => {
      const base = {
        id: o.id,
        kind: o.kind,
        name: o.name,
        x: Number(o.x.toFixed(3)),
        y: Number(o.y.toFixed(3)),
        w: Number(o.w.toFixed(3)),
        h: Number(o.h.toFixed(3)),
        rotation: Number((o.rotation || 0).toFixed(2)),
        groupId: o.groupId || null,
        groupName: o.groupName || '',
      };
      if (o.kind === 'raster') {
        const fullUrl = this.getRasterDataUrl(o, 1200, false);
        return {
          ...base,
          srcW: o.srcW || 0,
          srcH: o.srcH || 0,
          cropBox: o.cropBox || [0, 0, 1, 1],
          rasterParams: o.rasterParams,
          rasterDataUrl: fullUrl,
        };
      }
      if (o.kind === 'preset') {
        return { ...base, presetParams: o.presetParams };
      }
      const compactPaths = (o.paths || []).map((p) => {
        const item = {
          closed: Boolean(p.closed),
          points: (p.points || []).map((pt) => [Number(pt[0].toFixed(3)), Number(pt[1].toFixed(3))]),
        };
        if (p.power_permille !== undefined && p.power_permille !== null) item.power_permille = p.power_permille;
        if (p.speed_mm_s !== undefined && p.speed_mm_s !== null) item.speed_mm_s = p.speed_mm_s;
        return item;
      });
      return {
        ...base,
        shapeKind: o.shapeKind || 'custom',
        cornerRadius: o.cornerRadius || 0,
        paths: compactPaths,
        processType: o.processType || 'vector_engrave',
        power: o.power,
        minPower: o.minPower,
        speed: o.speed,
        passes: o.passes,
        zStep: o.zStep,
        customLocked: Boolean(o.customLocked),
      };
    });
  }

  /** 从订单工程 JSON 恢复画布对象（管理员复查排版专用） */
  async loadProjectObjects(items = [], matDefaults = null) {
    this._pushUndo();
    this.objects = [];
    this.selectedId = null;
    this.selectedGroupId = null;
    this.cropMode = false;

    for (const raw of items || []) {
      if (!raw || typeof raw !== 'object') continue;
      const imgSrc = raw.rasterDataUrl || raw.rasterThumbUrl || '';
      if (raw.kind === 'raster' && imgSrc) {
        const img = await new Promise((resolve) => {
          const el = new Image();
          el.onload = () => resolve(el);
          el.onerror = () => resolve(null);
          el.src = imgSrc;
        });
        if (img) {
          this.objects.push({
            id: raw.id || nextUid('ras'),
            kind: 'raster',
            name: raw.name || '用户位图',
            x: Number(raw.x ?? 25),
            y: Number(raw.y ?? 25),
            w: Math.max(5, Number(raw.w ?? 60)),
            h: Math.max(5, Number(raw.h ?? 60)),
            baseW: Math.max(5, Number(raw.w ?? 60)),
            baseH: Math.max(5, Number(raw.h ?? 60)),
            rotation: Number(raw.rotation ?? 0),
            img,
            srcW: raw.srcW || img.naturalWidth,
            srcH: raw.srcH || img.naturalHeight,
            cropBox: Array.isArray(raw.cropBox) ? raw.cropBox : [0, 0, 1, 1],
            groupId: raw.groupId || null,
            groupName: raw.groupName || '',
            rasterParams: raw.rasterParams || {
              power: matDefaults?.raster_engrave?.power ?? 550,
              speed: matDefaults?.raster_engrave?.speed ?? 30,
              mode: 'grayscale_256', gamma: 1.0, dotGain: 0, sharpen: 0,
              preserveNativeRes: true, islandMode: false, lineInterval: 0.15,
              overscan: 6.0, backlash: 0, scanAxis: 'x', bidirectional: false, customLocked: false,
            },
          });
          continue;
        }
      }
      if (raw.kind === 'preset') {
        this.objects.push({
          id: raw.id || nextUid('cal'),
          kind: 'preset',
          name: raw.name || '双向对齐标尺',
          x: Number(raw.x ?? 25), y: Number(raw.y ?? 25),
          w: Math.max(5, Number(raw.w ?? 52)), h: Math.max(5, Number(raw.h ?? 32)),
          baseW: Math.max(5, Number(raw.w ?? 52)), baseH: Math.max(5, Number(raw.h ?? 32)),
          rotation: Number(raw.rotation ?? 0),
          groupId: raw.groupId || null, groupName: raw.groupName || '',
          presetParams: raw.presetParams || { power: 300, speed: 40, overscan: 6, scanAxis: 'x' },
        });
        continue;
      }
      const w = Math.max(1, Number(raw.w ?? 40));
      const h = Math.max(1, Number(raw.h ?? 30));
      const paths = Array.isArray(raw.paths) && raw.paths.length
        ? raw.paths
        : buildShapeLocalPaths(raw.shapeKind || 'rect', w, h, { cornerRadius: raw.cornerRadius || 0 });
      this.objects.push({
        id: raw.id || nextUid('vec'),
        kind: 'vector',
        shapeKind: raw.shapeKind || 'custom',
        name: raw.name || '矢量对象',
        x: Number(raw.x ?? 25), y: Number(raw.y ?? 25),
        w, h, baseW: w, baseH: h,
        rotation: Number(raw.rotation ?? 0),
        cornerRadius: Number(raw.cornerRadius ?? 0),
        paths,
        processType: raw.processType || 'vector_engrave',
        power: Number(raw.power ?? matDefaults?.vector_engrave?.power ?? 650),
        minPower: Number(raw.minPower ?? 0),
        speed: Number(raw.speed ?? matDefaults?.vector_engrave?.speed ?? 35),
        passes: Number(raw.passes ?? 1),
        zStep: Number(raw.zStep ?? 0),
        customLocked: Boolean(raw.customLocked),
        groupId: raw.groupId || null,
        groupName: raw.groupName || '',
      });
    }
    if (this.objects.length) this.selectedId = this.objects[0].id;
    this.notifyChanged();
  }

  _cleanupSingletons() {
    const counts = new Map();
    for (const o of this.objects) {
      if (o.groupId) counts.set(o.groupId, (counts.get(o.groupId) || 0) + 1);
    }
    for (const o of this.objects) {
      if (o.groupId && (counts.get(o.groupId) || 0) < 2) {
        o.groupId = null;
        o.groupName = '';
      }
    }
  }

  setSelectedGeometry({ x, y, w, h, scale, rotation }) {
    const members = this.getActiveMembers();
    if (!members.length) return;
    const b = this.getSelectionBounds();
    if (!b) return;

    if (x !== undefined || y !== undefined) {
      const dx = x !== undefined ? x - b.x0 : 0;
      const dy = y !== undefined ? y - b.y0 : 0;
      members.forEach((o) => {
        o.x = Number((o.x + dx).toFixed(2));
        o.y = Number((o.y + dy).toFixed(2));
      });
    }
    if (w !== undefined || h !== undefined || scale !== undefined) {
      let sx = 1, sy = 1;
      if (scale !== undefined && members.length === 1) {
        const o = members[0];
        if (o.kind !== 'preset') {
          sx = (o.baseW * scale) / Math.max(0.5, o.w);
          sy = (o.baseH * scale) / Math.max(0.5, o.h);
        }
      } else {
        if (w !== undefined) sx = Math.max(1, w) / Math.max(0.5, b.w);
        if (h !== undefined) sy = Math.max(1, h) / Math.max(0.5, b.h);
        if (this.lockAspect) {
          if (w !== undefined && h === undefined) sy = sx;
          else if (h !== undefined && w === undefined) sx = sy;
        }
      }
      const cx = b.x0, cy = b.y0;
      members.forEach((o) => {
        if (o.kind === 'preset') return;
        o.x = Number((cx + (o.x - cx) * sx).toFixed(2));
        o.y = Number((cy + (o.y - cy) * sy).toFixed(2));
        const nw = Math.max(1, Number((o.w * sx).toFixed(2)));
        const nh = Math.max(1, Number((o.h * sy).toFixed(2)));
        if (o.paths) {
          o.paths = o.paths.map((p) => ({
            closed: p.closed,
            points: p.points.map((pt) => [pt[0] * (nw / o.w), pt[1] * (nh / o.h)]),
          }));
        }
        o.w = nw;
        o.h = nh;
      });
    }
    if (rotation !== undefined) {
      members.forEach((o) => {
        if (o.kind !== 'preset') o.rotation = Number(rotation);
      });
    }
    this.notifyChanged(false);
  }

  setToolMode(mode) {
    this.toolMode = mode;
    if (mode !== 'polyline') this._polylinePts = [];
    if (mode !== 'select') this.cropMode = false;
    this.canvas.style.cursor = mode === 'pan' ? 'grab' : (mode === 'select' ? 'default' : 'crosshair');
    this.cb.onToolChanged?.(mode);
    this.render();
  }

  setRegionPolygon(poly) {
    this.regionPolygon = poly && poly.length >= 3 ? poly.map((p) => [Number(p[0]), Number(p[1])]) : null;
    this.validateAndNotify();
    this.render();
  }

  setFenceEditMode(enabled) {
    this.fenceEditMode = Boolean(enabled);
    if (this.fenceEditMode) {
      this.cropMode = false;
      if (!this.regionPolygon) {
        this.regionPolygon = [[15, 15], [245, 15], [245, 165], [15, 165]];
      }
    }
    this.render();
  }

  setUnderlayImage(imgEl) {
    this.underlayImg = imgEl;
    this.render();
  }

  updateTelemetry(motion, laserPower) {
    const x = Number(motion.x) || 0;
    const y = Number(motion.y) || 0;
    const last = this.trail[this.trail.length - 1];
    if (!last || Math.hypot(x - last.x, y - last.y) >= 0.4) {
      this.trail.push({ x, y, firing: (Number(laserPower) || 0) > 2 });
      if (this.trail.length > this.maxTrailPoints) this.trail.shift();
    }
    this.head = {
      x, y,
      laserPower: Number(laserPower) || 0,
      limitX: Boolean(motion.limitX),
      limitY: Boolean(motion.limitY),
      state: motion.state || 'IDLE',
    };
    this.render();
  }

  /* ==================== 精确安全围栏越界校验 ==================== */

  validateAndNotify() {
    this.oobIds.clear();
    if (!this.objects.length) {
      this.lastValidation = { ok: false, summary: '尚未导入图稿（绿色框为 RDK 打印板围栏，任意越界部分将精确加粗标红并禁止下发）' };
      this.cb.onValidationChanged?.(false, this.lastValidation);
      return;
    }
    const fence = this.regionPolygon || [[0, 0], [this.maxX, 0], [this.maxX, this.maxY], [0, this.maxY]];
    let badCount = 0;
    for (const o of this.objects) {
      const testPts = [
        [o.x, o.y], [o.x + o.w, o.y], [o.x + o.w, o.y + o.h], [o.x, o.y + o.h],
        [o.x + o.w * 0.5, o.y + o.h * 0.5],
      ];
      if (o.kind === 'vector' && o.paths) {
        for (const p of o.paths) {
          for (const pt of p.points) {
            testPts.push([o.x + pt[0], o.y + pt[1]]);
          }
        }
      }
      const oob = testPts.some(([px, py]) => (
        px < -0.05 || py < -0.05 || px > this.maxX + 0.05 || py > this.maxY + 0.05 || !pointInPoly(px, py, fence)
      ));
      if (oob) {
        this.oobIds.add(o.id);
        badCount += 1;
      }
    }
    if (badCount === 0) {
      this.lastValidation = { ok: true, summary: `共 ${this.objects.length} 个对象，100% 位于安全打印板围栏内，允许下发` };
    } else {
      this.lastValidation = { ok: false, summary: `检测到 ${badCount} 个对象越出安全围栏` };
    }
    this.cb.onValidationChanged?.(badCount === 0, this.lastValidation);
  }

  notifyChanged(emitObjects = true) {
    this.validateAndNotify();
    if (emitObjects) this.cb.onObjectsChanged?.(this.objects);
    this.cb.onSelectionChanged?.(this.selectedGroupId ? null : this.selectedObject(), this.selectedGroupId);
    this.render();
  }

  /* ==================== 折线完成与取消 ==================== */

  finishPolyline(closePath = false) {
    if (this._polylinePts.length < 2) {
      this._polylinePts = [];
      this.render();
      return;
    }
    const pts = [...this._polylinePts];
    if (closePath && pts.length >= 3) pts.push(pts[0]);
    const xs = pts.map((p) => p[0]);
    const ys = pts.map((p) => p[1]);
    const minX = Math.min(...xs), minY = Math.min(...ys);
    const w = Math.max(1, Math.max(...xs) - minX);
    const h = Math.max(1, Math.max(...ys) - minY);
    const localPts = pts.map((p) => [p[0] - minX, p[1] - minY]);
    this._polylinePts = [];
    this.addVectorObject({
      name: closePath ? '闭合多边形' : '折线',
      shapeKind: 'polyline',
      x: minX,
      y: minY,
      w,
      h,
      paths: [{ points: localPts, closed: closePath }],
      matDefaults: this.cb.getMatDefaults?.(),
    });
  }

  cancelDraft() {
    this._polylinePts = [];
    this._drag = null;
    this.render();
  }

  /* ==================== 指针交互（右键漫游 / 滚轮缩放 / 8 手柄 / 绘图 / 围栏） ==================== */

  _getHandles(b) {
    const xm = (b.x0 + b.x1) * 0.5;
    const ym = (b.y0 + b.y1) * 0.5;
    return [
      { key: 'nw', x: b.x0, y: b.y0 }, { key: 'n', x: xm, y: b.y0 }, { key: 'ne', x: b.x1, y: b.y0 },
      { key: 'e',  x: b.x1, y: ym },   { key: 'se', x: b.x1, y: b.y1 }, { key: 's', x: xm, y: b.y1 },
      { key: 'sw', x: b.x0, y: b.y1 }, { key: 'w', x: b.x0, y: ym },
    ];
  }

  _hitTestHandle(px, py) {
    const b = this.getSelectionBounds();
    if (!b) return null;
    for (const h of this._getHandles(b)) {
      const hp = this.mmToPx(h.x, h.y);
      if (Math.hypot(px - hp.x, py - hp.y) <= 8) return h.key;
    }
    return null;
  }

  _hitTestFenceVertex(px, py) {
    if (!this.fenceEditMode || !this.regionPolygon) return -1;
    for (let i = 0; i < this.regionPolygon.length; i++) {
      const hp = this.mmToPx(this.regionPolygon[i][0], this.regionPolygon[i][1]);
      if (Math.hypot(px - hp.x, py - hp.y) <= 10) return i;
    }
    return -1;
  }

  _hitTestObject(mmX, mmY) {
    for (let i = this.objects.length - 1; i >= 0; i--) {
      const o = this.objects[i];
      if (mmX >= o.x - 1.5 && mmX <= o.x + o.w + 1.5 && mmY >= o.y - 1.5 && mmY <= o.y + o.h + 1.5) {
        return o;
      }
    }
    return null;
  }

  _bindEvents() {
    window.addEventListener('resize', () => this.resize());
    this.canvas.addEventListener('contextmenu', (ev) => ev.preventDefault());

    this.canvas.addEventListener('wheel', (ev) => {
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.18 : 1 / 1.18;
      this.zoomBy(factor, this.clientToPx(ev.clientX, ev.clientY));
    }, { passive: false });

    this.canvas.addEventListener('dblclick', () => {
      if (this.toolMode === 'polyline' && this._polylinePts.length >= 2) {
        this.finishPolyline(false);
      }
    });

    this.canvas.addEventListener('pointerdown', (ev) => {
      this.canvas.setPointerCapture?.(ev.pointerId);
      const px = this.clientToPx(ev.clientX, ev.clientY);
      const mm = this.clientToMm(ev.clientX, ev.clientY);

      // 右键或中键或抓手工具：漫游画布
      if (ev.button === 2 || ev.button === 1 || this.toolMode === 'pan') {
        this._drag = { type: 'pan', startPx: px, origOX: this.viewOffsetX, origOY: this.viewOffsetY };
        this.canvas.style.cursor = 'grabbing';
        return;
      }
      if (ev.button !== 0) return;

      // 围栏顶点拖拽模式优先
      if (this.fenceEditMode && this.regionPolygon) {
        const vIdx = this._hitTestFenceVertex(px.x, px.y);
        if (vIdx >= 0) {
          this._drag = { type: 'fenceVertex', idx: vIdx };
          return;
        }
      }

      // 折线逐点绘制
      if (this.toolMode === 'polyline') {
        if (this._polylinePts.length >= 3) {
          const p0 = this._polylinePts[0];
          if (Math.hypot(mm.x - p0[0], mm.y - p0[1]) <= 4.0) {
            this.finishPolyline(true);
            return;
          }
        }
        this._polylinePts.push([clamp(mm.x, 0, this.maxX), clamp(mm.y, 0, this.maxY)]);
        this.render();
        return;
      }

      // 橡皮擦模式
      if (this.toolMode === 'eraser') {
        this._drag = { type: 'erase' };
        this._eraseAt(mm.x, mm.y);
        return;
      }

      // 自由手绘模式
      if (this.toolMode === 'freehand') {
        this._drag = { type: 'freehand', pts: [[clamp(mm.x, 0, this.maxX), clamp(mm.y, 0, this.maxY)]] };
        this.render();
        return;
      }

      // 基础图形拖拽绘制
      if (['line', 'rect', 'round_rect', 'ellipse', 'triangle', 'polygon_reg', 'star'].includes(this.toolMode)) {
        this._drag = {
          type: 'shape',
          kind: this.toolMode,
          p0: [clamp(mm.x, 0, this.maxX), clamp(mm.y, 0, this.maxY)],
          p1: [clamp(mm.x, 0, this.maxX), clamp(mm.y, 0, this.maxY)],
          shift: ev.shiftKey,
        };
        this.render();
        return;
      }

      // 选择模式：检测 8 手柄 / 裁剪手柄 / 拖拽移动
      const handle = this._hitTestHandle(px.x, px.y);
      if (handle && this.getActiveMembers().length) {
        this._pushUndo();
        const b = this.getSelectionBounds();
        const members = this.getActiveMembers();
        this._drag = {
          type: this.cropMode && members.length === 1 && members[0].kind === 'raster' ? 'crop' : 'resize',
          handle,
          origBounds: { ...b },
          origMembers: members.map((o) => ({
            id: o.id, x: o.x, y: o.y, w: o.w, h: o.h,
            cropBox: o.cropBox ? [...o.cropBox] : [0, 0, 1, 1],
            paths: o.paths ? o.paths.map((p) => ({ closed: p.closed, points: p.points.map((pt) => [pt[0], pt[1]]) })) : null,
          })),
        };
        return;
      }

      const hit = this._hitTestObject(mm.x, mm.y);
      if (hit) {
        if (hit.groupId && this.selectedGroupId !== hit.groupId && this.selectedId !== hit.id) {
          this.selectGroup(hit.groupId);
        } else if (!hit.groupId) {
          this.selectObject(hit.id);
        }
        const members = this.getActiveMembers();
        this._pushUndo();
        this._drag = {
          type: 'move',
          startMm: mm,
          origPos: members.map((o) => ({ id: o.id, x: o.x, y: o.y })),
          moved: false,
        };
      } else {
        this.selectObject(null);
      }
    });

    this.canvas.addEventListener('pointermove', (ev) => {
      const px = this.clientToPx(ev.clientX, ev.clientY);
      const mm = this.clientToMm(ev.clientX, ev.clientY);
      this._hoverPtMm = mm;

      if (!this._drag) {
        if (this.toolMode === 'polyline' && this._polylinePts.length) this.render();
        return;
      }

      if (this._drag.type === 'pan') {
        this.viewOffsetX = this._drag.origOX + (px.x - this._drag.startPx.x);
        this.viewOffsetY = this._drag.origOY + (px.y - this._drag.startPx.y);
        this.render();
        return;
      }

      if (this._drag.type === 'fenceVertex') {
        const idx = this._drag.idx;
        const nx = Number(clamp(mm.x, 0, this.maxX).toFixed(1));
        const ny = Number(clamp(mm.y, 0, this.maxY).toFixed(1));
        if (this.regionPolygon.length === 4) {
          // 保持矩形围栏对齐
          const opp = (idx + 2) % 4;
          const ox = this.regionPolygon[opp][0];
          const oy = this.regionPolygon[opp][1];
          const x0 = Math.min(nx, ox), x1 = Math.max(nx, ox);
          const y0 = Math.min(ny, oy), y1 = Math.max(ny, oy);
          if (x1 - x0 >= 5 && y1 - y0 >= 5) {
            this.regionPolygon = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]];
            this.validateAndNotify();
            this.cb.onRegionEdited?.(this.regionPolygon);
            this.render();
          }
        }
        return;
      }

      if (this._drag.type === 'erase') {
        this._eraseAt(mm.x, mm.y);
        return;
      }

      if (this._drag.type === 'freehand') {
        const prev = this._drag.pts[this._drag.pts.length - 1];
        const cx = clamp(mm.x, 0, this.maxX), cy = clamp(mm.y, 0, this.maxY);
        if (Math.hypot(cx - prev[0], cy - prev[1]) >= 0.6) {
          this._drag.pts.push([cx, cy]);
          this.render();
        }
        return;
      }

      if (this._drag.type === 'shape') {
        this._drag.shift = ev.shiftKey;
        let x1 = clamp(mm.x, 0, this.maxX), y1 = clamp(mm.y, 0, this.maxY);
        if (ev.shiftKey) {
          const dx = x1 - this._drag.p0[0], dy = y1 - this._drag.p0[1];
          if (this._drag.kind === 'line') {
            const ang = Math.round(Math.atan2(dy, dx) / (Math.PI / 4)) * (Math.PI / 4);
            const len = Math.hypot(dx, dy);
            x1 = this._drag.p0[0] + len * Math.cos(ang);
            y1 = this._drag.p0[1] + len * Math.sin(ang);
          } else {
            const s = Math.max(Math.abs(dx), Math.abs(dy));
            x1 = this._drag.p0[0] + Math.sign(dx || 1) * s;
            y1 = this._drag.p0[1] + Math.sign(dy || 1) * s;
          }
        }
        this._drag.p1 = [clamp(x1, 0, this.maxX), clamp(y1, 0, this.maxY)];
        this.render();
        return;
      }

      if (this._drag.type === 'move') {
        const dx = mm.x - this._drag.startMm.x;
        const dy = mm.y - this._drag.startMm.y;
        if (Math.hypot(dx, dy) > 0.2) this._drag.moved = true;
        for (const orig of this._drag.origPos) {
          const o = this.getObject(orig.id);
          if (o) {
            o.x = Number((orig.x + dx).toFixed(1));
            o.y = Number((orig.y + dy).toFixed(1));
          }
        }
        this.validateAndNotify();
        this.cb.onTransformChanged?.();
        this.render();
        return;
      }

      if (this._drag.type === 'crop') {
        const orig = this._drag.origMembers[0];
        const o = this.getObject(orig.id);
        if (!o) return;
        const h = this._drag.handle;
        const cb = [...orig.cropBox];
        const dxFrac = (mm.x - (h.includes('w') ? orig.x : orig.x + orig.w)) / Math.max(1, orig.w);
        const dyFrac = (mm.y - (h.includes('n') ? orig.y : orig.y + orig.h)) / Math.max(1, orig.h);
        if (h.includes('w')) cb[0] = clamp(cb[0] + dxFrac * (cb[2] - cb[0]), 0, cb[2] - 0.05);
        if (h.includes('e')) cb[2] = clamp(cb[2] + dxFrac * (cb[2] - cb[0]), cb[0] + 0.05, 1);
        if (h.includes('n')) cb[1] = clamp(cb[1] + dyFrac * (cb[3] - cb[1]), 0, cb[3] - 0.05);
        if (h.includes('s')) cb[3] = clamp(cb[3] + dyFrac * (cb[3] - cb[1]), cb[1] + 0.05, 1);
        o.cropBox = cb.map((v) => Number(v.toFixed(3)));
        this.cb.onSelectionChanged?.(o, null);
        this.render();
        return;
      }

      if (this._drag.type === 'resize') {
        const ob = this._drag.origBounds;
        const h = this._drag.handle;
        let x0 = ob.x0, y0 = ob.y0, x1 = ob.x1, y1 = ob.y1;
        if (h.includes('w')) x0 = Math.min(x1 - 2, mm.x);
        if (h.includes('e')) x1 = Math.max(x0 + 2, mm.x);
        if (h.includes('n')) y0 = Math.min(y1 - 2, mm.y);
        if (h.includes('s')) y1 = Math.max(y0 + 2, mm.y);
        let sx = (x1 - x0) / Math.max(0.5, ob.w);
        let sy = (y1 - y0) / Math.max(0.5, ob.h);
        if (this.lockAspect && h.length === 2) {
          const s = Math.max(sx, sy);
          sx = s; sy = s;
          if (h.includes('w')) x0 = x1 - ob.w * s; else x1 = x0 + ob.w * s;
          if (h.includes('n')) y0 = y1 - ob.h * s; else y1 = y0 + ob.h * s;
        }
        for (const orig of this._drag.origMembers) {
          const o = this.getObject(orig.id);
          if (!o || o.kind === 'preset') continue;
          o.x = Number((x0 + (orig.x - ob.x0) * sx).toFixed(1));
          o.y = Number((y0 + (orig.y - ob.y0) * sy).toFixed(1));
          o.w = Math.max(1, Number((orig.w * sx).toFixed(1)));
          o.h = Math.max(1, Number((orig.h * sy).toFixed(1)));
          if (orig.paths) {
            o.paths = orig.paths.map((p) => ({
              closed: p.closed,
              points: p.points.map((pt) => [pt[0] * sx, pt[1] * sy]),
            }));
          }
        }
        this.validateAndNotify();
        this.cb.onTransformChanged?.();
        this.render();
      }
    });

    const endDrag = () => {
      if (!this._drag) return;
      const d = this._drag;
      this._drag = null;
      this.canvas.style.cursor = this.toolMode === 'pan' ? 'grab' : (this.toolMode === 'select' ? 'default' : 'crosshair');

      if (d.type === 'move' && !d.moved) {
        this._undoStack.pop();
        this._emitHistory();
      } else if (d.type === 'shape') {
        const x0 = Math.min(d.p0[0], d.p1[0]), y0 = Math.min(d.p0[1], d.p1[1]);
        const w = Math.abs(d.p1[0] - d.p0[0]), h = Math.abs(d.p1[1] - d.p0[1]);
        if (Math.hypot(w, h) >= 2.0) {
          const names = { line: '直线', rect: '矩形', round_rect: '圆角矩形', ellipse: '圆/椭圆', triangle: '三角形', polygon_reg: '多边形', star: '五角星' };
          const paths = d.kind === 'line'
            ? [{ closed: false, points: [[d.p0[0] - x0, d.p0[1] - y0], [d.p1[0] - x0, d.p1[1] - y0]] }]
            : buildShapeLocalPaths(d.kind, Math.max(1, w), Math.max(1, h), { cornerRadius: this.drawCornerRadius, sides: this.drawPolySides });
          this.addVectorObject({
            name: `${names[d.kind] || '图形'}_${this.objects.length + 1}`,
            shapeKind: d.kind,
            x: x0,
            y: y0,
            w: Math.max(1, w),
            h: Math.max(1, h),
            paths,
            cornerRadius: d.kind === 'round_rect' ? this.drawCornerRadius : 0,
            matDefaults: this.cb.getMatDefaults?.(),
          });
        }
      } else if (d.type === 'freehand' && d.pts.length >= 2) {
        const eps = [0.05, 0.12, 0.25, 0.45, 0.75, 1.1][clamp(this.freehandSmooth, 0, 5)];
        const simp = rdpSimplify(d.pts, eps);
        const closed = this.freehandAutoClose > 0 && simp.length >= 4 &&
          Math.hypot(simp[0][0] - simp[simp.length - 1][0], simp[0][1] - simp[simp.length - 1][1]) <= this.freehandAutoClose;
        if (closed) simp.push(simp[0]);
        const xs = simp.map((p) => p[0]), ys = simp.map((p) => p[1]);
        const minX = Math.min(...xs), minY = Math.min(...ys);
        const w = Math.max(1, Math.max(...xs) - minX);
        const h = Math.max(1, Math.max(...ys) - minY);
        if (Math.hypot(w, h) >= 1.5) {
          this.addVectorObject({
            name: `手绘_${this.objects.length + 1}`,
            shapeKind: 'sketch',
            x: minX,
            y: minY,
            w,
            h,
            paths: [{ closed, points: simp.map((p) => [p[0] - minX, p[1] - minY]) }],
            matDefaults: this.cb.getMatDefaults?.(),
          });
        }
      } else if (d.type === 'move' || d.type === 'resize' || d.type === 'crop') {
        this.notifyChanged();
      }
      this.render();
    };

    this.canvas.addEventListener('pointerup', endDrag);
    this.canvas.addEventListener('pointercancel', endDrag);
  }

  _eraseAt(mmX, mmY) {
    for (let i = this.objects.length - 1; i >= 0; i--) {
      const o = this.objects[i];
      if (o.kind !== 'vector' || !o.paths) continue;
      const hit = o.paths.some((p) => {
        for (let k = 1; k < p.points.length; k++) {
          const a = p.points[k - 1], b = p.points[k];
          if (distPtToSeg(mmX, mmY, o.x + a[0], o.y + a[1], o.x + b[0], o.y + b[1]) <= 3.0) return true;
        }
        return false;
      });
      if (hit) {
        this._pushUndo();
        this.objects.splice(i, 1);
        this._cleanupSingletons();
        if (this.selectedId === o.id) this.selectedId = null;
        this.notifyChanged();
        return;
      }
    }
  }

  /* ==================== 高保真炭黑工业风渲染 ==================== */

  render() {
    const ctx = this.ctx;
    if (!this.viewW || !this.viewH) return;
    ctx.clearRect(0, 0, this.viewW, this.viewH);

    // 1. 外围画布炭黑底
    ctx.fillStyle = '#121316';
    ctx.fillRect(0, 0, this.viewW, this.viewH);

    const bx = this.viewOffsetX, by = this.viewOffsetY;
    const bw = this.maxX * this.viewScale, bh = this.maxY * this.viewScale;

    // 2. 280×180 mm 工作台底板
    ctx.fillStyle = '#181A1F';
    ctx.fillRect(bx, by, bw, bh);

    // 摄像头抓拍底图叠加
    if (this.underlayImg) {
      ctx.save();
      ctx.globalAlpha = 0.42;
      ctx.drawImage(this.underlayImg, bx, by, bw, bh);
      ctx.restore();
    }

    // 3. 20mm 细网格 + 40mm 主网格与刻度
    ctx.lineWidth = 1;
    ctx.font = '10px Consolas, monospace';
    for (let gx = 0; gx <= this.maxX; gx += 20) {
      const px = bx + gx * this.viewScale;
      if (gx > 0 && gx < this.maxX) {
        ctx.strokeStyle = gx % 40 === 0 ? 'rgba(255,255,255,0.085)' : 'rgba(255,255,255,0.035)';
        ctx.beginPath(); ctx.moveTo(px, by); ctx.lineTo(px, by + bh); ctx.stroke();
      }
      if (gx % 40 === 0) {
        ctx.fillStyle = '#6B7280';
        ctx.textAlign = 'center';
        ctx.fillText(String(gx), px, by - 6);
      }
    }
    for (let gy = 0; gy <= this.maxY; gy += 20) {
      const py = by + gy * this.viewScale;
      if (gy > 0 && gy < this.maxY) {
        ctx.strokeStyle = gy % 40 === 0 ? 'rgba(255,255,255,0.085)' : 'rgba(255,255,255,0.035)';
        ctx.beginPath(); ctx.moveTo(bx, py); ctx.lineTo(bx + bw, py); ctx.stroke();
      }
      if (gy % 40 === 0) {
        ctx.fillStyle = '#6B7280';
        ctx.textAlign = 'right';
        ctx.fillText(String(gy), bx - 6, py + 3);
      }
    }

    // 工作台外框 + X/Y 限位翡翠绿参考边
    ctx.strokeStyle = '#333842';
    ctx.lineWidth = 1.5;
    ctx.strokeRect(bx, by, bw, bh);

    ctx.lineWidth = 2.6;
    ctx.strokeStyle = this.head.limitX ? '#EF4444' : 'rgba(34, 197, 94, 0.58)';
    ctx.beginPath(); ctx.moveTo(bx, by); ctx.lineTo(bx, by + bh); ctx.stroke();
    ctx.strokeStyle = this.head.limitY ? '#EF4444' : 'rgba(34, 197, 94, 0.58)';
    ctx.beginPath(); ctx.moveTo(bx, by); ctx.lineTo(bx + bw, by); ctx.stroke();

    // 原点 (0,0) 与中心十字
    ctx.fillStyle = '#9CA3AF';
    ctx.textAlign = 'left';
    ctx.fillText('(0,0)', bx + 5, by + 13);
    const centerPx = this.mmToPx(this.maxX * 0.5, this.maxY * 0.5);
    ctx.strokeStyle = 'rgba(255,255,255,0.14)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(centerPx.x - 7, centerPx.y); ctx.lineTo(centerPx.x + 7, centerPx.y);
    ctx.moveTo(centerPx.x, centerPx.y - 7); ctx.lineTo(centerPx.x, centerPx.y + 7);
    ctx.stroke();

    // 4. 打印板安全围栏
    if (this.regionPolygon && this.regionPolygon.length >= 3) {
      ctx.save();
      ctx.beginPath();
      this.regionPolygon.forEach((pt, idx) => {
        const p = this.mmToPx(pt[0], pt[1]);
        if (idx === 0) ctx.moveTo(p.x, p.y); else ctx.lineTo(p.x, p.y);
      });
      ctx.closePath();
      ctx.fillStyle = 'rgba(34, 197, 94, 0.04)';
      ctx.fill();
      ctx.strokeStyle = this.fenceEditMode ? '#4ADE80' : '#22C55E';
      ctx.lineWidth = this.fenceEditMode ? 2.4 : 1.8;
      if (this.fenceEditMode) ctx.setLineDash([6, 4]);
      ctx.stroke();
      ctx.restore();

      if (this.fenceEditMode) {
        for (const pt of this.regionPolygon) {
          const p = this.mmToPx(pt[0], pt[1]);
          ctx.fillStyle = '#4ADE80';
          ctx.strokeStyle = '#052E16';
          ctx.lineWidth = 1.6;
          ctx.fillRect(p.x - 5, p.y - 5, 10, 10);
          ctx.strokeRect(p.x - 5, p.y - 5, 10, 10);
        }
      }
    }

    // 5. 渲染所有排版对象（位图 / 矢量 / 标尺）
    for (const o of this.objects) {
      this._renderObject(ctx, o);
    }

    // 6. 选中框与 8 控制手柄
    const selBounds = this.getSelectionBounds();
    if (selBounds && !this.fenceEditMode) {
      const p0 = this.mmToPx(selBounds.x0, selBounds.y0);
      const p1 = this.mmToPx(selBounds.x1, selBounds.y1);
      const isGrp = Boolean(this.selectedGroupId || this.selectedObject()?.groupId);
      ctx.save();
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = this.cropMode ? '#F59E0B' : (isGrp ? '#A78BFA' : '#38BDF8');
      ctx.lineWidth = 1.8;
      ctx.strokeRect(p0.x, p0.y, p1.x - p0.x, p1.y - p0.y);
      ctx.restore();

      for (const h of this._getHandles(selBounds)) {
        const hp = this.mmToPx(h.x, h.y);
        ctx.fillStyle = this.cropMode ? '#FBBF24' : '#F8FAFC';
        ctx.strokeStyle = this.cropMode ? '#451A03' : (isGrp ? '#7C3AED' : '#0284C7');
        ctx.lineWidth = 1.5;
        ctx.fillRect(hp.x - 4, hp.y - 4, 8, 8);
        ctx.strokeRect(hp.x - 4, hp.y - 4, 8, 8);
      }
    }

    // 7. 实时绘图草稿预览
    this._renderDraft(ctx);

    // 8. 历史轨迹与当前激光头十字光斑
    if (this.trail.length > 1) {
      for (let i = 1; i < this.trail.length; i++) {
        const pa = this.mmToPx(this.trail[i - 1].x, this.trail[i - 1].y);
        const pb = this.mmToPx(this.trail[i].x, this.trail[i].y);
        ctx.strokeStyle = this.trail[i].firing ? 'rgba(249, 115, 22, 0.85)' : 'rgba(34, 197, 94, 0.45)';
        ctx.lineWidth = this.trail[i].firing ? 2.0 : 1.2;
        ctx.beginPath(); ctx.moveTo(pa.x, pa.y); ctx.lineTo(pb.x, pb.y); ctx.stroke();
      }
    }
    const hp = this.mmToPx(this.head.x, this.head.y);
    const firing = this.head.laserPower > 2;
    const col = this.head.state === 'ESTOP' ? '#EF4444' : (firing ? '#F97316' : '#22C55E');
    ctx.strokeStyle = col;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(hp.x - 10, hp.y); ctx.lineTo(hp.x + 10, hp.y);
    ctx.moveTo(hp.x, hp.y - 10); ctx.lineTo(hp.x, hp.y + 10);
    ctx.stroke();
    ctx.fillStyle = col;
    ctx.beginPath(); ctx.arc(hp.x, hp.y, 4.5, 0, Math.PI * 2); ctx.fill();
    ctx.strokeStyle = '#FFFFFF'; ctx.lineWidth = 1.3; ctx.stroke();
  }

  _renderObject(ctx, o) {
    const p0 = this.mmToPx(o.x, o.y);
    const pw = o.w * this.viewScale;
    const ph = o.h * this.viewScale;
    const isOob = this.oobIds.has(o.id);

    ctx.save();
    if (o.rotation) {
      ctx.translate(p0.x + pw * 0.5, p0.y + ph * 0.5);
      ctx.rotate((o.rotation * Math.PI) / 180);
      ctx.translate(-(p0.x + pw * 0.5), -(p0.y + ph * 0.5));
    }

    if (o.kind === 'raster' && o.img) {
      const [cl, ct, cr, cb] = o.cropBox || [0, 0, 1, 1];
      const sw = o.img.naturalWidth || o.img.width;
      const sh = o.img.naturalHeight || o.img.height;
      ctx.drawImage(o.img, cl * sw, ct * sh, Math.max(1, (cr - cl) * sw), Math.max(1, (cb - ct) * sh), p0.x, p0.y, pw, ph);
      ctx.strokeStyle = isOob ? '#EF4444' : 'rgba(251, 146, 60, 0.7)';
      ctx.lineWidth = isOob ? 3.2 : 1.0;
      if (!isOob) ctx.setLineDash([4, 3]);
      ctx.strokeRect(p0.x, p0.y, pw, ph);
    } else if (o.kind === 'preset') {
      ctx.fillStyle = 'rgba(56, 189, 248, 0.08)';
      ctx.fillRect(p0.x, p0.y, pw, ph);
      ctx.strokeStyle = isOob ? '#EF4444' : '#38BDF8';
      ctx.lineWidth = isOob ? 3.2 : 1.4;
      ctx.strokeRect(p0.x, p0.y, pw, ph);
      // 9 档双向游标示意条
      ctx.strokeStyle = isOob ? '#EF4444' : '#FB923C';
      ctx.lineWidth = 1.2;
      for (let i = 1; i <= 9; i++) {
        const r = i / 10;
        ctx.beginPath();
        ctx.moveTo(p0.x + pw * 0.12, p0.y + ph * r);
        ctx.lineTo(p0.x + pw * 0.88, p0.y + ph * r);
        ctx.stroke();
      }
      ctx.fillStyle = '#E5E7EB';
      ctx.font = '10px Consolas, monospace';
      ctx.fillText(`RLAG ${o.presetParams?.scanAxis?.toUpperCase() || 'X'}`, p0.x + 5, p0.y + 12);
    } else if (o.kind === 'vector' && o.paths) {
      ctx.strokeStyle = isOob ? '#EF4444' : (PROCESS_COLORS[o.processType] || '#38BDF8');
      ctx.lineWidth = isOob ? 3.2 : (o.paths.length > 80 ? 1.0 : 1.8);
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.beginPath();
      for (const p of o.paths) {
        const pts = p.points;
        if (!pts || pts.length < 2) continue;
        const pStart = this.mmToPx(o.x + pts[0][0], o.y + pts[0][1]);
        ctx.moveTo(pStart.x, pStart.y);
        for (let i = 1; i < pts.length; i++) {
          const sp = this.mmToPx(o.x + pts[i][0], o.y + pts[i][1]);
          ctx.lineTo(sp.x, sp.y);
        }
      }
      ctx.stroke();
    }
    ctx.restore();
  }

  _renderDraft(ctx) {
    if (this._drag?.type === 'shape') {
      const { kind, p0, p1 } = this._drag;
      const x0 = Math.min(p0[0], p1[0]), y0 = Math.min(p0[1], p1[1]);
      const w = Math.max(0.5, Math.abs(p1[0] - p0[0])), h = Math.max(0.5, Math.abs(p1[1] - p0[1]));
      const paths = kind === 'line'
        ? [{ points: [[p0[0] - x0, p0[1] - y0], [p1[0] - x0, p1[1] - y0]] }]
        : buildShapeLocalPaths(kind, w, h, { cornerRadius: this.drawCornerRadius, sides: this.drawPolySides });
      ctx.save();
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = '#22C55E';
      ctx.lineWidth = 1.8;
      for (const p of paths) {
        ctx.beginPath();
        p.points.forEach((pt, idx) => {
          const sp = this.mmToPx(x0 + pt[0], y0 + pt[1]);
          if (idx === 0) ctx.moveTo(sp.x, sp.y); else ctx.lineTo(sp.x, sp.y);
        });
        ctx.stroke();
      }
      ctx.restore();
    } else if (this._drag?.type === 'freehand' && this._drag.pts.length > 1) {
      ctx.save();
      ctx.strokeStyle = '#22C55E';
      ctx.lineWidth = 2.0;
      ctx.beginPath();
      this._drag.pts.forEach((pt, idx) => {
        const sp = this.mmToPx(pt[0], pt[1]);
        if (idx === 0) ctx.moveTo(sp.x, sp.y); else ctx.lineTo(sp.x, sp.y);
      });
      ctx.stroke();
      ctx.restore();
    } else if (this.toolMode === 'polyline' && this._polylinePts.length > 0) {
      ctx.save();
      ctx.strokeStyle = '#22C55E';
      ctx.lineWidth = 1.8;
      ctx.beginPath();
      this._polylinePts.forEach((pt, idx) => {
        const sp = this.mmToPx(pt[0], pt[1]);
        if (idx === 0) ctx.moveTo(sp.x, sp.y); else ctx.lineTo(sp.x, sp.y);
      });
      if (this._hoverPtMm) {
        const hp = this.mmToPx(clamp(this._hoverPtMm.x, 0, this.maxX), clamp(this._hoverPtMm.y, 0, this.maxY));
        ctx.lineTo(hp.x, hp.y);
      }
      ctx.stroke();
      ctx.restore();
    }
  }
}
