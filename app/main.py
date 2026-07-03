# -*- coding: utf-8 -*-
"""
FastAPI WebSocket 聊天服务
- 静态页面挂载到 /
- 多浏览器/多设备通过 /ws 建立 WebSocket 连接
- 消息仅保存在内存中，服务重启后丢失
- 每 12 小时自动清空一次历史消息并通知在线客户端
"""

import asyncio
import base64
import binascii
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles


APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"

TIMEZONE = os.environ.get("TZ", "Asia/Shanghai")
CLEANUP_CRON = os.environ.get("CLEANUP_CRON", "0 */12 * * *")
MAX_MESSAGE_LENGTH = int(os.environ.get("MAX_MESSAGE_LENGTH", "1000"))
MAX_IMAGE_BYTES = int(os.environ.get("MAX_IMAGE_BYTES", str(2 * 1024 * 1024)))
MAX_MESSAGES = int(os.environ.get("MAX_MESSAGES", "500"))
IMAGE_DATA_URL_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$")

messages: list[dict[str, Any]] = []
clients: set[WebSocket] = set()
state_lock = asyncio.Lock()
cleanup_cron = CLEANUP_CRON


def now_text() -> str:
    return datetime.now(ZoneInfo(TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")


def make_message(content: str, image: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex,
        "content": content,
        "image": image,
        "sent_at": now_text(),
    }


async def add_message(content: str, image: dict[str, str] | None = None) -> dict[str, Any]:
    message = make_message(content, image)
    async with state_lock:
        messages.append(message)
        if len(messages) > MAX_MESSAGES:
            del messages[: len(messages) - MAX_MESSAGES]
    return message


async def send_json_safe(websocket: WebSocket, payload: dict[str, Any]) -> bool:
    try:
        await websocket.send_json(payload)
        return True
    except Exception:
        return False


async def broadcast(payload: dict[str, Any]) -> None:
    async with state_lock:
        current_clients = list(clients)

    results = await asyncio.gather(
        *(send_json_safe(client, payload) for client in current_clients),
        return_exceptions=True,
    )
    dead_clients = [
        client
        for client, result in zip(current_clients, results)
        if result is not True
    ]

    if dead_clients:
        async with state_lock:
            for client in dead_clients:
                clients.discard(client)


def cron_field_matches(field: str, value: int, min_value: int, max_value: int) -> bool:
    for item in field.split(","):
        item = item.strip()
        if item == "*":
            return True
        if item.startswith("*/"):
            try:
                step = int(item[2:])
            except ValueError:
                return False
            if step <= 0:
                return False
            if (value - min_value) % step == 0:
                return True
            continue
        try:
            expected = int(item)
        except ValueError:
            return False
        if min_value <= expected <= max_value and value == expected:
            return True
    return False


def cron_field_is_valid(field: str, min_value: int, max_value: int) -> bool:
    if not field:
        return False

    for item in field.split(","):
        item = item.strip()
        if item == "*":
            continue
        if item.startswith("*/"):
            try:
                step = int(item[2:])
            except ValueError:
                return False
            if step <= 0 or step > max_value - min_value + 1:
                return False
            continue
        try:
            expected = int(item)
        except ValueError:
            return False
        if not min_value <= expected <= max_value:
            return False
    return True


def is_valid_cron(expression: str) -> bool:
    parts = expression.split()
    if len(parts) != 5:
        return False

    minute, hour, day, month, weekday = parts
    return (
        cron_field_is_valid(minute, 0, 59)
        and cron_field_is_valid(hour, 0, 23)
        and cron_field_is_valid(day, 1, 31)
        and cron_field_is_valid(month, 1, 12)
        and cron_field_is_valid(weekday, 0, 7)
    )


def cron_matches(expression: str, moment: datetime) -> bool:
    parts = expression.split()
    if len(parts) != 5:
        return False

    minute, hour, day, month, weekday = parts
    cron_weekday = moment.isoweekday() % 7
    return (
        cron_field_matches(minute, moment.minute, 0, 59)
        and cron_field_matches(hour, moment.hour, 0, 23)
        and cron_field_matches(day, moment.day, 1, 31)
        and cron_field_matches(month, moment.month, 1, 12)
        and (
            cron_field_matches(weekday, cron_weekday, 0, 7)
            or (cron_weekday == 0 and cron_field_matches(weekday, 7, 0, 7))
        )
    )


async def clear_messages(reason: str) -> None:
    async with state_lock:
        messages.clear()
    await broadcast({"type": "clear", "reason": reason, "message": "messages cleaned"})


async def cleanup_loop() -> None:
    last_cleanup_key = ""
    while True:
        await asyncio.sleep(5)
        now = datetime.now(ZoneInfo(TIMEZONE))
        cleanup_key = now.strftime("%Y-%m-%d %H:%M")
        async with state_lock:
            expression = cleanup_cron

        if cleanup_key != last_cleanup_key and cron_matches(expression, now):
            last_cleanup_key = cleanup_key
            await clear_messages("auto")


def normalize_image(raw_image: Any) -> tuple[dict[str, str] | None, str | None]:
    if raw_image in (None, ""):
        return None, None

    if not isinstance(raw_image, dict):
        return None, "图片字段格式不正确"

    data_url = str(raw_image.get("data", "")).strip()
    name = str(raw_image.get("name", "image")).strip()[:120] or "image"
    mime = str(raw_image.get("mime", "")).strip()
    match = IMAGE_DATA_URL_RE.fullmatch(data_url)
    if not match:
        return None, "图片必须是 base64 data URL"

    data_mime, encoded = match.groups()
    if mime and mime != data_mime:
        return None, "图片 MIME 类型不一致"

    try:
        image_bytes = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None, "图片 base64 内容无效"

    if len(image_bytes) > MAX_IMAGE_BYTES:
        max_mb = MAX_IMAGE_BYTES / 1024 / 1024
        return None, f"图片不能超过 {max_mb:.1f}MB"

    return {
        "name": name,
        "mime": data_mime,
        "data": data_url,
        "size": str(len(image_bytes)),
    }, None


@asynccontextmanager
async def lifespan(_: FastAPI):
    cleanup_task = asyncio.create_task(cleanup_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Msg Sync", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def settings_payload() -> dict[str, Any]:
    return {"cleanup_cron": cleanup_cron}


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
async def health():
    async with state_lock:
        message_count = len(messages)
        client_count = len(clients)
        expression = cleanup_cron
    return {
        "ok": True,
        "message_count": message_count,
        "client_count": client_count,
        "cleanup_cron": expression,
    }


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    global cleanup_cron

    await websocket.accept()

    async with state_lock:
        clients.add(websocket)
        history = list(messages)
        settings = settings_payload()

    await send_json_safe(websocket, {"type": "history", "messages": history, "settings": settings})

    try:
        while True:
            data = await websocket.receive_json()

            message_type = data.get("type")
            if message_type == "clear_messages":
                await clear_messages("manual")
                continue

            if message_type == "set_cleanup_cron":
                expression = str(data.get("cleanup_cron", "")).strip()
                if not is_valid_cron(expression):
                    await send_json_safe(websocket, {"type": "error", "message": "清理时间设置无效"})
                    continue

                async with state_lock:
                    cleanup_cron = expression
                    settings = settings_payload()
                await broadcast({"type": "settings", "settings": settings})
                continue

            if message_type != "message":
                await send_json_safe(websocket, {"type": "error", "message": "不支持的消息类型"})
                continue

            content = str(data.get("content", "")).strip()
            image, image_error = normalize_image(data.get("image"))
            if image_error:
                await send_json_safe(websocket, {"type": "error", "message": image_error})
                continue

            if len(content) > MAX_MESSAGE_LENGTH:
                await send_json_safe(websocket, {"type": "error", "message": f"消息不能超过 {MAX_MESSAGE_LENGTH} 个字符"})
                continue

            if not content and image is None:
                await send_json_safe(websocket, {"type": "error", "message": "消息内容不能为空"})
                continue

            message = await add_message(content, image)
            await broadcast({"type": "message", "message": message})
    except WebSocketDisconnect:
        pass
    except Exception:
        await send_json_safe(websocket, {"type": "error", "message": "消息格式必须是 JSON"})
    finally:
        async with state_lock:
            clients.discard(websocket)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        reload=os.environ.get("UVICORN_RELOAD", "false").lower() in {"1", "true", "yes"},
    )
