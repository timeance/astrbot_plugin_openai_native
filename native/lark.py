"""Deliver original images through AstrBot's authenticated Feishu client."""

from __future__ import annotations

import json
import time
from pathlib import Path
from uuid import uuid4

from .models import NativeError


async def send_image(event, artifact, diagnostics):
    # Keep the optional adapter SDK out of imports for other platforms.
    from lark_oapi.api.im.v1 import (
        CreateImageRequest,
        CreateImageRequestBody,
        ReplyMessageRequest,
        ReplyMessageRequestBody,
    )

    stage, state, code = "upload", "unknown", None
    started = time.monotonic()
    details = {
        "platform": "lark",
        "artifact_id": artifact.artifact_id,
        "mime": artifact.mime,
        "size_bytes": artifact.size_bytes,
    }
    try:
        with Path(artifact.path).open("rb") as original:
            request = (
                CreateImageRequest.builder()
                .request_body(CreateImageRequestBody.builder().image_type("message").image(original).build())
                .build()
            )
            response = await event.bot.im.v1.image.acreate(request)
        code = response.code if type(response.code) is int else None
        if not response.success():
            state = "failed"
            raise NativeError("delivery_failed", "飞书图片上传失败，请查看诊断中的返回码。")
        image_key = getattr(response.data, "image_key", None)
        if not isinstance(image_key, str) or not image_key.strip():
            raise NativeError("delivery_failed", "飞书图片上传未返回资源标识，投递未确认。")
        diagnostics.add(
            event,
            kind="image_delivery",
            stage=stage,
            state="uploaded",
            code=code,
            duration_ms=round((time.monotonic() - started) * 1000, 2),
            **details,
        )

        stage, code = "send", None
        started = time.monotonic()
        request = (
            ReplyMessageRequest.builder()
            .message_id(event.message_obj.message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .content(json.dumps({"image_key": image_key}))
                .msg_type("image")
                .uuid(str(uuid4()))
                .reply_in_thread(False)
                .build()
            )
            .build()
        )
        response = await event.bot.im.v1.message.areply(request)
        code = response.code if type(response.code) is int else None
        if not response.success():
            state = "failed"
            raise NativeError("delivery_failed", "飞书图片发送失败，请查看诊断中的返回码。")
        message_id = getattr(response.data, "message_id", None)
        if not isinstance(message_id, str) or not message_id.strip():
            raise NativeError("delivery_failed", "飞书图片发送未返回消息标识，投递未确认。")
        state = "sent"
    finally:
        diagnostics.add(
            event,
            kind="image_delivery",
            stage=stage,
            state=state,
            code=code,
            duration_ms=round((time.monotonic() - started) * 1000, 2),
            **details,
        )
