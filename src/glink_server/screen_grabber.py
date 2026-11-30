import asyncio
import contextlib
import ctypes
import logging
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes

import cv2
import dxcam
import numpy as np
import win32gui
from websockets.asyncio.server import ServerConnection

logger = logging.getLogger(__name__)

DEFAULT_FPS = 20
DEFAULT_QUALITY = 80

# 发送超时：超过该时间仍未发完的客户端会被关闭，避免死连接一直挂着一帧
_SEND_TIMEOUT = 15.0
# 两次 GDI 对象数日志之间的最小间隔（秒），仅在 DEBUG 级别下输出
_GDI_LOG_INTERVAL = 5.0
# 光标缓存条目上限，防止自定义光标句柄频繁变化时无限增长
_MAX_CACHED_CURSORS = 32

# 帧协议定义
# 整帧 = 帧头 + JPEG, 帧头占28字节, 包含以下字段:
# | 偏移 | 字段        | 类型 | 说明                    |
# |------|------------|------|-------------------------|
# | 0    | magic      | 4B   | b"GLNK"                 |
# | 4    | version    | u8   | 协议版本                 |
# | 5    | flags      | u8   | 保留                    |
# | 6    | reserved   | u16  | 保留                    |
# | 8    | seq        | u32  | 帧序号, 自增回绕         |
# | 12   | present_us | i64  | 画面呈现时刻(epoch微秒)  |
# | 20   | capture_us | u32  | 屏幕捕获耗时(微秒)       |
# | 24   | encode_us  | u32  | JPEG编码耗时(微秒)       |
_FRAME_MAGIC = b"GLNK"
_FRAME_VERSION = 1
_FRAME_HEADER = struct.Struct("<4sBBHIqII")
FRAME_HEADER_SIZE = _FRAME_HEADER.size


def _now_us() -> int:
    """服务端墙钟时间（epoch 微秒），与帧头里的时间戳同源"""
    return time.time_ns() // 1000


def _qpc_seconds_to_epoch_us(qpc_seconds: float) -> int:
    """把 DXGI 的 QPC 时间戳换算成 epoch 微秒

    dxcam 返回的帧时间戳是 QPC（QueryPerformanceCounter）秒数，
    与 time.perf_counter() 同源，因此用同一时刻的墙钟时间做一次平移即可。
    """
    epoch_us = _now_us() - time.perf_counter_ns() // 1000
    return epoch_us + round(qpc_seconds * 1_000_000)


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_DI_NORMAL = 0x0003
_BI_RGB = 0
_DIB_RGB_COLORS = 0
_SM_CXCURSOR = 13
_GR_GDIOBJECTS = 0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class _BITMAP(ctypes.Structure):
    _fields_ = [
        ("bmType", wintypes.LONG),
        ("bmWidth", wintypes.LONG),
        ("bmHeight", wintypes.LONG),
        ("bmWidthBytes", wintypes.LONG),
        ("bmPlanes", wintypes.WORD),
        ("bmBitsPixel", wintypes.WORD),
        ("bmBits", ctypes.c_void_p),
    ]


_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.ReleaseDC.restype = ctypes.c_int
_user32.DrawIconEx.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HICON,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
    wintypes.HBRUSH,
    wintypes.UINT,
]
_user32.DrawIconEx.restype = wintypes.BOOL

_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC
_gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.c_void_p,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
]
_gdi32.CreateDIBSection.restype = wintypes.HBITMAP
_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL
_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.DeleteDC.restype = wintypes.BOOL
_gdi32.GetObjectW.argtypes = [wintypes.HGDIOBJ, ctypes.c_int, ctypes.c_void_p]
_gdi32.GetObjectW.restype = ctypes.c_int

_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int
_user32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_user32.GetGuiResources.restype = wintypes.DWORD

_kernel32.GetCurrentProcessId.restype = wintypes.DWORD
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


def _get_scale_factor() -> float:
    """系统（主屏）缩放比例，例如 150% 返回 1.5"""
    try:
        return ctypes.windll.shcore.GetScaleFactorForDevice(0) / 100.0
    except Exception:  # noqa: BLE001
        return 1.0


def _icon_bitmap_size(hbitmap) -> tuple[int, int] | None:
    """读取光标位图的宽高；失败返回 None"""
    if not hbitmap:
        return None
    try:
        bitmap = _BITMAP()
        if not _gdi32.GetObjectW(
            int(hbitmap), ctypes.sizeof(_BITMAP), ctypes.byref(bitmap)
        ):
            return None
    except Exception:  # noqa: BLE001
        return None
    if bitmap.bmWidth <= 0 or bitmap.bmHeight <= 0:
        return None
    return bitmap.bmWidth, bitmap.bmHeight


def _draw_icon_to_bgra(hcursor: int, width: int, height: int) -> np.ndarray | None:
    """把光标图标绘制到一张 32 位自顶向下 DIB 上，返回 BGRA 数组"""
    size = max(width, height)
    hdc_screen = _user32.GetDC(None)
    if not hdc_screen:
        return None
    memdc = None
    hbitmap = None
    old_object = None
    try:
        memdc = _gdi32.CreateCompatibleDC(hdc_screen)
        if not memdc:
            return None

        bmi = _BITMAPINFO()
        header = bmi.bmiHeader
        header.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        header.biWidth = size
        header.biHeight = -size  # 负数表示自顶向下，避免光标上下颠倒
        header.biPlanes = 1
        header.biBitCount = 32
        header.biCompression = _BI_RGB

        bits = ctypes.c_void_p()
        hbitmap = _gdi32.CreateDIBSection(
            hdc_screen,
            ctypes.byref(bmi),
            _DIB_RGB_COLORS,
            ctypes.byref(bits),
            None,
            0,
        )
        if not hbitmap or not bits:
            return None

        old_object = _gdi32.SelectObject(memdc, hbitmap)
        if not _user32.DrawIconEx(
            memdc, 0, 0, hcursor, width, height, 0, None, _DI_NORMAL
        ):
            logger.debug(
                "DrawIconEx failed: %s", ctypes.WinError(ctypes.get_last_error())
            )
            return None

        raw = ctypes.cast(bits, ctypes.POINTER(ctypes.c_ubyte))
        view = np.ctypeslib.as_array(raw, shape=(size * size * 4,))
        return view.reshape(size, size, 4).copy()
    finally:
        if memdc:
            if old_object:
                _gdi32.SelectObject(memdc, old_object)
            _gdi32.DeleteDC(memdc)
        if hbitmap:
            _gdi32.DeleteObject(hbitmap)
        _user32.ReleaseDC(None, hdc_screen)


def _cursor_source_size(hbm_color, hbm_mask) -> tuple[int, int]:
    """光标位图尺寸；单色光标的 hbmMask 高度是光标高度的两倍"""
    color_size = _icon_bitmap_size(hbm_color)
    if color_size is not None:
        return color_size
    mask_size = _icon_bitmap_size(hbm_mask)
    if mask_size is not None:
        return mask_size[0], max(1, mask_size[1] // 2)
    return 0, 0


class ScreenGrabber:
    def __init__(self, fps: int = DEFAULT_FPS, quality: int = DEFAULT_QUALITY):
        self._fps: int = max(1, min(60, fps))  # 帧率取值范围为 1~60 fps
        self._quality: int = max(1, min(100, int(quality)))
        self._jpeg_params = [int(cv2.IMWRITE_JPEG_QUALITY), self._quality]
        self._clients: set[ServerConnection] = set()
        self._task: asyncio.Task | None = None
        self._cam: dxcam.DXCamera | None = None  # 非空表示 ScreenGrabber 已启动
        self._executor: ThreadPoolExecutor | None = None
        self._lock = asyncio.Lock()
        # 每个客户端同一时刻最多只有一个发送任务，保证顺序的同时丢弃过期帧
        self._send_tasks: dict[ServerConnection, asyncio.Task] = {}
        # 光标缓存: (句柄, 绘制尺寸) -> (BGR 图像, 不透明掩码, 热点x, 热点y)
        self._cursor_cache: dict[
            tuple[int, int], tuple[np.ndarray, np.ndarray, int, int] | None
        ] = {}
        self._last_gdi_log_time: float = 0.0
        # 帧序号，用于关联同一帧的耗时
        self._seq: int = 0

    async def register(self, ws: ServerConnection):
        async with self._lock:
            self._clients.add(ws)
            await self._start()

    async def unregister(self, ws: ServerConnection):
        async with self._lock:
            # 移除客户端，停止对应的发送任务
            self._clients.discard(ws)
            task = self._send_tasks.pop(ws, None)
            if task is not None and not task.done():
                task.cancel()
            # 无客户端时停止屏幕捕获、释放资源
            if not self._clients:
                await self._stop()

    async def _start(self):
        if self._cam is not None:
            logger.info("ScreenGrabber has already started")
            return

        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="glink-capture")
        camera = None
        try:
            camera = dxcam.create(output_color="BGR")
            camera.start(target_fps=self._fps)
        except Exception:
            executor.shutdown(wait=False, cancel_futures=True)
            if camera is not None:
                with contextlib.suppress(Exception):
                    camera.release()
            raise

        self._executor = executor
        self._cam = camera
        self._task = asyncio.create_task(self._run())
        logger.info(
            "ScreenGrabber started (fps=%d, jpeg_quality=%d)", self._fps, self._quality
        )

    async def _stop(self):
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task  # 等待任务真正结束
            self._task = None

        for task in self._send_tasks.values():
            task.cancel()
        self._send_tasks.clear()

        camera, executor = self._cam, self._executor
        self._cam = None
        self._executor = None

        if camera is not None:
            with contextlib.suppress(Exception):
                camera.stop()
            with contextlib.suppress(Exception):
                camera.release()
        if executor is not None:
            # 正在执行的那一帧会因 camera.stop() 而退出，这里不阻塞事件循环等它
            executor.shutdown(wait=False, cancel_futures=True)

        self._cursor_cache.clear()

    async def _run(self):
        loop = asyncio.get_running_loop()
        while True:
            try:
                data = await loop.run_in_executor(self._executor, self._capture_jpeg)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("ScreenGrabber capture/encode error")
                await asyncio.sleep(0.5)
                continue

            if data is None:
                # 相机已停止/暂无可用帧时避免忙等
                await asyncio.sleep(0.01)
                continue
            if not self._clients:
                continue

            self._broadcast(data)

    def _capture_jpeg(self) -> bytes | None:
        """完成屏幕捕获、绘制光标、JPEG编码、构造帧头，返回帧头 + JPEG"""

        # 屏幕捕获
        camera = self._cam
        if camera is None:
            return None
        frame, present_us = self._grab_frame(camera)
        if frame is None:
            return None

        # 绘制光标 (计入屏幕捕获耗时)
        self._draw_cursor(frame)
        capture_us = max(0, _now_us() - present_us)

        # JPEG编码
        encode_start_us = _now_us()
        ok, buffer = cv2.imencode(".jpg", frame, self._jpeg_params)
        if not ok:
            logger.warning("JPEG encoding failed")
            return None
        encode_us = max(0, _now_us() - encode_start_us)

        self._log_gdi_count_periodically()

        # 构造帧头
        # 0xFFFFFFFF为u32最大值(2^32-1)，seq、capture_us、encode_us都不能超过
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        header = _FRAME_HEADER.pack(
            _FRAME_MAGIC,
            _FRAME_VERSION,
            0,
            0,
            self._seq,
            present_us,
            min(capture_us, 0xFFFFFFFF),
            min(encode_us, 0xFFFFFFFF),
        )
        return header + buffer.tobytes()

    @staticmethod
    def _grab_frame(camera: dxcam.DXCamera) -> tuple[np.ndarray | None, int]:
        """返回 (最新一帧, 呈现时刻)"""
        result = camera.get_latest_frame(with_timestamp=True)
        if result is None:
            return None, 0
        frame, present_seconds = result
        present_us = _qpc_seconds_to_epoch_us(present_seconds)
        now_us = _now_us()
        if present_us <= 0 or present_us > now_us:
            present_us = now_us  # 避免dxcam返回的时间戳不合法
        return frame, present_us

    def _broadcast(self, frame: bytes):
        """把同一帧分发给所有客户端；慢客户端丢弃旧帧而不是阻塞捕获"""
        for ws in tuple(self._clients):
            task = self._send_tasks.get(ws)
            if task is not None and not task.done():
                continue
            self._send_tasks[ws] = asyncio.create_task(self._send_frame(ws, frame))

    async def _send_frame(self, ws: ServerConnection, data: bytes) -> bool:
        try:
            await asyncio.wait_for(ws.send(data), timeout=_SEND_TIMEOUT)
            return True
        except TimeoutError:
            logger.warning("WebSocket send timeout, closing slow client [%s]", ws.id)
            with contextlib.suppress(Exception):
                await ws.close(code=1011, reason="send timeout")
            return False
        except Exception:
            logger.debug("WebSocket send message error", exc_info=True)
            return False

    def _draw_cursor(self, frame: np.ndarray) -> None:
        """把当前光标原地合成到 BGR 帧上；失败时只记录日志，不影响推流"""
        try:
            flags, hcursor, (cursor_x, cursor_y) = win32gui.GetCursorInfo()
            if not flags or not hcursor:
                return  # 光标被隐藏

            ratio = _get_scale_factor()
            # 进程默认 DPI 不感知：系统度量是逻辑像素，截图是物理像素，
            # 因此光标按缩放比例放大，热点也按同样比例换算
            base_size = max(8, _user32.GetSystemMetrics(_SM_CXCURSOR))
            draw_size = max(8, round(base_size * ratio))

            sprite = self._get_cursor_sprite(hcursor, draw_size)
            if sprite is None:
                return

            bgr, mask, hotspot_x, hotspot_y = sprite
            # GetCursorInfo 返回的是 DPI 虚拟化后的逻辑坐标，乘缩放比例得到物理像素
            left = round(cursor_x * ratio) - hotspot_x
            top = round(cursor_y * ratio) - hotspot_y

            sprite_h, sprite_w = mask.shape
            frame_h, frame_w = frame.shape[:2]
            src_x0 = max(0, -left)
            src_y0 = max(0, -top)
            src_x1 = min(sprite_w, frame_w - left)
            src_y1 = min(sprite_h, frame_h - top)
            if src_x1 <= src_x0 or src_y1 <= src_y0:
                return  # 光标完全在画面外

            src = (slice(src_y0, src_y1), slice(src_x0, src_x1))
            dst = (
                slice(top + src_y0, top + src_y1),
                slice(left + src_x0, left + src_x1),
            )
            region = frame[dst]
            sprite_pixels = bgr[src]
            sprite_mask = mask[src]
            region[sprite_mask] = sprite_pixels[sprite_mask]
        except Exception:
            logger.debug("Failed to draw cursor", exc_info=True)

    def _get_cursor_sprite(
        self, hcursor: int, draw_size: int
    ) -> tuple[np.ndarray, np.ndarray, int, int] | None:
        key = (hcursor, draw_size)
        if key in self._cursor_cache:
            return self._cursor_cache[key]

        logger.info("Build and cache new cursor")
        sprite = self._build_cursor_sprite(hcursor, draw_size)
        if len(self._cursor_cache) >= _MAX_CACHED_CURSORS:
            self._cursor_cache.clear()
        self._cursor_cache[key] = sprite
        return sprite

    @staticmethod
    def _build_cursor_sprite(
        hcursor: int, draw_size: int
    ) -> tuple[np.ndarray, np.ndarray, int, int] | None:
        """抓取一次光标位图并转换为 (BGR, 掩码, 热点x, 热点y)"""
        hbm_mask = hbm_color = None
        try:
            try:
                _, hotspot_x, hotspot_y, hbm_mask, hbm_color = win32gui.GetIconInfo(
                    hcursor
                )
            except Exception:
                logger.info("GetIconInfo failed", exc_info=True)
                return None

            source_width, source_height = _cursor_source_size(hbm_color, hbm_mask)
            bgra = _draw_icon_to_bgra(hcursor, draw_size, draw_size)
            if bgra is None:
                return None

            bgr = np.ascontiguousarray(bgra[:, :, :3])
            # GDI 不支持逐像素 alpha：图标外的透明像素为纯黑，沿用旧逻辑将其视为透明
            mask = bgr.max(axis=2) > 0
            if not mask.any():
                return None

            # 热点坐标以源位图为基准，绘制尺寸不同时需要等比换算
            if source_width > 0 and source_height > 0:
                scale = draw_size / max(source_width, source_height)
            else:
                scale = 1.0
            return (
                bgr,
                mask,
                round(hotspot_x * scale),
                round(hotspot_y * scale),
            )
        finally:
            # GetIconInfo 返回的位图句柄由调用方负责释放
            for hbitmap in (hbm_mask, hbm_color):
                if hbitmap and int(hbitmap):
                    with contextlib.suppress(Exception):
                        hbitmap.Close()

    def _log_gdi_count_periodically(self) -> None:
        """DEBUG 级别下定期打印 GDI 对象数，用于检查光标绘制是否泄漏资源"""
        if not logger.isEnabledFor(logging.DEBUG):
            return
        now = time.monotonic()
        if now - self._last_gdi_log_time < _GDI_LOG_INTERVAL:
            return
        self._last_gdi_log_time = now

        pid = _kernel32.GetCurrentProcessId()
        h_process = _kernel32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not h_process:
            return
        try:
            gdi_count = _user32.GetGuiResources(h_process, _GR_GDIOBJECTS)
            logger.debug("PID: %d, current GDI object count: %d", pid, gdi_count)
        except Exception:
            logger.debug("GetGuiResources failed", exc_info=True)
        finally:
            _kernel32.CloseHandle(h_process)
