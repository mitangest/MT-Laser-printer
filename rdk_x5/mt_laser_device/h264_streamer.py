"""RDK X5 按需超低延迟 H.264 fMP4（ISO BMFF）推流编码器与分片解析器。

核心特点：
1. 0 观看者时完全不启动编码进程（0% CPU、0 带宽），绝不影响 PyQt5 预览、视觉哨兵与运动控制；
2. 采用 ffmpeg libx264 (ultrafast + zerolatency + Baseline 3.1 + empty_moov+default_base_moof+frag_every_frame)，
   每帧独立封装为 `moof+mdat` 分片，配合 WSS + 浏览器原生 MSE 实现 300–600 ms 低延迟直播；
3. 内置纯 Python ISO BMFF 盒流式切片器与 AVCC NAL 关键帧（IDR, type=5）识别，供云端缓存 init 与最新 GOP，
   支持任意新观众秒开画面、多端并发无重复编码。
"""
from __future__ import annotations

import io
import os
import shutil
import struct
import subprocess
import threading
import time
from typing import Any, Callable

BRIDGE_FRAME_MJPEG_LIVE = 0x00
BRIDGE_FRAME_MJPEG_HD = 0x01
BRIDGE_FRAME_H264_INIT = 0x02
BRIDGE_FRAME_H264_FRAG = 0x03


def extract_avcc_codec(moov_bytes: bytes) -> str:
    """从 moov 盒内的 avcC 配置块提取精确的 MSE codec 字符串（如 avc1.42C01F）。"""
    idx = moov_bytes.find(b"avcC")
    if idx >= 0 and idx + 8 <= len(moov_bytes):
        # avcC 布局：[4B 'avcC'][1B version=1][1B profile][1B compat][1B level]
        profile = moov_bytes[idx + 5]
        compat = moov_bytes[idx + 6]
        level = moov_bytes[idx + 7]
        return f"avc1.{profile:02X}{compat:02X}{level:02X}"
    return "avc1.42C01F"


def is_avcc_keyframe_mdat(mdat_bytes: bytes) -> bool:
    """解析 AVCC 4 字节长度前缀 NAL 单元，判断该 mdat 分片是否包含 IDR 关键帧 (type=5)。"""
    if len(mdat_bytes) < 13:
        return False
    size = struct.unpack_from(">I", mdat_bytes, 0)[0]
    pos = 16 if size == 1 else 8
    end = len(mdat_bytes)
    while pos + 5 <= end:
        nal_len = struct.unpack_from(">I", mdat_bytes, pos)[0]
        pos += 4
        if nal_len <= 0 or pos + nal_len > end:
            break
        nal_type = mdat_bytes[pos] & 0x1F
        if nal_type == 5:
            return True
        pos += nal_len
    return False


def pack_h264_init_frame(mode: str, codec: str, init_bytes: bytes) -> bytes:
    """打包 RDK→云端 WSS 二进制 H.264 Init 帧（0x02）。"""
    mode_b = 1 if str(mode).lower() == "hd" else 0
    c_bytes = str(codec or "avc1.42C01F").encode("ascii", errors="ignore")[:64]
    return bytes([BRIDGE_FRAME_H264_INIT, mode_b, len(c_bytes)]) + c_bytes + init_bytes


def pack_h264_frag_frame(mode: str, is_keyframe: bool, frag_bytes: bytes) -> bytes:
    """打包 RDK→云端 WSS 二进制 H.264 媒体分片帧（0x03）。"""
    mode_b = 1 if str(mode).lower() == "hd" else 0
    flags = 1 if is_keyframe else 0
    return bytes([BRIDGE_FRAME_H264_FRAG, mode_b, flags]) + frag_bytes


class IsoBmffChunkParser:
    """增量式 ISO BMFF 盒解析器：将连续 fMP4 字节流切分为完整 init(ftyp+moov) 与 frag(moof+mdat)。"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._ftyp: bytes | None = None
        self._moof: bytes | None = None

    def reset(self) -> None:
        self._buf.clear()
        self._ftyp = None
        self._moof = None

    def feed(self, data: bytes) -> list[tuple[str, bytes, Any]]:
        if data:
            self._buf.extend(data)
        out: list[tuple[str, bytes, Any]] = []
        pos = 0
        total = len(self._buf)
        while pos + 8 <= total:
            size, btype = struct.unpack_from(">I4s", self._buf, pos)
            hdr_len = 8
            if size == 1:
                if pos + 16 > total:
                    break
                size = struct.unpack_from(">Q", self._buf, pos + 8)[0]
                hdr_len = 16
            if size < hdr_len:
                # 畸形盒保护：清空缓冲区避免死循环
                self._buf.clear()
                return out
            if pos + size > total:
                break
            box = bytes(self._buf[pos:pos + size])
            pos += size
            if btype == b"ftyp":
                self._ftyp = box
            elif btype == b"moov":
                init_seg = (self._ftyp or b"") + box
                codec = extract_avcc_codec(box)
                out.append(("init", init_seg, codec))
            elif btype == b"moof":
                self._moof = box
            elif btype == b"mdat":
                if self._moof is not None:
                    frag = self._moof + box
                    self._moof = None
                    out.append(("frag", frag, is_avcc_keyframe_mdat(box)))
        if pos > 0:
            del self._buf[:pos]
        return out


def build_h264_ffmpeg_cmd(
    *,
    binary: str,
    mode: str,
    width: int = 640,
    height: int = 480,
    fps: int = 10,
    bitrate_kbps: int = 450,
    input_mjpeg: bool = False,
) -> list[str]:
    """构造超低延迟 H.264 fMP4 ffmpeg 命令行。"""
    fps_i = max(2, min(30, int(fps)))
    # 严格 1 秒 1 关键帧（gop=fps），降低公网首帧与切流等待时间
    gop = max(2, min(fps_i, 15))
    br = max(150, int(bitrate_kbps))
    maxrate = int(br * 1.35)
    bufsize = max(120, int(br * 0.7))

    cmd = [
        binary, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-fflags", "nobuffer+flush_packets",
        "-probesize", "32768",
        "-analyzeduration", "0",
    ]
    if input_mjpeg:
        cmd += ["-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(fps_i), "-i", "pipe:0"]
    else:
        cmd += [
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{int(width)}x{int(height)}",
            "-framerate", str(fps_i),
            "-i", "pipe:0",
        ]
    cmd += [
        "-an",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-profile:v", "baseline",
        "-level", "3.1",
        "-pix_fmt", "yuv420p",
        "-g", str(gop),
        "-keyint_min", str(gop),
        "-sc_threshold", "0",
        "-b:v", f"{br}k",
        "-maxrate", f"{maxrate}k",
        "-bufsize", f"{bufsize}k",
        "-movflags", "empty_moov+default_base_moof+frag_every_frame",
        "-flush_packets", "1",
        "-f", "mp4", "pipe:1",
    ]
    return cmd


class H264StreamEncoder:
    """按需运行的 H.264 fMP4 编码器（从 CameraService 拉取最新帧并异步回调输出 fMP4 分片）。"""

    def __init__(
        self,
        hub: Any,
        *,
        live_fps: int = 8,
        hd_fps: int = 4,
        live_bitrate_kbps: int = 280,
        hd_bitrate_kbps: int = 550,
        binary: str | None = None,
    ) -> None:
        self.hub = hub
        self.live_fps = max(4, min(20, int(live_fps)))
        self.hd_fps = max(2, min(10, int(hd_fps)))
        self.live_bitrate_kbps = max(200, int(live_bitrate_kbps))
        self.hd_bitrate_kbps = max(400, int(hd_bitrate_kbps))
        self.binary = binary

        self._lock = threading.RLock()
        self._run_stop: threading.Event = threading.Event()
        self._run_stop.set()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._mode = "live"
        self._on_chunk: Callable[[str, str, bytes, Any], None] | None = None

        self._running = False
        self._codec = ""
        self._tx_frags = 0
        self._tx_bytes = 0
        self._keyframes = 0
        self._last_error = ""

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "mode": self._mode,
                "codec": self._codec,
                "fps": self.hd_fps if self._mode == "hd" else self.live_fps,
                "bitrate_kbps": self.hd_bitrate_kbps if self._mode == "hd" else self.live_bitrate_kbps,
                "tx_frags": self._tx_frags,
                "tx_bytes": self._tx_bytes,
                "keyframes": self._keyframes,
                "last_error": self._last_error,
            }

    def start(self, mode: str, on_chunk: Callable[[str, str, bytes, Any], None]) -> bool:
        target_mode = "hd" if str(mode).lower() == "hd" else "live"
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._mode == target_mode:
                self._on_chunk = on_chunk
                return True
        self.stop()
        ff = self.binary or shutil.which("ffmpeg")
        if not ff:
            with self._lock:
                self._last_error = "未找到 ffmpeg 可执行文件"
            return False
        with self._lock:
            self._mode = target_mode
            self._on_chunk = on_chunk
            run_stop = threading.Event()
            self._run_stop = run_stop
            self._last_error = ""
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(ff, target_mode, run_stop),
                daemon=True,
                name=f"h264-enc-{target_mode}",
            )
            self._thread.start()
        return True

    def stop(self) -> None:
        with self._lock:
            self._run_stop.set()
            proc = self._proc
            self._proc = None
            th = self._thread
            self._thread = None
            self._running = False
        if proc is not None:
            self._terminate_proc(proc)
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen) -> None:
        # 无状态实时编码器直接 SIGKILL 秒级释放（<10ms），避免切流时 SIGTERM 等待 1.5s+
        try:
            proc.kill()
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=0.8)
        except Exception:
            pass
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    @staticmethod
    def _decode_jpeg_to_rgb24(jpeg_bytes: bytes) -> tuple[bytes, int, int] | None:
        try:
            from PIL import Image
            with Image.open(io.BytesIO(jpeg_bytes)) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                # H.264 yuv420p 要求偶数宽高
                ew, eh = w - (w & 1), h - (h & 1)
                if ew < 16 or eh < 16:
                    return None
                if ew != w or eh != h:
                    rgb = rgb.crop((0, 0, ew, eh))
                return rgb.tobytes(), ew, eh
        except Exception:
            return None

    def _run_loop(self, ff_bin: str, mode: str, run_stop: threading.Event) -> None:
        while not run_stop.is_set():
            cam = getattr(self.hub, "camera", None)
            if cam is None:
                run_stop.wait(0.3)
                continue

            # 统一输出 rawvideo rgb24 给 ffmpeg（0ms 探测延迟，彻底杜绝 image2pipe 5MB probesize 卡死）
            use_full_hd = False
            width, height = 640, 480
            first_bytes: bytes | None = None
            last_full_stamp = -1.0
            deadline = time.monotonic() + 3.0
            while not run_stop.is_set() and time.monotonic() < deadline:
                if mode == "hd":
                    full = cam.latest_full()
                    if full is not None and full[0]:
                        dec = self._decode_jpeg_to_rgb24(bytes(full[0]))
                        if dec is not None:
                            first_bytes, width, height = dec
                            last_full_stamp = float(full[1])
                            use_full_hd = True
                            break
                prev = cam.latest_preview()
                if prev is not None and prev[0]:
                    use_full_hd = False
                    first_bytes = bytes(prev[0])
                    width, height = int(prev[1]), int(prev[2])
                    break
                run_stop.wait(0.08)

            if run_stop.is_set() or first_bytes is None:
                run_stop.wait(0.25)
                continue

            fps = self.hd_fps if (mode == "hd" and use_full_hd) else self.live_fps
            br = self.hd_bitrate_kbps if mode == "hd" else self.live_bitrate_kbps
            cmd = build_h264_ffmpeg_cmd(
                binary=ff_bin,
                mode=mode,
                width=width,
                height=height,
                fps=fps,
                bitrate_kbps=br,
                input_mjpeg=False,
            )

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
            except OSError as exc:
                with self._lock:
                    self._last_error = f"启动 H.264 编码器失败：{exc}"
                run_stop.wait(1.0)
                continue

            with self._lock:
                if run_stop.is_set():
                    self._terminate_proc(proc)
                    return
                self._proc = proc
                self._running = True

            parser = IsoBmffChunkParser()
            reader_stop = threading.Event()
            reader = threading.Thread(
                target=self._read_stdout,
                args=(proc, mode, parser, run_stop, reader_stop),
                daemon=True,
                name=f"h264-rd-{mode}",
            )
            reader.start()

            interval = 1.0 / max(1, fps)
            next_tick = time.monotonic()
            last_payload = first_bytes
            try:
                assert proc.stdin is not None
                while not run_stop.is_set() and proc.poll() is None:
                    if use_full_hd:
                        full = cam.latest_full()
                        if full is not None and full[0] and float(full[1]) != last_full_stamp:
                            dec = self._decode_jpeg_to_rgb24(bytes(full[0]))
                            if dec is not None:
                                rgb_b, nw, nh = dec
                                if nw != width or nh != height:
                                    break
                                last_payload = rgb_b
                                last_full_stamp = float(full[1])
                    else:
                        prev = cam.latest_preview()
                        if prev is not None and prev[0]:
                            pw, ph = int(prev[1]), int(prev[2])
                            if pw != width or ph != height:
                                # 摄像头档位切换导致分辨率变化，重启编码器下发新 init 段
                                break
                            last_payload = bytes(prev[0])

                    proc.stdin.write(last_payload)
                    proc.stdin.flush()

                    next_tick += interval
                    delay = next_tick - time.monotonic()
                    if delay > 0:
                        run_stop.wait(delay)
                    elif delay < -interval * 3:
                        next_tick = time.monotonic()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                reader_stop.set()
                self._terminate_proc(proc)
                reader.join(timeout=1.0)
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
                        self._running = False

            if not run_stop.is_set():
                run_stop.wait(0.2)

    def _read_stdout(
        self,
        proc: subprocess.Popen,
        mode: str,
        parser: IsoBmffChunkParser,
        run_stop: threading.Event,
        reader_stop: threading.Event,
    ) -> None:
        if proc.stdout is None:
            return
        fd = proc.stdout.fileno()
        while not run_stop.is_set() and not reader_stop.is_set():
            try:
                chunk = os.read(fd, 16384)
            except OSError:
                break
            if not chunk:
                break
            if run_stop.is_set():
                break
            for kind, payload, meta in parser.feed(chunk):
                if run_stop.is_set():
                    break
                with self._lock:
                    cb = self._on_chunk
                    if kind == "init":
                        self._codec = str(meta)
                    elif kind == "frag":
                        self._tx_frags += 1
                        self._tx_bytes += len(payload)
                        if meta:
                            self._keyframes += 1
                if cb is not None:
                    try:
                        cb(kind, mode, payload, meta)
                    except Exception:
                        pass
