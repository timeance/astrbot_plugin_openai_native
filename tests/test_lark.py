"""Feishu image delivery uses the host client and checks both API responses."""

from __future__ import annotations

import asyncio
import hashlib
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from test_bridge import Event
from test_bridge import bridge as bridge
from test_bridge import plugin as plugin
from test_service import make_service

from native.identity import image_trigger_allowed
from native.models import Artifact, ImageBatch, ImageRequest, NativeError, RemoteImage


@pytest.fixture
def lark_event():
    event = Event()
    event.get_platform_name = lambda: "lark"
    event.get_self_id = lambda: "ou_bot"
    event.bot = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                image=SimpleNamespace(
                    acreate=AsyncMock(
                        return_value=SimpleNamespace(
                            success=lambda: True,
                            code=0,
                            data=SimpleNamespace(image_key="img_uploaded"),
                        )
                    )
                ),
                message=SimpleNamespace(
                    areply=AsyncMock(
                        return_value=SimpleNamespace(
                            success=lambda: True,
                            code=0,
                            data=SimpleNamespace(message_id="om_delivered"),
                        )
                    )
                ),
            )
        )
    )
    return event


@pytest.mark.parametrize("output_format", ["PNG", "JPEG", "WEBP", "GIF"])
@pytest.mark.parametrize("private", [False, True])
async def test_lark_upload_preserves_original_and_replies_to_source(
    plugin,
    lark_event,
    tmp_path,
    output_format,
    private,
):
    stream = BytesIO()
    image = Image.new("RGB", (32, 32), "blue")
    options = {}
    if output_format == "GIF":
        options = {"save_all": True, "append_images": [Image.new("RGB", (32, 32), "red")], "duration": 30}
    image.save(stream, format=output_format, **options)
    original = stream.getvalue()
    path = tmp_path / ("original." + output_format.lower())
    path.write_bytes(original)
    artifact = Artifact(
        "asset",
        str(path),
        "image/" + output_format.lower(),
        len(original),
        hashlib.sha256(original).hexdigest(),
        32,
        32,
    )
    if private:
        lark_event.group = ""
        lark_event.unified_msg_origin = "lark:FriendMessage:ou_user"
    uploaded = []

    async def upload(request):
        assert request.request_body.image_type == "message"
        uploaded.append(request.request_body.image.read())
        return SimpleNamespace(success=lambda: True, code=0, data=SimpleNamespace(image_key="img_uploaded"))

    lark_event.bot.im.v1.image.acreate.side_effect = upload
    plugin.service.quota.return_value = {"image": []}
    await plugin._deliver(lark_event, [artifact])
    assert uploaded == [original] and path.read_bytes() == original
    reply = lark_event.bot.im.v1.message.areply.await_args.args[0]
    assert reply.message_id == lark_event.message_obj.message_id
    assert reply.request_body.msg_type == "image"
    assert json.loads(reply.request_body.content) == {"image_key": "img_uploaded"}
    assert reply.request_body.uuid and reply.request_body.reply_in_thread is False
    assert lark_event._has_send_oper is True
    lark_event.send.assert_not_awaited()


@pytest.mark.parametrize("stage", ["upload", "send"])
@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [("rejected", 99991672), ("missing_data", 0), ("missing_id", 0), ("timeout", None)],
)
async def test_lark_failed_or_unconfirmed_response_is_not_success(
    plugin,
    lark_event,
    tmp_path,
    png_data,
    stage,
    failure,
    expected_code,
):
    path = tmp_path / "original.png"
    path.write_bytes(png_data)
    artifact = Artifact("asset", str(path), "image/png", len(png_data), "hash", 32, 32)
    endpoint = (
        lark_event.bot.im.v1.image.acreate if stage == "upload" else lark_event.bot.im.v1.message.areply
    )
    if failure == "timeout":
        endpoint.side_effect = TimeoutError("PRIVATE_TOKEN and PRIVATE_MESSAGE")
    else:
        endpoint.return_value = SimpleNamespace(
            success=lambda: failure != "rejected",
            code=99991672 if failure == "rejected" else 0,
            msg="PRIVATE_TOKEN and PRIVATE_MESSAGE",
            data=None if failure == "missing_data" else SimpleNamespace(image_key="", message_id=""),
        )
    plugin.service.diagnostics.enabled = True
    with pytest.raises(TimeoutError if failure == "timeout" else NativeError):
        await plugin._deliver(lark_event, [artifact])
    records = plugin.service.diagnostics.snapshot()
    assert records[0]["stage"] == stage
    assert records[0]["state"] in {"failed", "unknown"}
    assert records[0]["code"] == expected_code
    assert "PRIVATE_" not in json.dumps(records)
    assert str(path) not in json.dumps(records)
    assert path.read_bytes() == png_data
    if stage == "upload":
        lark_event.bot.im.v1.message.areply.assert_not_awaited()


@pytest.mark.parametrize("stage", ["upload", "send"])
async def test_lark_cancellation_keeps_delivery_unconfirmed(plugin, lark_event, tmp_path, png_data, stage):
    path = tmp_path / "original.png"
    path.write_bytes(png_data)
    artifact = Artifact("asset", str(path), "image/png", len(png_data), "hash", 32, 32)
    endpoint = (
        lark_event.bot.im.v1.image.acreate if stage == "upload" else lark_event.bot.im.v1.message.areply
    )
    endpoint.side_effect = asyncio.CancelledError()
    plugin.service.diagnostics.enabled = True
    with pytest.raises(asyncio.CancelledError):
        await plugin._deliver(lark_event, [artifact])
    assert plugin.service.diagnostics.snapshot()[0]["state"] == "unknown"


async def test_lark_partial_delivery_preserves_results_and_never_regenerates(
    plugin,
    lark_event,
    tmp_path,
    png_data,
):
    service = await make_service(tmp_path)
    plugin.service = service
    service.delivery = plugin._deliver
    service.diagnostics.enabled = True
    service.image_adapter.generate = AsyncMock(return_value=ImageBatch([RemoteImage(data=png_data)]))
    lark_event.bot.im.v1.message.areply.side_effect = [
        SimpleNamespace(success=lambda: True, code=0, data=SimpleNamespace(message_id="om_first")),
        SimpleNamespace(success=lambda: False, code=230002, data=None, msg="PRIVATE_MESSAGE"),
    ]
    try:
        handle = await service.submit_image(lark_event, ImageRequest("two circles", n=2), deliver=True)
        await asyncio.wait_for(service.queue.join(), 10)
        result = await service.get_task(lark_event, handle.task_id)
        assert result["status"] == "succeeded" and result["generated"] == 2 and result["held"] == 0
        assert result["delivery_status"] == "unknown"
        artifacts = await service.get_results(lark_event, handle.task_id)
        assert len(artifacts) == 2 and all(Path(item.path).read_bytes() == png_data for item in artifacts)
        assert all(
            row["used"] == 2 and row["held"] == 0 for row in (await service.quota(lark_event))["image"]
        )
        assert service.image_adapter.generate.await_count == 2
        assert lark_event.bot.im.v1.message.areply.await_count == 2
        records = service.diagnostics.snapshot()
        assert any(row.get("stage") == "send" and row.get("state") == "sent" for row in records)
        assert "PRIVATE_MESSAGE" not in json.dumps(records)
    finally:
        await service.close()


@pytest.mark.parametrize("mentioned", ["ou_bot", "ou_other", "all", ""])
def test_lark_group_gate_requires_receiving_bot(lark_event, mentioned):
    component = type("At", (), {})()
    component.qq = mentioned
    lark_event.get_messages = lambda: [component]
    assert image_trigger_allowed(lark_event, True) is (mentioned == "ou_bot")
    lark_event.group = ""
    assert image_trigger_allowed(lark_event, True)
