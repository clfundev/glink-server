import asyncio
import json
import logging
import os
import platform
import socket
import time

import pyautogui
import pyperclip
from websockets.asyncio.server import ServerConnection, serve

from .screen_grabber import DEFAULT_FPS, DEFAULT_QUALITY, ScreenGrabber

WEBSOCKET_PORT = 8765

# 指令类型
LEFT_CLICK = "lclick"
RIGHT_CLICK = "rclick"
DOUBLE_LEFT_CLICK = "dlclick"
SCROLL = "scroll"
KEYBOARD_INPUT = "key"
TEXT_INPUT = "text"

# 时间同步类型：客户端用它把本地单调时钟换算到服务端时钟
TIME_SYNC = "time_sync"
TIME_SYNC_ACK = "time_sync_ack"

# 缓存屏幕宽高
SCREEN_W, SCREEN_H = pyautogui.size()

logger = logging.getLogger(__name__)

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0  # 禁用延迟，立即响应控制指令


def _now_us() -> int:
    """服务端墙钟时间（epoch 微秒），与帧头里的时间戳同源"""
    return time.time_ns() // 1000


def _env_int(name: str, default: int) -> int:
    """读取整型环境变量，缺省或非法时回退到默认值"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r, fallback to %d", name, raw, default)
        return default


# 可通过环境变量调整：GLINK_FPS（默认 20）、GLINK_JPEG_QUALITY（默认 80）
screen_grabber = ScreenGrabber(
    fps=_env_int("GLINK_FPS", DEFAULT_FPS),
    quality=_env_int("GLINK_JPEG_QUALITY", DEFAULT_QUALITY),
)


# 执行来自客户端的控制指令
def execute_command(command: dict) -> None:
    try:
        logger.info(f"Execute command: {command}")
        command_type = command["type"]
        if command_type == LEFT_CLICK:
            x_ratio = command["xRatio"]
            y_ratio = command["yRatio"]
            x = int(x_ratio * SCREEN_W)
            y = int(y_ratio * SCREEN_H)
            pyautogui.leftClick(x, y)
            logger.info(f"Left click ({x}, {y})")
        elif command_type == RIGHT_CLICK:
            x_ratio = command["xRatio"]
            y_ratio = command["yRatio"]
            x = int(x_ratio * SCREEN_W)
            y = int(y_ratio * SCREEN_H)
            pyautogui.rightClick(x, y)
            logger.info(f"Right click ({x}, {y})")
        elif command_type == DOUBLE_LEFT_CLICK:
            x_ratio = command["xRatio"]
            y_ratio = command["yRatio"]
            x = int(x_ratio * SCREEN_W)
            y = int(y_ratio * SCREEN_H)
            pyautogui.doubleClick(x, y)
            logger.info(f"Double left click ({x}, {y})")
        elif command_type == SCROLL:
            amount = command["amount"]
            pyautogui.scroll(amount)
            logger.info(f"Scroll {amount}")
        elif command_type == KEYBOARD_INPUT:
            key_name = command["keyName"]
            pyautogui.press(key_name)
            logger.info(f"Press key [{key_name}]")
        elif command_type == TEXT_INPUT:
            text = command["text"]
            type(text)
            logger.info(f"Input text [{text}]")
    except Exception:
        logger.exception("Execute command error")


# 通过复制粘贴实现文本输入
def type(text: str):
    pyperclip.copy(text)
    if platform.system() == "Darwin":
        pyautogui.hotkey("command", "v")
    else:
        pyautogui.hotkey("ctrl", "v")


def _parse_json_object(message) -> dict | None:
    """解析 JSON，成功返回 dict，失败返回 None"""
    if not isinstance(message, str):
        return None
    try:
        payload = json.loads(message)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


async def handle_time_sync(websocket: ServerConnection, request: dict) -> None:
    """NTP 式四次时间戳，用于估算客户端与服务端时钟偏差

    客户端发送时间 t1, 服务端收到时间 t2, 服务端回复时间 t3, 客户端收到时间 t4
    网络往返 (RTT) = (t4 - t1) - (t3 - t2)
    时钟偏差 = ((t2 - t1) + (t3 - t4)) / 2
    """
    try:
        sync_id = request["id"]
        t1 = int(request["t1"])
    except (KeyError, TypeError, ValueError):
        logger.warning(f"Invalid time sync request: {request!r}")
        return

    t2 = _now_us()
    response = json.dumps(
        {
            "type": TIME_SYNC_ACK,
            "id": sync_id,
            "t1": t1,
            "t2": t2,
            "t3": _now_us(),  # 忽略JSON序列化误差
        },
        separators=(",", ":"),  # 去掉JSON字符串中的多余空格
    )
    await websocket.send(response)


# 处理WebSocket连接
async def handle_client(websocket: ServerConnection):
    logger.info(f"Client [{websocket.id}] connected")
    try:
        await screen_grabber.register(websocket)
        async for message in websocket:
            command = _parse_json_object(message)
            if command is None:
                continue

            # 处理时间同步
            if command.get("type") == TIME_SYNC:
                await handle_time_sync(websocket, command)
                continue

            # 处理控制命令
            await asyncio.get_event_loop().run_in_executor(
                None, execute_command, command
            )
    except Exception:
        logger.exception("WebSocket connection error")
    finally:
        await screen_grabber.unregister(websocket)
        logger.info(f"Client [{websocket.id}] disconnected")


async def run_remote_desktop_service():
    logger.info(
        f"WebSocket server started on ws://{socket.gethostbyname(socket.gethostname())}:{WEBSOCKET_PORT}"
    )
    async with serve(handle_client, "", WEBSOCKET_PORT):
        await asyncio.Event().wait()
