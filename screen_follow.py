# -*- coding: utf-8 -*-
"""
录屏跟随放大器 (ScreenFollow Recorder)
------------------------------------------------
全屏录制主显示器 -> 按鼠标轨迹平滑跟随 -> 局部放大 -> 输出成片 mp4。
附带鼠标高亮光圈、麦克风录音（可选）、保留原始录像（可选）。

依赖: numpy, opencv-python-headless, imageio-ffmpeg (自带 ffmpeg)
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import tkinter as tk
from tkinter import ttk

APP_NAME = "录屏跟随放大器"
VERSION = "1.2"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
FPS_RECORD = 30
VK_F10 = 0x79
# gdigrab 从进程启动到真正抓到第一帧约 0.1 秒，这里做固定补偿，让鼠标轨迹与画面时间对齐
RECORD_START_LATENCY = 0.10
VK_LBUTTON = 0x01
# 点击放大：放大到位用时、到位后保持时长、回落用时（秒）。
# 用 smoothstep 缓入缓出（速度从 0 渐增、到顶渐停），避免倍数突变的生硬感。
CLICK_ZOOM_IN = 0.35
CLICK_HOLD = 0.80
CLICK_ZOOM_OUT = 0.90


# --------------------------------------------------------------------------
# 路径 / ffmpeg
# --------------------------------------------------------------------------

def app_dir() -> Path:
    """程序所在目录（打包成 exe 后为 exe 所在目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_ffmpeg() -> str:
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    for cand in (app_dir() / "ffmpeg.exe", app_dir() / "bin" / "ffmpeg.exe"):
        if cand.exists():
            return str(cand)
    w = shutil.which("ffmpeg")
    if w:
        return w
    raise RuntimeError(
        "未找到 ffmpeg。请执行  pip install imageio-ffmpeg  或把 ffmpeg.exe 放到程序所在目录。")


# --------------------------------------------------------------------------
# Win32：DPI、光标、屏幕尺寸
# --------------------------------------------------------------------------

_user32 = None


def user32():
    global _user32
    if _user32 is None:
        _user32 = ctypes.windll.user32
    return _user32


def enable_dpi_awareness():
    """每显示器 DPI 感知：保证光标坐标与屏幕截图都使用物理像素。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32().SetProcessDPIAware()
        except Exception:
            pass


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def get_cursor_pos():
    pt = _POINT()
    user32().GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def get_primary_size():
    u = user32()
    return int(u.GetSystemMetrics(0)), int(u.GetSystemMetrics(1))


# --------------------------------------------------------------------------
# 录音设备枚举
# --------------------------------------------------------------------------

def list_audio_inputs(ff: str):
    """通过 ffmpeg dshow 列出可用音频输入设备名。"""
    try:
        p = subprocess.run(
            [ff, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)
        data = p.stderr or b""
    except Exception:
        return []
    text = None
    for enc in ("utf-8", "mbcs", "gbk"):
        try:
            text = data.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        text = data.decode("utf-8", errors="ignore")
    devs = []
    for line in text.splitlines():
        m = re.search(r'"([^"]+)"\s*\(audio\)', line)
        if m:
            name = m.group(1).strip()
            if name and name not in devs:
                devs.append(name)
    return devs


# --------------------------------------------------------------------------
# 鼠标轨迹采集（同时监听 F10 结束热键）
# --------------------------------------------------------------------------

class CursorTracker(threading.Thread):
    def __init__(self, stop_event: threading.Event, vk_stop: int = VK_F10,
                 interval: float = 0.008):
        super().__init__(daemon=True)
        self.stop_event = stop_event
        self.vk_stop = vk_stop
        self.interval = interval
        self.samples = []            # [(t 秒, x, y), ...]
        self.clicks = []             # [(t 秒, x, y), ...] 鼠标左键点击
        self.t0 = time.monotonic()
        self._prev_down = False
        self._prev_lb = False

    def run(self):
        u = user32()
        get_key = u.GetAsyncKeyState
        append = self.samples.append
        append_click = self.clicks.append
        while not self.stop_event.is_set():
            t = time.monotonic() - self.t0
            x, y = get_cursor_pos()
            append((t, x, y))
            # 左键按下瞬间记录一次点击（用于“点击后平滑放大点击区域”）
            lb = bool(get_key(VK_LBUTTON) & 0x8000)
            if lb and not self._prev_lb:
                append_click((t, x, y))
            self._prev_lb = lb
            down = bool(get_key(self.vk_stop) & 0x8000)
            if down and not self._prev_down:
                self.stop_event.set()
                break
            self._prev_down = down
            time.sleep(self.interval)


# --------------------------------------------------------------------------
# 录制命令
# --------------------------------------------------------------------------

def build_record_cmd(ff: str, width: int, height: int, raw_path, audio_device=None):
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
           "-f", "gdigrab", "-draw_mouse", "1", "-framerate", str(FPS_RECORD),
           "-offset_x", "0", "-offset_y", "0",
           "-video_size", f"{int(width)}x{int(height)}",
           "-i", "desktop"]
    if audio_device:
        cmd += ["-thread_queue_size", "512", "-f", "dshow", "-i", f"audio={audio_device}"]
    cmd += ["-map", "0:v:0"]
    if audio_device:
        cmd += ["-map", "1:a:0"]
    cmd += ["-c:v", "libx264", "-preset", "superfast", "-crf", "17",
            "-pix_fmt", "yuv420p", "-r", str(FPS_RECORD)]
    if audio_device:
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    cmd += [str(raw_path)]
    return cmd


# --------------------------------------------------------------------------
# 跟随放大渲染
# --------------------------------------------------------------------------

def _ring_alpha(radius: float, thickness: float):
    """生成鼠标高亮圈的 alpha 蒙版（外圈柔和光环 + 中心很淡的光晕填充）。"""
    size = int(math.ceil(radius + thickness + 2))
    yy, xx = np.mgrid[-size:size + 1, -size:size + 1].astype(np.float32)
    d = np.sqrt(xx * xx + yy * yy)
    a = 1.0 - np.abs(d - radius) / max(thickness, 0.5)
    np.clip(a, 0.0, 1.0, out=a)
    a = a * a * (3.0 - 2.0 * a)
    inner = np.clip(1.0 - d / max(radius, 1.0), 0.0, 1.0)
    a = np.maximum(a, inner * inner * 0.20).astype(np.float32)
    return a[..., None], size


def _draw_ring(frame, cx, cy, alpha_map, size, color_bgr, strength=0.88):
    h, w = frame.shape[:2]
    cx_i, cy_i = int(round(cx)), int(round(cy))
    x1, x2 = cx_i - size, cx_i + size + 1
    y1, y2 = cy_i - size, cy_i + size + 1
    fx1, fy1 = max(x1, 0), max(y1, 0)
    fx2, fy2 = min(x2, w), min(y2, h)
    if fx2 <= fx1 or fy2 <= fy1:
        return
    sub = alpha_map[fy1 - y1: fy2 - y1, fx1 - x1: fx2 - x1] * strength
    roi = frame[fy1:fy2, fx1:fx2].astype(np.float32)
    col = np.asarray(color_bgr, dtype=np.float32)
    roi = roi * (1.0 - sub) + col * sub
    frame[fy1:fy2, fx1:fx2] = np.clip(roi, 0, 255).astype(np.uint8)


def _smooth_positions(ts, xs, ys, fps, sigma_s):
    """把采样轨迹重采样到细网格，并做零相位（前后对称）高斯平滑。

    成片是录完后离线渲染的，所以可以用“对称”的平滑：
    镜头既不滞后，起步和停下也都是缓入缓出，没有一阶滤波那种急停和折角。
    """
    dt = 1.0 / fps
    sub = 4                       # 4 倍细分网格，让平滑和取值都足够细腻
    dt_s = dt / sub
    t0 = float(ts[0])
    t1 = float(ts[-1]) + dt
    n = int(math.ceil((t1 - t0) / dt_s)) + 1
    if n < 2:
        return np.array([t0]), np.array([float(xs[0])]), np.array([float(ys[0])])
    tg = t0 + np.arange(n, dtype=np.float64) * dt_s
    gx = np.interp(tg, ts, xs)
    gy = np.interp(tg, ts, ys)
    sigma = float(sigma_s)
    if sigma > dt_s * 0.5:
        rad = int(math.ceil(sigma * 3.0 / dt_s))
        k = np.exp(-0.5 * ((np.arange(-rad, rad + 1) * dt_s) / sigma) ** 2)
        k /= k.sum()
        gx = np.convolve(np.pad(gx, rad, mode="edge"), k, mode="valid")
        gy = np.convolve(np.pad(gy, rad, mode="edge"), k, mode="valid")
    return tg, gx, gy


def _pulse_envelope(t, click_ts, t_in, hold, t_out):
    """点击放大包络（0~1）：smoothstep 缓入 → 保持 → smoothstep 缓出。

    多次点击重叠时取最大值（不叠乘），保证包络连续、速度不突变。
    """
    best = 0.0
    for tc in click_ts:
        x = t - tc
        if x <= 0.0:
            continue
        if x < t_in:
            u = x / t_in
            e = u * u * (3.0 - 2.0 * u)
        elif x <= t_in + hold:
            e = 1.0
        elif x < t_in + hold + t_out:
            u = (x - t_in - hold) / t_out
            e = 1.0 - u * u * (3.0 - 2.0 * u)
        else:
            continue
        if e > best:
            best = e
    return best


def process_video(raw_path, samples, out_path, *, zoom=1.6, tau=0.20,
                  out_size=None, highlight=True, progress_cb=None,
                  clicks=None, click_boost=1.0, click_hold=CLICK_HOLD,
                  zoom_in=CLICK_ZOOM_IN, zoom_out=CLICK_ZOOM_OUT):
    """读取原始录像，按鼠标轨迹裁剪放大并编码输出。

    zoom       : 基础放大倍数 (1.0 = 不放大)
    tau        : 跟随平滑程度（高斯 σ，秒），越大镜头移动越柔顺
    out_size   : (w, h) 或 None=保持原始分辨率
    progress_cb: 回调(0~1)
    clicks     : 点击轨迹 [(t, x, y), ...]，用于“点击后平滑放大点击区域”
    click_boost: 点击时的额外放大倍数（相对当前放大再乘，1.0 = 关闭）
    click_hold : 点击放大到位后的保持时长（秒）
    zoom_in    : 点击放大到位用时（秒）
    zoom_out   : 点击放大回落用时（秒）
    """
    import cv2

    raw_path = str(raw_path)
    out_path = str(out_path)
    cap = cv2.VideoCapture(raw_path)
    if not cap.isOpened():
        raise RuntimeError("无法读取原始录像：" + raw_path)

    enc = None
    idx = 0
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps < 1 or fps > 240:
            fps = float(FPS_RECORD)
        fps = min(float(fps), 60.0)
        W = int(round(cap.get(cv2.CAP_PROP_FRAME_WIDTH)))
        H = int(round(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if W <= 0 or H <= 0:
            raise RuntimeError("原始录像尺寸无效")

        zoom = float(min(max(float(zoom), 1.0), 4.0))
        click_boost = float(min(max(float(click_boost), 1.0), 3.0))
        click_hold = float(max(float(click_hold), 0.1))
        zoom_in = float(max(float(zoom_in), 0.05))
        zoom_out = float(max(float(zoom_out), 0.05))
        click_ts = []
        if clicks and click_boost > 1.001:
            click_ts = sorted(float(c[0]) for c in clicks)

        if out_size:
            out_w, out_h = int(out_size[0]), int(out_size[1])
        else:
            out_w, out_h = W, H
        out_w -= out_w % 2
        out_h -= out_h % 2
        out_w = max(2, out_w)
        out_h = max(2, out_h)

        # ---- 轨迹插值数组 ----
        if samples:
            arr = np.asarray(samples, dtype=np.float64)
            ts, xs, ys = arr[:, 0], arr[:, 1], arr[:, 2]
            keep = np.concatenate(([True], np.diff(ts) > 1e-9))
            ts, xs, ys = ts[keep], xs[keep], ys[keep]
        else:
            ts = np.array([0.0])
            xs = np.array([W / 2.0])
            ys = np.array([H / 2.0])

        # ---- 镜头轨迹：重采样 + 零相位高斯平滑（无滞后、无急停）----
        dt = 1.0 / fps
        tg, gx, gy = _smooth_positions(ts, xs, ys, fps, tau)

        # ---- 输出 ffmpeg 编码管道 ----
        ff = find_ffmpeg()
        cmd = [ff, "-y", "-hide_banner", "-loglevel", "error",
               "-f", "rawvideo", "-pix_fmt", "bgr24",
               "-s", f"{out_w}x{out_h}", "-r", f"{fps:.6f}", "-i", "-",
               "-i", raw_path,
               "-map", "0:v:0", "-map", "1:a:0?",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
               "-c:a", "copy",
               "-movflags", "+faststart", out_path]
        enc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW)

        ring_a = ring_size = None
        if highlight:
            r = max(12.0, out_w * 0.016)
            th = max(3.0, r * 0.26)
            ring_a, ring_size = _ring_alpha(r, th)
        ring_color = (0, 200, 255)  # BGR：金黄色

        n_clicks = len(click_ts)

        while True:
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            if frame.shape[1] != W or frame.shape[0] != H:
                frame = cv2.resize(frame, (W, H), interpolation=cv2.INTER_LINEAR)

            t = idx * dt
            # 真实光标位置（画光圈用）
            tx = float(np.interp(t, ts, xs))
            ty = float(np.interp(t, ts, ys))
            tx = min(max(tx, 0.0), W - 1.0)
            ty = min(max(ty, 0.0), H - 1.0)

            # 镜头中心：零相位高斯平滑后的轨迹（位置、速度都连续）
            sx = float(np.interp(t, tg, gx))
            sy = float(np.interp(t, tg, gy))

            # 当前放大倍数：点击后 smoothstep 缓入放大 → 保持 → smoothstep 缓出回落
            env = _pulse_envelope(t, click_ts, zoom_in, click_hold, zoom_out) if n_clicks else 0.0
            cur_zoom = zoom * (1.0 + (click_boost - 1.0) * env)

            if cur_zoom <= 1.0005:
                # 不放大：整幅输出
                cw = float(W)
                ch = float(H)
                x0 = 0.0
                y0 = 0.0
                if out_w == W and out_h == H:
                    out = frame.copy() if highlight else frame
                else:
                    it = cv2.INTER_AREA if out_w < W else cv2.INTER_LINEAR
                    out = cv2.resize(frame, (out_w, out_h), interpolation=it)
            else:
                cw = W / cur_zoom
                ch = H / cur_zoom
                # 镜头中心夹在画面内（浮点连续夹紧，不产生跳变）
                cx = min(max(sx, cw * 0.5), W - cw * 0.5)
                cy = min(max(sy, ch * 0.5), H - ch * 0.5)
                x0 = cx - cw * 0.5
                y0 = cy - ch * 0.5
                if out_w > cw:
                    # 放大输出：亚像素仿射裁剪（裁剪框是浮点坐标，画面移动没有整像素台阶抖动）
                    M = np.array([[cw / out_w, 0.0, x0], [0.0, ch / out_h, y0]], dtype=np.float32)
                    out = cv2.warpAffine(frame, M, (out_w, out_h),
                                         flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                         borderMode=cv2.BORDER_REPLICATE)
                else:
                    # 缩小输出：整数裁剪 + INTER_AREA 抗锯齿（缩小场景下取整抖动不可见）
                    cwi = max(16, min(W, int(round(cw))))
                    chi = max(16, min(H, int(round(ch))))
                    x0i = min(max(int(round(x0)), 0), W - cwi)
                    y0i = min(max(int(round(y0)), 0), H - chi)
                    crop = frame[y0i:y0i + chi, x0i:x0i + cwi]
                    out = cv2.resize(crop, (out_w, out_h), interpolation=cv2.INTER_AREA)
                    cw, ch, x0, y0 = float(cwi), float(chi), float(x0i), float(y0i)

            if highlight and ring_a is not None:
                # 光圈始终套在“真实光标”位置上
                ox = (tx - x0) * (out_w / cw)
                oy = (ty - y0) * (out_h / ch)
                _draw_ring(out, ox, oy, ring_a, ring_size, ring_color)

            if not out.flags["C_CONTIGUOUS"]:
                out = np.ascontiguousarray(out)
            try:
                enc.stdin.write(out.tobytes())
            except (BrokenPipeError, OSError):
                break

            idx += 1
            if progress_cb and idx % 6 == 0 and total > 0:
                progress_cb(min(idx / float(total), 0.995))

        if enc.stdin:
            try:
                enc.stdin.close()
            except Exception:
                pass
        err_text = ""
        try:
            err_text = (enc.stderr.read() or b"").decode("utf-8", errors="ignore")
        except Exception:
            pass
        rc = enc.wait()
        if rc != 0 or idx == 0:
            raise RuntimeError("视频编码失败：" + err_text.strip()[-600:])
        if progress_cb:
            progress_cb(1.0)
        return {"frames": idx, "fps": fps, "size": (out_w, out_h), "zoom": zoom}
    except Exception:
        if enc is not None and enc.poll() is None:
            try:
                enc.kill()
            except Exception:
                pass
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except Exception:
            pass
        raise
    finally:
        cap.release()


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class RecorderApp:
    RES_CHOICES = ["原始分辨率", "1920 × 1080", "1280 × 720"]

    def __init__(self, root: tk.Tk):
        self.root = root
        self.ff = find_ffmpeg()
        self.out_dir = app_dir() / "output"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.cfg_path = app_dir() / "config.json"
        self.cfg = self._load_cfg()

        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.state = "idle"            # idle / countdown / recording / stopping / processing
        self.proc = None
        self.tracker = None
        self.stop_event = None
        self.tmp_dir = None
        self.raw_path = None
        self._logf = None
        self.last_out = None
        self.record_ts = ""
        self.rec_start = 0.0
        self.auto_stop = None

        self.dpi_scale = self._init_scaling()
        self.screen_w, self.screen_h = get_primary_size()

        self.zoom_var = tk.DoubleVar(value=float(self.cfg.get("zoom", 1.6)))
        self.tau_var = tk.DoubleVar(value=float(self.cfg.get("tau", 0.20)))
        self.click_var = tk.DoubleVar(value=float(self.cfg.get("click_boost", 1.5)))
        self.res_var = tk.StringVar(value=self.cfg.get("res", "原始分辨率"))
        self.hl_var = tk.BooleanVar(value=bool(self.cfg.get("highlight", True)))
        self.keep_var = tk.BooleanVar(value=bool(self.cfg.get("keep_raw", False)))
        self.mic_var = tk.StringVar(value=self.cfg.get("mic", "不录音"))
        self.status_var = tk.StringVar(value="就绪")
        self.result_var = tk.StringVar(value="")
        self.progress_var = tk.DoubleVar(value=0.0)

        self._build_ui()
        self._refresh_labels()
        self.root.after(80, self._poll_queue)
        threading.Thread(target=self._load_audio_devices, daemon=True).start()

    # ---------- 基础 ----------

    def s(self, n):
        return int(round(n * self.dpi_scale))

    def _init_scaling(self) -> float:
        try:
            dpi = int(user32().GetDpiForSystem())
        except Exception:
            dpi = 96
        if dpi < 72:
            dpi = 96
        self.root.tk.call("tk", "scaling", dpi / 72.0)
        return dpi / 96.0

    def _load_cfg(self):
        try:
            return json.loads(self.cfg_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_cfg(self):
        try:
            data = {
                "zoom": round(float(self.zoom_var.get()), 2),
                "tau": round(float(self.tau_var.get()), 2),
                "click_boost": round(float(self.click_var.get()), 2),
                "res": self.res_var.get(),
                "highlight": bool(self.hl_var.get()),
                "keep_raw": bool(self.keep_var.get()),
                "mic": self.mic_var.get(),
            }
            self.cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
        except Exception:
            pass

    # ---------- 界面 ----------

    def _build_ui(self):
        r = self.root
        s = self.s
        r.title(APP_NAME)
        r.resizable(False, False)
        style = ttk.Style(r)
        try:
            style.theme_use("vista")
        except Exception:
            pass
        style.configure(".", font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 17, "bold"))
        style.configure("Sub.TLabel", foreground="#666666")
        style.configure("Hint.TLabel", font=("Microsoft YaHei UI", 9), foreground="#777777")
        style.configure("TLabelframe.Label", font=("Microsoft YaHei UI", 10, "bold"))

        wrap = ttk.Frame(r, padding=s(18))
        wrap.pack(fill="both", expand=True)
        wrap.columnconfigure(0, weight=1)

        ttk.Label(wrap, text=APP_NAME, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(wrap, text=f"主显示器 {self.screen_w} × {self.screen_h} ｜ 镜头跟随鼠标放大 · 点击处再平滑放大",
                  style="Sub.TLabel").grid(row=1, column=0, sticky="w", pady=(s(2), s(12)))

        box = ttk.LabelFrame(wrap, text="放大与输出", padding=s(12))
        box.grid(row=2, column=0, sticky="ew")
        box.columnconfigure(1, weight=1)

        row = 0
        # 放大倍数
        ttk.Label(box, text="放大倍数").grid(row=row, column=0, sticky="w", pady=s(7))
        f = ttk.Frame(box)
        f.grid(row=row, column=1, sticky="ew", padx=(s(12), 0))
        f.columnconfigure(0, weight=1)
        ttk.Scale(f, from_=1.0, to=3.0, variable=self.zoom_var,
                  command=lambda _v: self._refresh_labels()).grid(row=0, column=0, sticky="ew")
        self.zoom_lbl = ttk.Label(f, width=6, anchor="e")
        self.zoom_lbl.grid(row=0, column=1, padx=(s(8), 0))
        row += 1

        # 跟随平滑
        ttk.Label(box, text="跟随平滑").grid(row=row, column=0, sticky="w", pady=s(7))
        f = ttk.Frame(box)
        f.grid(row=row, column=1, sticky="ew", padx=(s(12), 0))
        f.columnconfigure(0, weight=1)
        ttk.Scale(f, from_=0.05, to=0.60, variable=self.tau_var,
                  command=lambda _v: self._refresh_labels()).grid(row=0, column=0, sticky="ew")
        self.tau_lbl = ttk.Label(f, width=6, anchor="e")
        self.tau_lbl.grid(row=0, column=1, padx=(s(8), 0))
        row += 1
        ttk.Label(box, text="数值越小镜头跟得越紧，越大越平稳（1.0× 时不放大，只是普通录屏）",
                  style="Hint.TLabel").grid(row=row, column=1, sticky="w", padx=(s(12), 0))
        row += 1

        # 点击放大
        ttk.Label(box, text="点击放大").grid(row=row, column=0, sticky="w", pady=s(7))
        f = ttk.Frame(box)
        f.grid(row=row, column=1, sticky="ew", padx=(s(12), 0))
        f.columnconfigure(0, weight=1)
        ttk.Scale(f, from_=1.0, to=2.0, variable=self.click_var,
                  command=lambda _v: self._refresh_labels()).grid(row=0, column=0, sticky="ew")
        self.click_lbl = ttk.Label(f, width=6, anchor="e")
        self.click_lbl.grid(row=0, column=1, padx=(s(8), 0))
        row += 1
        ttk.Label(box, text="点击鼠标时在点击处再平滑放大，约 1 秒后自动缓慢回落（1.0× 为关闭）",
                  style="Hint.TLabel").grid(row=row, column=1, sticky="w", padx=(s(12), 0))
        row += 1

        # 输出分辨率
        ttk.Label(box, text="输出分辨率").grid(row=row, column=0, sticky="w", pady=s(7))
        self.res_box = ttk.Combobox(box, textvariable=self.res_var, values=self.RES_CHOICES,
                                    state="readonly", width=18)
        self.res_box.grid(row=row, column=1, sticky="w", padx=(s(12), 0))
        row += 1

        # 麦克风
        ttk.Label(box, text="麦克风").grid(row=row, column=0, sticky="w", pady=s(7))
        self.mic_box = ttk.Combobox(box, textvariable=self.mic_var, values=["不录音"],
                                    state="readonly", width=42)
        self.mic_box.grid(row=row, column=1, sticky="ew", padx=(s(12), 0))
        row += 1

        # 复选项
        f = ttk.Frame(box)
        f.grid(row=row, column=1, sticky="w", padx=(s(10), 0), pady=s(4))
        ttk.Checkbutton(f, text="鼠标高亮光圈", variable=self.hl_var).pack(side="left")
        ttk.Checkbutton(f, text="保留原始录像（不放大）", variable=self.keep_var).pack(
            side="left", padx=(s(18), 0))
        row += 1

        # 按钮
        btns = ttk.Frame(wrap)
        btns.grid(row=3, column=0, sticky="ew", pady=(s(14), s(4)))
        self.start_btn = tk.Button(
            btns, text="●  开始录制", font=("Microsoft YaHei UI", 14, "bold"),
            bg="#d93f3f", fg="white", activebackground="#b93333", activeforeground="white",
            relief="flat", bd=0, cursor="hand2", command=self._on_main_btn)
        self.start_btn.pack(side="left", fill="x", expand=True, ipady=s(8))
        self.test_btn = ttk.Button(btns, text="试录 5 秒", command=lambda: self.on_start(auto=5))
        self.test_btn.pack(side="left", padx=(s(10), 0), ipady=s(4))

        self.pbar = ttk.Progressbar(wrap, variable=self.progress_var, maximum=100.0)
        self.pbar.grid(row=4, column=0, sticky="ew", pady=(s(10), s(4)))

        ttk.Label(wrap, textvariable=self.status_var, wraplength=s(560),
                  justify="left").grid(row=5, column=0, sticky="w")
        ttk.Label(wrap, textvariable=self.result_var, wraplength=s(560), foreground="#0b62c4",
                  justify="left").grid(row=6, column=0, sticky="w", pady=(s(2), 0))

        outrow = ttk.Frame(wrap)
        outrow.grid(row=7, column=0, sticky="w", pady=(s(8), 0))
        ttk.Button(outrow, text="打开输出文件夹", command=self.open_out_dir).pack(side="left")
        self.play_btn = ttk.Button(outrow, text="▶ 播放最近成片", command=self.play_last,
                                   state="disabled")
        self.play_btn.pack(side="left", padx=(s(8), 0))

        helpbox = ttk.LabelFrame(wrap, text="使用步骤", padding=s(10))
        helpbox.grid(row=8, column=0, sticky="ew", pady=(s(12), 0))
        help_txt = (
            "1. 调好参数，点「开始录制」。\n"
            "2. 3 秒倒计时后窗口最小化到任务栏，开始录制主显示器全屏。\n"
            "3. 录制中按 F10 结束（笔记本可能要按 Fn+F10）；没反应就点任务栏里的本程序图标，"
            "再点窗口里的「停止录制」。也可以先点「试录 5 秒」体验完整流程。\n"
            "4. 结束后自动渲染：镜头跟随鼠标放大，鼠标每点一下就在点击处再平滑放大一下、约 1 秒后缓慢回落；"
            "成片保存在 output 文件夹，可直接播放或转发。")
        ttk.Label(helpbox, text=help_txt, style="Hint.TLabel", justify="left",
                  wraplength=s(556)).grid(sticky="w")

    def _refresh_labels(self):
        try:
            self.zoom_lbl.configure(text=f"{float(self.zoom_var.get()):.1f}×")
            self.tau_lbl.configure(text=f"{float(self.tau_var.get()):.2f} 秒")
            self.click_lbl.configure(text=f"{float(self.click_var.get()):.1f}×")
        except Exception:
            pass

    def _load_audio_devices(self):
        devs = list_audio_inputs(self.ff)

        def apply():
            vals = ["不录音"] + devs
            self.mic_box["values"] = vals
            if self.mic_var.get() not in vals:
                self.mic_var.set("不录音")
        try:
            self.root.after(0, apply)
        except Exception:
            pass

    def _apply_state_ui(self):
        """根据当前状态刷新按钮文案与可用性。"""
        st = self.state
        try:
            if st == "idle":
                self.start_btn.configure(text="●  开始录制", state="normal", bg="#d93f3f",
                                         activebackground="#b93333", cursor="hand2")
                self.test_btn.configure(state="normal")
                self.res_box.configure(state="readonly")
                self.mic_box.configure(state="readonly")
            elif st == "countdown":
                self.start_btn.configure(state="disabled")
                self.test_btn.configure(state="disabled")
            elif st == "recording":
                self.start_btn.configure(text="■  停止录制（F10）", state="normal", bg="#4a5160",
                                         activebackground="#363c48", cursor="hand2")
                self.test_btn.configure(state="disabled")
            else:  # stopping / processing
                self.start_btn.configure(text="正在处理…", state="disabled", bg="#9aa0a8",
                                         activebackground="#9aa0a8", cursor="arrow")
                self.test_btn.configure(state="disabled")
        except Exception:
            pass

    def _on_main_btn(self):
        if self.state == "idle":
            self.on_start()
        elif self.state == "recording" and self.stop_event is not None:
            self.stop_event.set()

    # ---------- 录制流程 ----------

    def on_start(self, auto=None):
        if self.state != "idle":
            return
        self._save_cfg()
        self.auto_stop = auto
        self.state = "countdown"
        self._apply_state_ui()
        self.result_var.set("")
        self.progress_var.set(0)
        self._countdown(1 if auto else 3)

    def _countdown(self, n: int):
        if n > 0:
            self.status_var.set(f"{n} 秒后开始录制，窗口将最小化到任务栏…（录制中按 F10 结束）")
            try:
                self.root.update_idletasks()
                self.root.update()
            except Exception:
                pass
            time.sleep(1.0)
            self._countdown(n - 1)
            return
        self._begin_record()

    def _begin_record(self):
        try:
            self.root.iconify()      # 最小化到任务栏，不挡住录制画面，也留一个手动停止的后路
        except Exception:
            pass
        try:
            sw, sh = get_primary_size()
            self.screen_w, self.screen_h = sw, sh
            self.record_ts = time.strftime("%Y%m%d_%H%M%S")
            self.tmp_dir = Path(tempfile.mkdtemp(prefix="screenfollow_"))
            self.raw_path = self.tmp_dir / "raw.mkv"
            audio = self.mic_var.get()
            audio_dev = None if (not audio or audio == "不录音") else audio
            cmd = build_record_cmd(self.ff, sw, sh, self.raw_path, audio_dev)
            self._logf = open(self.tmp_dir / "rec.log", "wb")
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=self._logf, creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            self._fail(f"启动录制失败：{e}")
            return

        # 轨迹从录制进程启动的同一时刻开始计时（与视频帧时间轴对齐）
        self.stop_event = threading.Event()
        self.tracker = CursorTracker(self.stop_event)
        self.tracker.t0 = time.monotonic()
        self.rec_start = self.tracker.t0
        self.tracker.start()
        self.state = "recording"
        self._apply_state_ui()
        self.root.after(120, self._poll_record)

    def _read_rec_log(self) -> str:
        try:
            if self._logf and not self._logf.closed:
                self._logf.flush()
                self._logf.close()
        except Exception:
            pass
        try:
            p = self.tmp_dir / "rec.log"
            return p.read_text(encoding="utf-8", errors="ignore").strip()[-600:]
        except Exception:
            return ""

    def _poll_record(self):
        if self.state != "recording":
            return
        if self.stop_event.is_set() or (
                self.auto_stop and time.monotonic() - self.rec_start >= self.auto_stop):
            self._finish_record()
            return
        if self.proc.poll() is not None:
            self._fail("录制进程意外退出：" + self._read_rec_log())
            return
        self.root.after(120, self._poll_record)

    def _finish_record(self):
        self.state = "stopping"
        self._apply_state_ui()
        self.stop_event.set()
        try:
            self.tracker.join(timeout=3)
        except Exception:
            pass
        samples = list(self.tracker.samples) if self.tracker else []
        clicks = list(self.tracker.clicks) if self.tracker else []

        try:
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.stdin.write(b"q\n")
                    self.proc.stdin.flush()
                except Exception:
                    pass
                try:
                    self.proc.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3)
                    except Exception:
                        self.proc.kill()
        except Exception:
            pass
        try:
            if self._logf and not self._logf.closed:
                self._logf.close()
        except Exception:
            pass
        # 补偿录制启动延迟：让鼠标轨迹时间轴与视频帧时间轴对齐
        if samples:
            samples = [(t - RECORD_START_LATENCY, x, y) for (t, x, y) in samples]
        if clicks:
            clicks = [(t - RECORD_START_LATENCY, x, y) for (t, x, y) in clicks]
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
        except Exception:
            pass

        raw = self.raw_path
        if not raw or not raw.exists() or raw.stat().st_size < 2048:
            self._fail("没有录到有效画面：" + self._read_rec_log())
            return
        try:
            with open(self.tmp_dir / "cursor.json", "w", encoding="utf-8") as f:
                json.dump({"samples": samples, "clicks": clicks}, f)
        except Exception:
            pass
        self.start_processing(samples, raw, clicks)

    def start_processing(self, samples, raw, clicks=None):
        self.state = "processing"
        self._apply_state_ui()
        self.progress_var.set(0)
        self.status_var.set("正在渲染：镜头跟随 + 局部放大，请稍候…")
        # 在主线程里读取界面参数，再交给后台线程渲染
        settings = {
            "zoom": max(1.0, min(3.0, float(self.zoom_var.get()))),
            "tau": max(0.02, min(1.5, float(self.tau_var.get()))),
            "click_boost": max(1.0, min(2.0, float(self.click_var.get()))),
            "res": self.res_var.get(),
            "highlight": bool(self.hl_var.get()),
            "keep_raw": bool(self.keep_var.get()),
        }
        threading.Thread(target=self._process_worker, args=(samples, raw, settings, clicks or []),
                         daemon=True).start()

    def _process_worker(self, samples, raw, settings, clicks):
        zoom = settings["zoom"]
        tau = settings["tau"]
        click_boost = settings["click_boost"]
        res_map = {"原始分辨率": None, "1920 × 1080": (1920, 1080), "1280 × 720": (1280, 720)}
        out_size = res_map.get(settings["res"])
        highlight = settings["highlight"]
        out_path = self.out_dir / f"录屏_{self.record_ts}_{zoom:.1f}x.mp4"
        k = 2
        while out_path.exists():
            out_path = self.out_dir / f"录屏_{self.record_ts}_{zoom:.1f}x_{k}.mp4"
            k += 1
        try:
            if (zoom <= 1.001 and click_boost <= 1.001 and out_size is None
                    and not highlight):
                subprocess.run(
                    [self.ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw),
                     "-c", "copy", "-movflags", "+faststart", str(out_path)],
                    check=True, creationflags=CREATE_NO_WINDOW)
                self.q.put(("progress", 1.0))
                info = {"frames": 0, "size": None}
            else:
                info = process_video(
                    raw, samples, out_path, zoom=zoom, tau=tau, out_size=out_size,
                    highlight=highlight, progress_cb=lambda f: self.q.put(("progress", f)),
                    clicks=clicks, click_boost=click_boost)
            if settings["keep_raw"]:
                try:
                    shutil.copy2(raw, self.out_dir / f"录屏_{self.record_ts}_原始录像.mkv")
                except Exception:
                    pass
            self.q.put(("done", (str(out_path), info)))
        except Exception as e:
            self.q.put(("error", str(e)))

    # ---------- 结果 / 异常 ----------

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "progress":
                    self.progress_var.set(max(0.0, min(100.0, float(payload) * 100.0)))
                elif kind == "done":
                    self._on_done(*payload)
                elif kind == "error":
                    self._fail(payload)
        except queue.Empty:
            pass
        try:
            self.root.after(80, self._poll_queue)
        except Exception:
            pass

    def _on_done(self, path, info):
        self.state = "idle"
        self._apply_state_ui()
        self.progress_var.set(100)
        self.last_out = path
        try:
            mb = os.path.getsize(path) / 1048576.0
        except Exception:
            mb = 0.0
        self.status_var.set(f"完成！成片 {mb:.1f} MB，已保存到 output 文件夹。")
        self.result_var.set(path)
        try:
            self.play_btn.configure(state="normal")
        except Exception:
            pass
        self._cleanup_tmp()

    def _fail(self, msg: str):
        self.state = "idle"
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
        except Exception:
            pass
        try:
            if self._logf and not self._logf.closed:
                self._logf.close()
        except Exception:
            pass
        try:
            self.root.deiconify()
            self.root.state("normal")
        except Exception:
            pass
        self._apply_state_ui()
        self.progress_var.set(0)
        text = (msg or "未知错误").replace("\n", " ").strip()
        self.status_var.set("出错了：" + text[:400])
        self._cleanup_tmp()

    def _cleanup_tmp(self):
        if self.tmp_dir is not None:
            try:
                shutil.rmtree(self.tmp_dir, ignore_errors=True)
            except Exception:
                pass
            self.tmp_dir = None

    # ---------- 其他操作 ----------

    def open_out_dir(self):
        try:
            os.startfile(str(self.out_dir))
        except Exception:
            pass

    def play_last(self):
        try:
            if self.last_out and os.path.exists(self.last_out):
                os.startfile(self.last_out)
        except Exception:
            pass


def main():
    enable_dpi_awareness()
    root = tk.Tk()
    try:
        find_ffmpeg()
    except Exception as e:
        from tkinter import messagebox
        root.withdraw()
        messagebox.showerror(APP_NAME, str(e))
        return
    RecorderApp(root)
    root.update_idletasks()
    w, h = root.winfo_width(), root.winfo_height()
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    x = (sw - w) // 2
    y = max(20, (sh - h) // 3)
    root.geometry(f"+{x}+{y}")
    root.mainloop()


if __name__ == "__main__":
    main()
