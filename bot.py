#!/usr/bin/env python3
"""
钢琴块2 自动点击器 - 多核极速版
架构：1 截图线程 + N 列 Worker（每个绑定独立 CPU 核心）
每列独立检测、独立点击，零干扰，最大化并行度

技术栈：BitBlt 截屏 + SendInput 点击 + SetThreadAffinityMask 绑核
运行: python3 piano_tiles_speed.py
"""

import sys
import io
import time
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from ctypes import (
    windll, byref, c_int, c_uint, c_long, c_void_p,
    c_float, sizeof, Structure, POINTER,
    create_string_buffer, c_ulong, c_size_t
)
from ctypes.wintypes import (
    DWORD, LONG, WORD, HDC, HWND, BOOL, HANDLE, LPVOID
)
import numpy as np
from PIL import Image, ImageDraw, ImageTk

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

# ============== DPI 感知 ==============
try:
    windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    windll.user32.SetProcessDPIAware()

# ============== Win32 API ==============
SRCCOPY = 0x00CC0020
SM_CXSCREEN, SM_CYSCREEN = 0, 1

class BITMAPINFOHEADER(Structure):
    _fields_ = [
        ("biSize", DWORD), ("biWidth", LONG), ("biHeight", LONG),
        ("biPlanes", WORD), ("biBitCount", WORD), ("biCompression", DWORD),
        ("biSizeImage", DWORD), ("biXPelsPerMeter", LONG),
        ("biYPelsPerMeter", LONG), ("biClrUsed", DWORD), ("biClrImportant", DWORD),
    ]

class BITMAPINFO(Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER)]

class MOUSEINPUT(Structure):
    _fields_ = [
        ("dx", LONG), ("dy", LONG), ("mouseData", DWORD),
        ("dwFlags", DWORD), ("time", DWORD), ("dwExtraInfo", POINTER(c_ulong)),
    ]

class INPUT(Structure):
    _fields_ = [("type", DWORD), ("mi", MOUSEINPUT)]

class POINT(Structure):
    _fields_ = [("x", LONG), ("y", LONG)]

gdi32 = windll.gdi32
user32 = windll.user32
kernel32 = windll.kernel32

INPUT_MOUSE = 0
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004


def win32_screenshot(x, y, w, h):
    """BitBlt 截屏 -> numpy (BGR)"""
    hdc_screen = user32.GetDC(0)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
    gdi32.SelectObject(hdc_mem, hbmp)
    gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, SRCCOPY)

    bi = BITMAPINFO()
    bi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER)
    bi.bmiHeader.biWidth = w
    bi.bmiHeader.biHeight = -h
    bi.bmiHeader.biPlanes = 1
    bi.bmiHeader.biBitCount = 32
    bi.bmiHeader.biCompression = 0

    buf = create_string_buffer(w * h * 4)
    gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, byref(bi), 0)
    arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)
    result = arr[:, :, :3].copy()

    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc_mem)
    user32.ReleaseDC(0, hdc_screen)
    return result


def win32_click(cx, cy):
    """SendInput 点击"""
    user32.SetCursorPos(cx, cy)
    events = (INPUT * 2)()
    events[0].type = INPUT_MOUSE
    events[0].mi.dwFlags = MOUSEEVENTF_LEFTDOWN
    events[0].mi.dx = cx
    events[0].mi.dy = cy
    events[1].type = INPUT_MOUSE
    events[1].mi.dwFlags = MOUSEEVENTF_LEFTUP
    events[1].mi.dx = cx
    events[1].mi.dy = cy
    user32.SendInput(2, events, sizeof(INPUT))


def win32_mouse_down(cx, cy):
    user32.SetCursorPos(cx, cy)
    ev = INPUT()
    ev.type = INPUT_MOUSE
    ev.mi.dwFlags = MOUSEEVENTF_LEFTDOWN
    ev.mi.dx = cx
    ev.mi.dy = cy
    user32.SendInput(1, byref(ev), sizeof(INPUT))


def win32_mouse_up(cx, cy):
    ev = INPUT()
    ev.type = INPUT_MOUSE
    ev.mi.dwFlags = MOUSEEVENTF_LEFTUP
    ev.mi.dx = cx
    ev.mi.dy = cy
    user32.SendInput(1, byref(ev), sizeof(INPUT))


def set_thread_affinity(core_mask):
    """绑线程到指定CPU核心（位掩码）"""
    kernel32.SetThreadAffinityMask(kernel32.GetCurrentThread(), core_mask)


def get_cpu_count():
    """获取逻辑处理器数量"""
    si = kernel32.GetSystemInfo  # 这不是正确的API...
    # 用 GetActiveProcessorCount
    try:
        return kernel32.GetActiveProcessorCount(0xFFFF)  # ALL_PROCESSOR_GROUPS
    except Exception:
        # Fallback
        import os
        return os.cpu_count() or 4


# ============== 共享帧缓冲区 ==============
class SharedFrame:
    """线程安全的帧缓冲区：截图线程写入，Worker线程读取"""
    def __init__(self):
        self._lock = threading.Lock()
        self._frame = None
        self._version = 0

    def put(self, frame):
        with self._lock:
            self._frame = frame
            self._version += 1

    def get(self):
        with self._lock:
            return self._frame, self._version


# ============== 列 Worker 线程 ==============
class ColumnWorker(threading.Thread):
    """独立线程，负责单列的检测和点击，绑定专属CPU核心"""

    def __init__(self, col_idx, core_id, shared_frame, config, col_state):
        super().__init__(daemon=True)
        self.col_idx = col_idx
        self.core_id = core_id
        self.shared_frame = shared_frame
        self.config = config
        self.col_state = col_state  # dict: {"running": bool, "exit": bool, "click_stats": {...}}
        self.last_version = -1

    def run(self):
        """纯单击模式：所有方块都当点击处理"""
        mask = 1 << self.core_id
        set_thread_affinity(mask)

        col_w = None
        xs, xe = 0, 0
        clicks = 0
        last_click_time = 0
        cooldown_ms = 60  # 同列点击冷却，防重复

        while not self.col_state["exit"]:
            if not self.col_state["running"]:
                time.sleep(0.005)
                continue

            frame, ver = self.shared_frame.get()
            if frame is None or ver == self.last_version:
                time.sleep(0.001)
                continue
            self.last_version = ver

            h_img, w_img = frame.shape[:2]

            # 列像素范围
            cfg_cols = self.config.get("columns", 4)
            col_w_new = w_img / cfg_cols
            if col_w != col_w_new or xs == 0:
                col_w = col_w_new
                xs = max(0, min(w_img - 1, int(col_w * self.col_idx)))
                xe = max(xs + 1, min(w_img, int(col_w * (self.col_idx + 1))))

            if xe - xs < 1:
                continue

            detect_row = max(0, min(h_img - 1,
                                    int(h_img * self.config.get("detect_ratio", 0.88))))
            thresh = self.config.get("darkness_threshold", 80)

            # 检测线：纯灰度判断
            detect_region = frame[detect_row:detect_row + 1, xs:xe]
            if detect_region.size == 0:
                continue

            gray_row = (
                detect_region[:, :, 2].astype(np.float32) * 0.299 +
                detect_region[:, :, 1].astype(np.float32) * 0.587 +
                detect_region[:, :, 0].astype(np.float32) * 0.114
            )
            dark_ratio = float(np.sum(gray_row < thresh)) / gray_row.size

            if dark_ratio < 0.30:
                continue

            # 冷却检查
            now = time.perf_counter() * 1000
            if now - last_click_time < cooldown_ms:
                continue

            # 点击
            cx = self.col_state.get("col_centers", {}).get(self.col_idx, (0, 0))[0]
            cy = self.col_state.get("col_centers", {}).get(self.col_idx, (0, 0))[1]
            if cx > 0:
                win32_click(cx, cy)
                last_click_time = now
                clicks += 1
                self.col_state["click_stats"][self.col_idx] = clicks


# ============== 截图线程 ==============
class CaptureThread(threading.Thread):
    """独立截图线程，绑定专属核心，持续截图写入共享缓冲区"""

    def __init__(self, core_id, shared_frame, config, cap_state):
        super().__init__(daemon=True)
        self.core_id = core_id
        self.shared_frame = shared_frame
        self.config = config
        self.cap_state = cap_state  # {"running": bool, "exit": bool, "area": (x1,y1,x2,y2)}

    def run(self):
        set_thread_affinity(1 << self.core_id)

        while not self.cap_state["exit"]:
            area = self.cap_state.get("area")
            if area is None:
                time.sleep(0.05)
                continue

            x1, y1, x2, y2 = area
            w, h = x2 - x1, y2 - y1
            if w <= 0 or h <= 0:
                time.sleep(0.05)
                continue

            try:
                frame = win32_screenshot(x1, y1, w, h)
                self.shared_frame.put(frame)
            except Exception:
                pass

            # 极速：不主动sleep，裸奔截屏
            # 如果帧率太高消耗CPU，可加 time.sleep(0.001)


# ============== GUI ==============
class SpeedBot:
    def __init__(self, root):
        self.root = root
        self.root.title("钢琴块2 多核极速版")
        self.root.geometry("900x700")
        self.root.configure(bg="#1e1e2e")

        # 配置
        self.config = {
            "columns": 4,
            "detect_ratio": 0.88,
            "darkness_threshold": 80,
        }
        self.top_left = None
        self.bottom_right = None
        self.running = False
        self.exit_flag = False
        self.marking = None
        self.col_centers = {}
        self.overlay_image = None

        # 各列独立点击统计
        self.click_stats = {}

        # 共享帧缓冲区
        self.shared_frame = SharedFrame()

        # 控制状态（供线程间通信）
        self.ctrl_state = {"running": False, "exit": False}

        # Worker 线程列表
        self.workers = []

        # 截图线程
        self.cap_state = {"running": True, "exit": False, "area": None}
        self.cap_thread = None

        self._build_ui()

        # 启动截图线程（核心 1）
        self.cap_thread = CaptureThread(1, self.shared_frame, self.config, self.cap_state)
        self.cap_thread.start()

        # 启动热键轮询
        self._hk_thread = threading.Thread(target=self._hotkey_poll, daemon=True)
        self._hk_thread.start()

        # 预览线程
        self._pv_thread = threading.Thread(target=self._preview_loop, daemon=True)
        self._pv_thread.start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._update_stats_display()

    def _spawn_workers(self):
        """根据列数创建 Worker 线程，每人绑定一个独立核心"""
        self._kill_workers()
        cpu_count = max(4, get_cpu_count())
        cols = self.config["columns"]

        # 核心分配：0=主线程, 1=截图, 2..N+1=各列Worker
        self.workers = []
        self.click_stats = {i: 0 for i in range(cols)}

        for ci in range(cols):
            core_id = 2 + ci
            if core_id >= cpu_count:
                core_id = (ci % (cpu_count - 2)) + 2  # 如果核心不够，轮转
            w = ColumnWorker(ci, core_id, self.shared_frame, self.config, {
                "running": self.running,
                "exit": False,
                "click_stats": self.click_stats,
                "col_centers": self.col_centers,
            })
            w.start()
            self.workers.append(w)

    def _kill_workers(self):
        for w in self.workers:
            w.col_state["exit"] = True
        for w in self.workers:
            w.join(timeout=0.5)
        self.workers = []

    def _recalc_geometry(self):
        if self.top_left is None or self.bottom_right is None:
            return
        x1, y1 = self.top_left
        x2, y2 = self.bottom_right
        w, h = x2 - x1, y2 - y1
        if w <= 0 or h <= 0:
            return

        cols = self.config["columns"]
        col_w = w / cols
        self.col_centers = {}
        for i in range(cols):
            cx = x1 + int(col_w * (i + 0.5))
            cy = y1 + int(h * 0.88)
            self.col_centers[i] = (cx, cy)

        # 更新截图区域
        self.cap_state["area"] = (x1, y1, x2, y2)

        # 把 col_centers 同步给 worker
        for w in self.workers:
            w.col_state["col_centers"] = self.col_centers

    # ===== UI =====
    def _build_ui(self):
        main_frame = tk.Frame(self.root, bg="#1e1e2e")
        main_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # 左侧预览
        left_frame = tk.Frame(main_frame, bg="#1e1e2e")
        left_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        tk.Label(
            left_frame, text="游戏画面预览 (多核并行)",
            fg="#cdd6f4", bg="#1e1e2e",
            font=("Microsoft YaHei", 11, "bold")
        ).pack(anchor="w", pady=(0, 5))

        self.canvas = tk.Canvas(
            left_frame, bg="#181825", highlightthickness=2,
            highlightbackground="#45475a", cursor="cross"
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<Button-1>", self._on_canvas_click)

        # 右侧面板
        right_frame = tk.Frame(main_frame, bg="#313244", width=300)
        right_frame.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
        right_frame.pack_propagate(False)

        tk.Label(
            right_frame, text="[ 多核控制面板 ]", fg="#f38ba8", bg="#313244",
            font=("Microsoft YaHei", 13, "bold")
        ).pack(pady=(15, 10))

        self.status_var = tk.StringVar(value="状态：空闲")
        tk.Label(
            right_frame, textvariable=self.status_var, fg="#a6e3a1", bg="#313244",
            font=("Microsoft YaHei", 11)
        ).pack(pady=(0, 3))

        self.area_var = tk.StringVar(value="区域：未标定")
        tk.Label(
            right_frame, textvariable=self.area_var, fg="#89b4fa", bg="#313244",
            font=("Microsoft YaHei", 10)
        ).pack(pady=(0, 3))

        # 每列点击统计
        self.col_stats_vars = {}
        self.col_stats_frame = tk.Frame(right_frame, bg="#313244")
        self.col_stats_frame.pack(fill=tk.X, padx=15, pady=5)
        for i in range(8):
            var = tk.StringVar(value=f"C{i+1}: 0")
            self.col_stats_vars[i] = var
        self._refresh_col_stats_labels()

        ttk.Separator(right_frame, orient="horizontal").pack(fill=tk.X, padx=15, pady=5)

        tk.Label(
            right_frame, text="-- 标定区域 --", fg="#cdd6f4", bg="#313244",
            font=("Microsoft YaHei", 10, "bold")
        ).pack(pady=(10, 3))
        tk.Label(
            right_frame, text="F1=左上角  F2=右下角",
            fg="#6c7086", bg="#313244", font=("Microsoft YaHei", 8)
        ).pack()

        btn_fr = tk.Frame(right_frame, bg="#313244")
        btn_fr.pack(pady=6)
        tk.Button(btn_fr, text="设定左上角", command=self._mark_topleft,
                  bg="#45475a", fg="#cdd6f4", font=("Microsoft YaHei", 10),
                  activebackground="#585b70", relief=tk.FLAT, padx=12, pady=4
                  ).pack(side=tk.LEFT, padx=3)
        tk.Button(btn_fr, text="设定右下角", command=self._mark_bottomright,
                  bg="#45475a", fg="#cdd6f4", font=("Microsoft YaHei", 10),
                  activebackground="#585b70", relief=tk.FLAT, padx=12, pady=4
                  ).pack(side=tk.LEFT, padx=3)

        ttk.Separator(right_frame, orient="horizontal").pack(fill=tk.X, padx=15, pady=5)

        tk.Label(
            right_frame, text="-- 参数设置 --", fg="#cdd6f4", bg="#313244",
            font=("Microsoft YaHei", 10, "bold")
        ).pack(pady=(10, 3))

        self._slider(right_frame, "列数", 1, 8, 4, "columns")
        self._slider(right_frame, "检测线(%)", 50, 98, 88, "detect_ratio_pct")
        self._slider(right_frame, "暗度阈值", 30, 150, 80, "darkness_threshold")

        ttk.Separator(right_frame, orient="horizontal").pack(fill=tk.X, padx=15, pady=10)

        self.start_btn = tk.Button(
            right_frame, text="开始 (F3)", command=self._toggle_running,
            bg="#a6e3a1", fg="#1e1e2e", font=("Microsoft YaHei", 12, "bold"),
            activebackground="#94e2d5", relief=tk.FLAT, padx=30, pady=8
        )
        self.start_btn.pack(pady=5)

        self.arch_var = tk.StringVar(value="架构: 截图[Core1] + 各列[Core2+]")
        tk.Label(
            right_frame, textvariable=self.arch_var, fg="#a6adc8", bg="#313244",
            font=("Microsoft YaHei", 8), wraplength=260
        ).pack(pady=(5, 10))

    def _slider(self, parent, label, frm, to, default, key):
        f = tk.Frame(parent, bg="#313244")
        f.pack(fill=tk.X, padx=15, pady=2)
        tk.Label(f, text=label, fg="#bac2de", bg="#313244",
                 font=("Microsoft YaHei", 9)).pack(side=tk.LEFT)
        var = tk.IntVar(value=default)
        tk.Scale(
            f, from_=frm, to=to, orient=tk.HORIZONTAL, variable=var,
            bg="#313244", fg="#cdd6f4", troughcolor="#45475a",
            activebackground="#585b70", highlightthickness=0, length=120,
            command=lambda v, k=key: self._on_slider(k, int(v))
        ).pack(side=tk.RIGHT)
        setattr(self, f"_s_{key}", var)

    def _on_slider(self, key, val):
        if key == "columns":
            self.config["columns"] = val
            self._refresh_col_stats_labels()
            if self.top_left and self.bottom_right:
                self._recalc_geometry()
                self._spawn_workers()
        elif key == "detect_ratio_pct":
            self.config["detect_ratio"] = val / 100.0
        elif key == "darkness_threshold":
            self.config["darkness_threshold"] = val

    def _refresh_col_stats_labels(self):
        for widget in self.col_stats_frame.winfo_children():
            widget.destroy()
        cols = self.config["columns"]
        for i in range(cols):
            var = self.col_stats_vars[i]
            var.set(f"C{i + 1}: 0")
            tk.Label(
                self.col_stats_frame, textvariable=var, fg="#f9e2af", bg="#313244",
                font=("Consolas", 9)
            ).pack(side=tk.LEFT, padx=4)

    # ===== 标定 =====
    def _mark_topleft(self):
        self.marking = "tl"
        self.status_var.set("状态：在预览图上点击左上角...")
        self.canvas.configure(cursor="crosshair")

    def _mark_bottomright(self):
        self.marking = "br"
        self.status_var.set("状态：在预览图上点击右下角...")
        self.canvas.configure(cursor="crosshair")

    def _on_canvas_click(self, event):
        if self.marking is None:
            return
        sx, sy = self._canvas_to_screen(event.x, event.y)
        if sx is None:
            return
        if self.marking == "tl":
            self.top_left = (sx, sy)
            self.status_var.set(f"左上角=({sx},{sy})")
        else:
            self.bottom_right = (sx, sy)
            self.status_var.set(f"右下角=({sx},{sy})")
        self.marking = None
        self.canvas.configure(cursor="cross")
        if self.top_left and self.bottom_right:
            x1, y1 = self.top_left
            x2, y2 = self.bottom_right
            self.area_var.set(f"区域：{x2 - x1}x{y2 - y1}  ({x1},{y1})-({x2},{y2})")
            self._recalc_geometry()
            self._spawn_workers()
            self.status_var.set("状态：就绪 - 按开始！")

    def _canvas_to_screen(self, cx, cy):
        if not hasattr(self, "last_screen_region"):
            return None, None
        lsr = self.last_screen_region
        ox = max(0, (self.canvas.winfo_width() - lsr["iw"]) // 2)
        oy = max(0, (self.canvas.winfo_height() - lsr["ih"]) // 2)
        rx = (cx - ox) / lsr["scale"]
        ry = (cy - oy) / lsr["scale"]
        return lsr["left"] + int(rx), lsr["top"] + int(ry)

    # ===== 预览 =====
    def _preview_loop(self):
        last_draw = 0
        while not self.exit_flag:
            try:
                if self.top_left and self.bottom_right:
                    x1, y1 = self.top_left
                    x2, y2 = self.bottom_right
                    mon = {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}
                else:
                    sw = user32.GetSystemMetrics(SM_CXSCREEN)
                    sh = user32.GetSystemMetrics(SM_CYSCREEN)
                    mon = {"left": sw // 4, "top": sh // 4,
                           "width": sw // 2, "height": sh // 2}
                if mon["width"] <= 0 or mon["height"] <= 0:
                    time.sleep(0.1)
                    continue

                img = win32_screenshot(mon["left"], mon["top"], mon["width"], mon["height"])
                pil_img = Image.fromarray(img[:, :, ::-1])

                cw = self.canvas.winfo_width()
                ch = self.canvas.winfo_height()
                if cw < 50: cw = 600
                if ch < 50: ch = 500

                scale = min(cw / pil_img.width, ch / pil_img.height) * 0.95
                nw, nh = int(pil_img.width * scale), int(pil_img.height * scale)
                pil_img = pil_img.resize((nw, nh), Image.LANCZOS)

                self.last_screen_region = {
                    "left": mon["left"], "top": mon["top"],
                    "scale": scale, "iw": nw, "ih": nh,
                }

                pil_img = self._draw_overlay(pil_img)
                self.overlay_image = ImageTk.PhotoImage(pil_img)

                now = time.perf_counter()
                if now - last_draw > 0.05:
                    self.root.after(0, self._update_canvas)
                    last_draw = now
            except Exception:
                pass
            time.sleep(0.03)

    def _draw_overlay(self, img):
        draw = ImageDraw.Draw(img)
        w, h = img.size
        if self.top_left and self.bottom_right:
            cols = self.config["columns"]
            cw = w / cols
            for i in range(1, cols):
                x = int(cw * i)
                draw.line([(x, 0), (x, h)], fill="#45475a", width=1)
            dy = int(h * self.config["detect_ratio"])
            draw.line([(0, dy), (w, dy)], fill="#f38ba8", width=2)
            draw.text((4, dy - 18), "DETECT", fill="#f38ba8")
            draw.rectangle([(0, 0), (w - 1, h - 1)], outline="#89b4fa", width=2)
            return img

    def _update_canvas(self):
        if self.overlay_image:
            self.canvas.delete("all")
            cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
            iw, ih = self.overlay_image.width(), self.overlay_image.height()
            self.canvas.create_image(max(0, (cw - iw) // 2), max(0, (ch - ih) // 2),
                                     anchor=tk.NW, image=self.overlay_image)

    # ===== 热键轮询 =====
    def _hotkey_poll(self):
        VK_F1, VK_F2, VK_F3 = 0x70, 0x71, 0x72
        prev = {0x70: False, 0x71: False, 0x72: False}
        actions = {0x70: self._on_f1, 0x71: self._on_f2, 0x72: self._on_f3}
        while not self.exit_flag:
            for vk, fn in actions.items():
                state = user32.GetAsyncKeyState(vk) & 0x8000
                if state and not prev[vk]:
                    self.root.after(0, fn)
                prev[vk] = state
            time.sleep(0.015)

    def _on_f1(self):
        pt = POINT()
        user32.GetCursorPos(byref(pt))
        self.top_left = (pt.x, pt.y)
        self.status_var.set(f"左上角=({pt.x},{pt.y})")
        if self.bottom_right:
            x2, y2 = self.bottom_right
            self.area_var.set(f"区域：{x2 - pt.x}x{y2 - pt.y}  ({pt.x},{pt.y})-({x2},{y2})")
            self._recalc_geometry()
            self._spawn_workers()
            self.status_var.set("状态：就绪 - 按开始！")

    def _on_f2(self):
        pt = POINT()
        user32.GetCursorPos(byref(pt))
        self.bottom_right = (pt.x, pt.y)
        self.status_var.set(f"右下角=({pt.x},{pt.y})")
        if self.top_left:
            x1, y1 = self.top_left
            self.area_var.set(f"区域：{pt.x - x1}x{pt.y - y1}  ({x1},{y1})-({pt.x},{pt.y})")
            self._recalc_geometry()
            self._spawn_workers()
            self.status_var.set("状态：就绪 - 按开始！")

    def _on_f3(self):
        self._toggle_running()

    def _toggle_running(self):
        if self.top_left is None or self.bottom_right is None:
            messagebox.showwarning("提示", "请先标定游戏区域！")
            return
        self.running = not self.running
        # 同步状态给所有 Worker
        for w in self.workers:
            w.col_state["running"] = self.running
            w.col_state["col_centers"] = self.col_centers
        if self.running:
            self.start_btn.configure(text="停止 (F3)", bg="#f38ba8", activebackground="#eba0ac")
            self.status_var.set("状态：运行中（多核并行）")
        else:
            self.start_btn.configure(text="开始 (F3)", bg="#a6e3a1", activebackground="#94e2d5")
            self.status_var.set("状态：已暂停")
            # 松开所有列（以防万一）
            for w in self.workers:
                cx, cy = self.col_centers.get(w.col_idx, (0, 0))
                if cx > 0:
                    win32_mouse_up(cx, cy)

    def _update_stats_display(self):
        if not self.exit_flag:
            cols = self.config["columns"]
            parts = []
            total = 0
            for i in range(cols):
                c = self.click_stats.get(i, 0)
                total += c
                parts.append(f"C{i + 1}:{c}")
            self.status_var.set(
                f"点击: {total}  " + " | ".join(parts) if total > 0 else "状态：空闲"
            )
            self.root.after(150, self._update_stats_display)

    def _on_close(self):
        self.exit_flag = True
        self.running = False
        self.cap_state["exit"] = True
        self._kill_workers()
        self.root.destroy()


def main():
    root = tk.Tk()
    SpeedBot(root)
    root.mainloop()


if __name__ == "__main__":
    main()
