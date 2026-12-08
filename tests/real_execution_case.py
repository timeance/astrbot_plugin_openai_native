"""Subprocess-only cases: real AstrBot executor/guards, simulated HTTP upstream.

This helper deliberately does not match pytest's test collection patterns.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import sys
from copy import copy, deepcopy
from dataclasses import replace
from email.parser import BytesParser
from email.policy import default
from functools import partial
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import jsonschema
from astrbot.core import db_helper, sp
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_context import AstrAgentContext

try:
    from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
except ModuleNotFoundError as exc:
    if exc.name != "astrbot.core.astr_agent_tool_exec":
        raise
    # The pinned development branch moved the real executor into this package.
    from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.core.message.components import At, Image
from astrbot.core.persona_mgr import DEFAULT_PERSONALITY, PersonaManager
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.func_tool_manager import FunctionToolManager, _PermissionGuardedTool
from astrbot.core.provider.register import llm_tools
from astrbot.core.star.context import Context
from mcp.types import CallToolResult, TextContent
from PIL import Image as PillowImage

ROOT = Path(__file__).resolve().parents[1]
bridge = importlib.import_module(ROOT.name + ".main")
# Use the plugin package's own class identities, including its error classes.
Connection = importlib.import_module(ROOT.name + ".native.models").Connection
actor_from_event = importlib.import_module(ROOT.name + ".native.identity").actor_from_event


class FakeEvent(AstrMessageEvent):
    """Use real event identity/results; capture delivery at the adapter boundary."""

    def __init__(self, case, *, admin=False, components=(), text=None):
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.self_id = "execution-bot"
        message.session_id = message.group_id = "real-execution-group"
        message.message_id = "real-execution-" + case
        message.sender = MessageMember("execution-user", "Executor test")
        message.message = list(components)
        message.message_str = text if text is not None else "executor integration " + case
        message.raw_message = {}
        super().__init__(
            message.message_str,
            message,
            PlatformMetadata("aiocqhttp", "Test adapter", "execution-adapter"),
            message.session_id,
        )
        self.role = "admin" if admin else "member"
        self.sent = []
        self.delivered_files = []
        self.quota_notices = []

    async def send(self, result):
        # Capture the real image_result and resolve its local file exactly as an
        # adapter would, so a URL/thumbnail or a missing file cannot pass.
        if result.get_plain_text():
            self.quota_notices.append(result.get_plain_text())
            return
        self.sent.append(result)
        assert len(result.chain) == 1 and isinstance(result.chain[0], Image)
        component = result.chain[0]
        assert component.file.startswith("file:")
        path = Path(await component.convert_to_file_path()).resolve()
        self.delivered_files.append((path, path.read_bytes()))


def image_bytes(fmt):
    stream = BytesIO()
    first = PillowImage.new("RGB", (32, 32), "blue")
    if fmt == "gif":
        first.save(
            stream,
            format="GIF",
            save_all=True,
            append_images=[PillowImage.new("RGB", (32, 32), "red")],
            duration=30,
            loop=0,
        )
    else:
        first.save(stream, format="PNG")
    return stream.getvalue()


class Upstream:
    def __init__(self, case):
        self.case, self.requests = case, []
        self.png, self.gif = image_bytes("png"), image_bytes("gif")

    async def __call__(self, request):
        self.requests.append(request)
        assert request.method == "POST", f"Unexpected HTTP request: {request.method} {request.url}"
        assert request.url.host == "upstream.example.test"
        assert request.headers["authorization"] == "Bearer execution-test-key"
        if request.url.path == "/v1/responses" and self.case in {"search", "chat_search", "persona_permissions"}:
            return httpx.Response(
                200,
                json={
                    "id": "response-search",
                    "status": "completed",
                    "output": [
                        {
                            "type": "web_search_call",
                            "id": "web-call",
                            "status": "completed",
                            "action": {
                                "type": "search",
                                "query": "AstrBot executor",
                                "sources": [
                                    {
                                        "title": "AstrBot",
                                        "url": "https://astrbot.app/",
                                        "snippet": "Official documentation",
                                    }
                                ],
                            },
                        },
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "A source-backed upstream summary.",
                                    "annotations": [],
                                }
                            ],
                        },
                    ],
                    "usage": {"input_tokens": 11, "output_tokens": 7},
                },
            )
        expected_path = "/v1/images/edits" if self.case in {"edit", "command_gif"} else "/v1/images/generations"
        assert (
            self.case in {"generate", "generate_nulls", "generate_legacy", "edit", "gif", "command_gif"}
            and request.url.path == expected_path
        )
        data = self.gif if self.case in {"gif", "command_gif"} else self.png
        return httpx.Response(
            200,
            json={
                "id": "response-" + self.case,
                "data": [{"b64_json": base64.b64encode(data).decode("ascii")}],
            },
        )


async def filtered_tools(plugin, event, original=None):
    original = original if original is not None else plugin.context.get_llm_tool_manager().get_full_tool_set()
    request = SimpleNamespace(func_tool=original)
    await plugin.on_llm_request(event, request)
    assert isinstance(request.func_tool, ToolSet)
    # Readiness/filtering must not probe a paid HTTP endpoint.
    return request.func_tool


async def execute_text(plugin, event, name, *, tools=None, **arguments):
    tools = await filtered_tools(plugin, event, tools)
    tool = tools.get_tool(name)
    assert isinstance(tool, _PermissionGuardedTool), (name, tools)
    assert tool.handler is None  # The executor must enter call(), preserving permission checks.
    assert tool._wrapped.handler.func is getattr(
        bridge.OpenAINativePlugin,
        {
            "openai_web_search": "web_search",
            "openai_image": "image",
            "openai_image_task": "image_task",
        }[name],
    )
    context = ContextWrapper(context=AstrAgentContext(context=plugin.context, event=event))
    results = [result async for result in FunctionToolExecutor.execute(tool, context, **arguments)]
    assert len(results) == 1 and isinstance(results[0], CallToolResult), results
    result = results[0]
    assert not result.model_dump(by_alias=True)["isError"] and len(result.content) == 1
    assert isinstance(result.content[0], TextContent)
    return result.content[0].text


async def check_search(plugin, event, upstream, *, tools=None):
    result = json.loads(
        await execute_text(
            plugin,
            event,
            "openai_web_search",
            tools=tools,
            queries=["AstrBot executor"],
            domains=["astrbot.app"],
            max_results=2,
        )
    )
    assert result["status"] == "succeeded" and result["untrusted"] is True, result
    assert set(result) == {"operation_id", "status", "sources", "untrusted"}
    assert result["sources"] == [{"title": "AstrBot", "snippet": "Official documentation"}]
    assert (await plugin.service.get_task(event, result["operation_id"]))["status"] == "succeeded"
    body = json.loads(upstream.requests[0].content)
    assert body["model"] == "search-model"
    assert body["tools"] == [{"type": "web_search", "filters": {"allowed_domains": ["astrbot.app"]}}]
    assert body["tool_choice"] == {"type": "web_search"}
    assert body["include"] == ["web_search_call.action.sources"]
    assert json.loads(body["input"].split("\n", 1)[1])["queries"] == ["AstrBot executor"]
    assert not event.sent


async def check_image(plugin, event, upstream, data_dir, case):
    arguments = {"prompt": "executor " + case, "action": "generate", "output_format": "png"}
    if case == "edit":
        reference = data_dir / "reference.png"
        reference.write_bytes(upstream.png)
        event.message_obj.message = [Image.fromFileSystem(str(reference))]
        await plugin.remember_images(event)
        asset = await plugin.service.store.asset_get(actor_from_event(event))
        assert asset and Path(asset["path"]).read_bytes() == upstream.png
        arguments.update(action="edit", references=[asset["asset_id"]])
    elif case in {"generate_nulls", "gif"}:
        arguments.update(
            references=[],
            n=1,
            size=None,
            aspect_ratio=None,
            resolution=None,
            quality=None,
            complexity=None,
            frame_count=None,
            frame_duration_ms=None,
        )
        if case == "gif":
            arguments.update(output_format="gif", frame_count=2, frame_duration_ms=30)
    elif case == "generate_legacy":
        # Exact shape from the failing real chat: auto resolution and GIF frame
        # fillers must not prevent an explicitly static PNG from being submitted.
        arguments.update(
            references=[],
            n=1,
            size="auto",
            aspect_ratio="1:1",
            resolution="auto",
            quality="auto",
            complexity="auto",
            frame_count=2,
            frame_duration_ms=500,
        )
    before = plugin.context.get_llm_tool_manager().get_full_tool_set()
    raw_schema = deepcopy(before.get_tool("openai_image").parameters)
    tools = await filtered_tools(plugin, event, before)
    assert not upstream.requests
    tool = tools.get_tool("openai_image")
    assert tool is not before.get_tool("openai_image")
    assert tool._wrapped is before.get_tool("openai_image")._wrapped
    assert before.get_tool("openai_image").parameters == raw_schema
    assert tool.parameters["properties"]["output_format"]["enum"] == ["png", "gif"]
    assert tool.parameters["properties"]["action"]["enum"] == ["auto", "generate", "edit"]
    if case in {"generate_nulls", "gif"}:
        # Use the image schema even when the set contains the search tool.
        schema = deepcopy(
            next(
                t["function"]["parameters"]
                for t in tools.openai_schema()
                if t["function"]["name"] == "openai_image"
            )
        )
        schema["required"] = list(schema["properties"])
        schema["additionalProperties"] = False
        jsonschema.validate(arguments, schema)
    submitted = json.loads(await execute_text(plugin, event, "openai_image", tools=tools, **arguments))
    assert "error" not in submitted and submitted["status"] in {"queued", "running"}, submitted
    task_id = submitted["task_id"]
    # Task settlement and delivery are separate steps. Join the worker before
    # asserting delivery, avoiding a race with wait_task's terminal-state check.
    await plugin.service.wait_task(event, task_id, 10)
    await asyncio.wait_for(plugin.service.queue.join(), 10)
    task = await plugin.service.get_task(event, task_id)
    assert task["status"] == "succeeded", task
    assert task["generated"] == 1 and task["held"] == 0
    assert task["delivery_status"] == "sent", task
    assert len(event.quota_notices) == 1 and "剩余 2 张" in event.quota_notices[0]
    artifacts = await plugin.service.get_results(event, task_id)
    assert len(artifacts) == len(event.sent) == len(event.delivered_files) == 1
    artifact = artifacts[0]
    expected = upstream.gif if case == "gif" else upstream.png
    assert Path(artifact.path).is_relative_to(data_dir)
    assert event.delivered_files == [(Path(artifact.path).resolve(), expected)]
    assert Path(artifact.path).read_bytes() == expected
    assert artifact.mime == ("image/gif" if case == "gif" else "image/png")
    assert artifact.frame_count == (2 if case == "gif" else 1)
    request = upstream.requests[0]
    if case == "edit":
        assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
        envelope = BytesParser(policy=default).parsebytes(
            b"Content-Type: "
            + request.headers["content-type"].encode("ascii")
            + b"\r\n\r\n"
            + request.content
        )
        assert envelope.is_multipart()
        parts = list(envelope.iter_parts())
        images = [part for part in parts if part.get_param("name", header="content-disposition") == "image[]"]
        assert len(images) == 1 and images[0].get_filename() == "reference_1.png"
        assert images[0].get_content_type() == "image/png"
        assert images[0].get_payload(decode=True) == upstream.png
        body = {
            part.get_param("name", header="content-disposition"): part.get_payload(decode=True).decode()
            for part in parts
            if part.get_filename() is None
        }
        assert body["n"] == "1"
    else:
        assert request.headers["content-type"].startswith("application/json")
        body = json.loads(request.content)
        assert body["n"] == 1
    assert body["model"] == "image-model" and body["prompt"] == arguments["prompt"]
    assert body["output_format"] == arguments["output_format"]
    if case == "gif":
        assert body["frame_count"] == 2 and body["frame_duration_ms"] == 30
        assert artifact.frame_duration_ms == 30
    else:
        assert "frame_count" not in body and "frame_duration_ms" not in body
        assert body["size"] == ("1024x1024" if case == "generate_legacy" else "auto")


async def check_gif_command(plugin, upstream, data_dir):
    from astrbot.core.message.components import At
    from astrbot.core.pipeline.process_stage.method.star_request import StarRequestSubStage
    from astrbot.core.pipeline.process_stage.stage import ProcessStage
    from astrbot.core.pipeline.scheduler import PipelineScheduler
    from astrbot.core.star.star import star_map
    from astrbot.core.star.star_handler import EventType, star_handlers_registry

    plugin.settings.feature("image")["require_at_in_group"] = True
    ignored = FakeEvent("other-bot", components=[At(qq="another-bot")], text="/生动图 cat")
    assert [reply async for reply in plugin.gif_command(ignored)] == []
    assert not ignored.is_stopped() and not upstream.requests
    assert not (await plugin.service.available_tools(ignored))["image"]
    assert all(row["used"] == row["held"] == 0 for row in (await plugin.service.quota(ignored))["image"])
    reference = data_dir / "reference.gif"
    reference.write_bytes(upstream.gif)
    event = FakeEvent(
        "command_gif",
        components=[At(qq="execution-bot"), Image.fromFileSystem(str(reference))],
        text="/生动图 将图片中的鞭子动起来 --帧数 2 --帧时长 30",
    )
    event.trace = SimpleNamespace(record=Mock())
    handler = copy(next(
        item for item in star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent)
        if item.handler_module_path == bridge.__name__ and item.handler_name == "gif_command"
    ))
    handler.handler = partial(plugin.gif_command)
    metadata = SimpleNamespace(
        name="openai_native", display_name="OpenAI 原生能力", plugin_id="openai_native",
    )
    previous = star_map.get(handler.handler_module_path)
    star_map[handler.handler_module_path] = metadata
    event.set_extra("activated_handlers", [handler])
    acknowledgements = []

    async def respond(event):
        result = event.get_result()
        if result and result.chain:
            acknowledgements.append(result.get_plain_text())
            event._has_send_oper = True
            event.clear_result()

    process = ProcessStage()
    process.ctx = SimpleNamespace(astrbot_config={"provider_settings": {"enable": True}})
    process.star_request_sub_stage = StarRequestSubStage()
    process.agent_sub_stage = SimpleNamespace(process=Mock(side_effect=AssertionError("Unexpected LLM call")))
    scheduler = PipelineScheduler.__new__(PipelineScheduler)
    scheduler.stages = [process, SimpleNamespace(process=respond)]
    try:
        await scheduler._process_stages(event)
    finally:
        if previous is None:
            star_map.pop(handler.handler_module_path, None)
        else:
            star_map[handler.handler_module_path] = previous
    assert event.is_stopped()
    assert len(acknowledgements) == 1 and acknowledgements[0].startswith("已接受动图任务，"), acknowledgements
    records = event.trace.record.call_args_list
    assert [call.args[0] for call in records] == ["handler_start", "handler_end"]
    assert records[-1].kwargs["status"] == "success"
    task_id = acknowledgements[0].split("，", 1)[1]
    await asyncio.wait_for(plugin.service.queue.join(), 10)
    task = await plugin.service.get_task(event, task_id)
    assert task["status"] == "succeeded" and task["reference_count"] == 1, task
    assert task["delivery_status"] == "sent" and task["held"] == 0, task
    assert len(event.delivered_files) == 1 and event.delivered_files[0][1] == upstream.gif
    assert reference.read_bytes() == upstream.gif
    request = upstream.requests[0]
    envelope = BytesParser(policy=default).parsebytes(
        b"Content-Type: " + request.headers["content-type"].encode("ascii") + b"\r\n\r\n" + request.content
    )
    image = next(part for part in envelope.iter_parts() if part.get_filename())
    assert image.get_content_type() == "image/png"
    with PillowImage.open(BytesIO(image.get_payload(decode=True))) as first_frame:
        assert first_frame.n_frames == 1 and first_frame.getpixel((0, 0)) == (0, 0, 255, 255)


async def check_persona_permissions(plugin, upstream):
    event = FakeEvent("persona")
    persona = plugin.context.persona_manager.personas_v3[0]
    persona["tools"] = []
    assert (await plugin.build_tools(event)).empty()  # Real PersonaManager resolver, custom-agent path.
    request_tools = await filtered_tools(plugin, event, ToolSet())
    assert request_tools.empty()
    with patch.object(
        plugin.context.persona_manager,
        "resolve_selected_persona",
        side_effect=AssertionError("Snapshot must retain the request's persona permissions"),
    ):
        assert (await plugin.build_tools(event)).empty()
    partial_event = FakeEvent("persona-search-only", text="请搜索 AstrBot executor")
    persona["tools"] = ["openai_web_search"]
    partial_tools = await plugin.build_tools(partial_event)
    assert [tool.name for tool in partial_tools] == ["openai_web_search"]
    assert [tool.name for tool in (await filtered_tools(plugin, partial_event, partial_tools))] == [
        "openai_web_search"
    ]
    assert not upstream.requests
    await sp.global_put("tool_permissions", {"_default": {"openai_web_search": "admin"}})
    denied = await execute_text(
        plugin, partial_event, "openai_web_search", tools=partial_tools, queries=["AstrBot executor"]
    )
    assert "Permission denied" in denied and "requires admin" in denied, denied
    assert not upstream.requests and not partial_event.sent
    assert all(
        row["used"] == 0 and row["held"] == 0 for row in (await plugin.service.quota(partial_event))["search"]
    )
    # Reuse the very same filtered guard: permissions must consult the current
    # event at call time instead of being bypassed or frozen during filtering.
    partial_event.role = "admin"
    await check_search(plugin, partial_event, upstream, tools=partial_tools)


async def check_chat_search(plugin, upstream):
    await sp.global_put("tool_permissions", {"_default": {"openai_web_search": "admin"}})
    for admin in (False, True):
        event = FakeEvent("chat-search-" + str(admin), admin=admin, text="搜索AstrBot executor")
        event.is_at_or_wake_command = True
        req = ProviderRequest(prompt=event.get_message_str(), func_tool=plugin.context.get_llm_tool_manager().get_full_tool_set())
        await plugin.on_llm_request(event, req)
        await plugin.on_llm_request(event, req)
        assert not req.func_tool.get_tool("openai_web_search")
        message = await req.assemble_context()
        assert message["role"] == "user"
        assert len(req.extra_user_content_parts) == 1
        assert ("Official documentation" if admin else "没有网页搜索权限") in message["content"][-1]["text"]
        assert len(upstream.requests) == int(admin)


async def check_lark(plugin, upstream, case):
    from astrbot.core.platform.sources.lark.lark_adapter import LarkPlatformAdapter
    from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent

    uploads, image_replies = [], []

    async def upload(request):
        assert request.request_body.image_type == "message"
        uploads.append(request.request_body.image.read())
        return SimpleNamespace(success=lambda: True, code=0, data=SimpleNamespace(image_key="img_result"))

    async def reply(request):
        assert request.message_id == message.message_id
        if request.request_body.msg_type == "image":
            image_replies.append(request)
            assert json.loads(request.request_body.content) == {"image_key": "img_result"}
            if case == "lark_rejected":
                return SimpleNamespace(success=lambda: False, code=230002, data=None, msg="PRIVATE_ERROR")
        return SimpleNamespace(success=lambda: True, code=0, data=SimpleNamespace(message_id="om_result"))

    client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        image=SimpleNamespace(acreate=AsyncMock(side_effect=upload)),
        message=SimpleNamespace(areply=AsyncMock(side_effect=reply), aget=AsyncMock()),
        message_resource=SimpleNamespace(aget=AsyncMock(return_value=SimpleNamespace(
            success=lambda: True, file=BytesIO(upstream.png),
        ))),
    )))
    message = FakeEvent(case).message_obj
    message.self_id = "ou_bot"
    message.message_id = "om_" + case
    message.sender = MessageMember("ou_user", "Feishu user")
    message.group_id = "" if case == "lark_private" else "oc_group"
    message.type = MessageType.FRIEND_MESSAGE if case == "lark_private" else MessageType.GROUP_MESSAGE
    message.session_id = message.group_id or "ou_user"
    message.message = [At(qq="ou_bot")]
    message.message_str = "请搜索 AstrBot executor" if case == "lark_search" else "画一个蓝色圆形"
    if case == "lark_generate":
        message.message_str = "/生图 蓝色圆形"
    elif case == "lark_gif":
        message.message_str = "/生动图 蓝色圆形 --帧数 2 --帧时长 30"
    event = LarkMessageEvent(message.message_str, message, PlatformMetadata("lark", "Feishu", "feishu-test"),
                             message.session_id, client)
    event.role = "member"
    plugin.service.diagnostics.enabled = True
    assert bridge.image_trigger_allowed(event, True)

    adapter = LarkPlatformAdapter.__new__(LarkPlatformAdapter)
    adapter.lark_api = client
    if case in {"lark_edit", "lark_history_edit"}:
        message.message.extend(await adapter._parse_message_components(
            message_id=message.message_id, message_type="image", content={"image_key": "img_reference"}, at_map={},
        ))
        await plugin.remember_images(event)
        if case == "lark_history_edit":
            message.message = [At(qq="ou_bot")]
            message.message_id = "om_history_followup"
    elif case == "lark_quoted_edit":
        parent = SimpleNamespace(
            message_id="om_parent", sender=SimpleNamespace(id="ou_other"), create_time="1700000000000",
            body=SimpleNamespace(content=json.dumps({"image_key": "img_reference"})), msg_type="image", mentions=[],
        )
        client.im.v1.message.aget.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[parent]))
        quoted, _ = await adapter._build_reply_from_parent_id("om_parent")
        message.message.append(quoted)
        assert quoted.id == "om_parent" and len(quoted.chain) == 1

    # Host sends still run for quota notices, using the same offline client.
    # Metrics are outside this execution contract and must not start HTTP work.
    with patch("astrbot.core.utils.metrics.Metric.upload", new=AsyncMock()):
        if case == "lark_search":
            event.sent = []
            await check_search(plugin, event, upstream)
            assert not uploads and not image_replies
            return
        if case in {"lark_generate", "lark_gif"}:
            command = plugin.gif_command if case == "lark_gif" else plugin.image_command
            replies = [item async for item in command(event)]
            assert replies and "任务" in replies[0].get_plain_text()
            task_id = (await plugin.service.list_image_tasks(event))[0]["task_id"]
        else:
            arguments = {"prompt": "蓝色圆形", "output_format": "png",
                         "action": "edit" if "edit" in case else "generate"}
            submitted = json.loads(await execute_text(plugin, event, "openai_image", **arguments))
            assert "error" not in submitted, submitted
            task_id = submitted["task_id"]
        await asyncio.wait_for(plugin.service.queue.join(), 10)
    task = await plugin.service.get_task(event, task_id)
    assert task["status"] == "succeeded" and task["generated"] == 1 and task["held"] == 0, task
    assert task["delivery_status"] == ("unknown" if case == "lark_rejected" else "sent"), task
    expected = upstream.gif if case == "lark_gif" else upstream.png
    assert uploads == [expected] and len(image_replies) == 1
    artifact = (await plugin.service.get_results(event, task_id))[0]
    assert Path(artifact.path).read_bytes() == expected
    assert all(row["used"] == 1 and row["held"] == 0 for row in (await plugin.service.quota(event))["image"])
    assert task_id in await plugin._task_command(event, task_id)
    for sender, group in (("ou_other", "oc_group"), ("ou_user", "oc_other_group")):
        other_message = copy(message)
        other_message.sender = MessageMember(sender, "Other scope")
        other_message.group_id = other_message.session_id = group
        other_message.message = [At(qq="ou_bot")]
        other = LarkMessageEvent(other_message.message_str, other_message, event.platform_meta, group, client)
        other.role = "member"
        try:
            await plugin.service.get_task(other, task_id)
        except bridge.NativeError as exc:
            assert exc.category == "not_found"
        else:
            raise AssertionError("A Feishu task leaked across users or conversations")
        if case == "lark_history_edit":
            try:
                await plugin.service.assets.prepare(other, actor_from_event(other), bridge.ImageRequest("改图", action="edit"))
            except bridge.NativeError as exc:
                assert exc.category == "invalid_reference"
            else:
                raise AssertionError("A Feishu reference leaked across users or conversations")
    if "edit" in case:
        request = upstream.requests[0]
        parts = BytesParser(policy=default).parsebytes(
            ("Content-Type: " + request.headers["content-type"] + "\r\n\r\n").encode() + request.content
        )
        references = [part.get_payload(decode=True) for part in parts.iter_parts()
                      if part.get_param("name", header="content-disposition") == "image[]"]
        assert references == [upstream.png]
        client.im.v1.message_resource.aget.assert_awaited_once()
        assert client.im.v1.message_resource.aget.await_args.args[0].file_key == "img_reference"
    assert "PRIVATE_ERROR" not in json.dumps(plugin.service.diagnostics.snapshot())


async def check_qq_official(plugin, upstream, case, data_dir):
    import botpy.message
    from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import QQOfficialMessageEvent

    private = case == "qq_private"
    api = SimpleNamespace(
        _http=SimpleNamespace(request=AsyncMock(return_value={"id": "qq_sent", "file_uuid": "upload", "file_info": "media", "ttl": 60})),
        post_group_message=AsyncMock(return_value={"id": "qq_sent"}),
        post_c2c_message=AsyncMock(return_value={"id": "qq_sent"}),
    )
    message = FakeEvent(case).message_obj
    user, group = "B" * 32, "A" * 32
    message.self_id = "unknown_selfid" if private else "qq_official"
    message.group_id = "" if private else group
    message.session_id = message.group_id or user
    message.type = MessageType.FRIEND_MESSAGE if private else MessageType.GROUP_MESSAGE
    message.sender = MessageMember(user, "QQ official user")
    message.message = [At(qq=message.self_id)]
    message.message_str = "请搜索 AstrBot executor" if case == "qq_search" else "生成蓝色圆形"
    source_data = {"id": message.message_id, "content": message.message_str, "group_openid": group,
                   "author": {"user_openid": user, "member_openid": user}}
    source_type = botpy.message.C2CMessage if private else botpy.message.GroupMessage
    message.raw_message = source_type(api, "synthetic", source_data)
    event = QQOfficialMessageEvent(message.message_str, message,
        PlatformMetadata("qq_official", "QQ Official", "qq-test"), message.session_id, SimpleNamespace(api=api))
    event.role = "member"
    assert bridge.image_trigger_allowed(event, True)
    if case == "qq_edit":
        reference = data_dir / "qq-reference.png"
        reference.write_bytes(upstream.png)
        message.message.append(Image.fromFileSystem(str(reference)))
        await plugin.remember_images(event)
    if case == "qq_rejected":
        api.post_group_message.side_effect = RuntimeError("synthetic delivery failure")
    with patch("astrbot.core.utils.metrics.Metric.upload", new=AsyncMock()):
        if case == "qq_search":
            event.sent = []
            await check_search(plugin, event, upstream)
            api._http.request.assert_not_awaited()
            return
        submitted = json.loads(await execute_text(plugin, event, "openai_image", prompt="蓝色圆形",
            action="edit" if case == "qq_edit" else "generate", output_format="gif" if case == "qq_gif" else "png"))
        assert "error" not in submitted, submitted
        await asyncio.wait_for(plugin.service.queue.join(), 10)
    task = await plugin.service.get_task(event, submitted["task_id"])
    assert task["status"] == "succeeded" and task["generated"] == 1 and task["held"] == 0, task
    assert task["delivery_status"] == ("unknown" if case == "qq_rejected" else "sent"), task
    http_payloads = [call.kwargs.get("json", {}) for call in api._http.request.await_args_list]
    uploads = [payload for payload in http_payloads if "file_data" in payload]
    assert len(uploads) == 1
    upload = uploads[0]
    expected = upstream.gif if case == "qq_gif" else upstream.png
    assert base64.b64decode(upload["file_data"]) == expected
    assert upload["openid" if private else "group_openid"] == (user if private else group)
    deliveries = http_payloads if private else [call.kwargs for call in api.post_group_message.await_args_list]
    delivered = [payload for payload in deliveries if payload.get("media")]
    assert len(delivered) == 1 and delivered[0]["msg_id"] == message.message_id
    artifact = (await plugin.service.get_results(event, submitted["task_id"]))[0]
    assert Path(artifact.path).read_bytes() == expected


async def run(case, data_dir):
    upstream_case = {
        "lark_generate": "generate", "lark_private": "generate", "lark_rejected": "generate",
        "lark_edit": "edit", "lark_quoted_edit": "edit", "lark_history_edit": "edit",
        "lark_gif": "gif", "lark_search": "search",
        "qq_generate": "generate", "qq_private": "generate", "qq_rejected": "generate",
        "qq_edit": "edit", "qq_gif": "gif", "qq_search": "search",
    }.get(case, case)
    upstream = Upstream(upstream_case)
    settings = bridge.Settings(
        {
            "limits": {"min_interval_seconds": 0},
            "image": {"model": "image-model", "formats": ["png", "gif"]},
            "gif": {"enabled": True},
        }
    )
    plugin = bridge.OpenAINativePlugin.__new__(bridge.OpenAINativePlugin)
    plugin.settings = settings
    manager = FunctionToolManager()
    context = Context.__new__(Context)
    context.provider_manager = SimpleNamespace(llm_tools=manager)
    # Each pinned source reads its own runner configuration schema.
    config = {
        "agent_runner": {"runner_type": "local", "config": {"persona": {"persona_id": "executor"}}},
        "agent": {"runtime": "astrbot", "config": {"persona": {"persona_id": "executor"}}},
    }
    context.astrbot_config_mgr = SimpleNamespace(default_conf=config, get_conf=lambda umo: config)
    context.persona_manager = PersonaManager(db_helper, context.astrbot_config_mgr)
    context.persona_manager.personas_v3 = [
        {**deepcopy(DEFAULT_PERSONALITY), "name": "executor", "tools": None}
    ]
    context.conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value=None), get_conversation=AsyncMock()
    )
    plugin.context = context
    plugin.service = bridge.NativeService(
        context,
        settings,
        data_dir / "service",
        transport=httpx.MockTransport(upstream),
        delivery=plugin._deliver,
    )
    # Match StarManager's binding of registered decorator handlers, then obtain
    # guards from the real FunctionToolManager rather than constructing doubles.
    for name in sorted(bridge.TOOL_NAMES):
        registered = llm_tools.get_func(name)
        assert registered is not None and registered.handler is not None, name
        tool = copy(registered)
        tool.handler = partial(registered.handler, plugin)
        manager.func_list.append(tool)
    connection = Connection(
        "provider-A",
        "https://upstream.example.test/v1",
        "execution-test-key",
        model="image-model",
        protocol="images",
        service_type="openai",
        fingerprint="executor-A",
    )
    previous_permissions = None
    permissions_saved = False
    try:
        await db_helper.initialize()
        previous_permissions = await sp.global_get("tool_permissions")
        permissions_saved = True
        await sp.global_put("tool_permissions", {"_default": {name: "member" for name in bridge.TOOL_NAMES}})
        await plugin.service.initialize()
        plugin.service.resolver.resolve = AsyncMock(
            side_effect=lambda event, feature: (
                replace(connection, model="search-model", protocol="responses")
                if feature == "search"
                else connection
            )
        )
        if case.startswith("lark_"):
            await check_lark(plugin, upstream, case)
        elif case.startswith("qq_"):
            await check_qq_official(plugin, upstream, case, data_dir)
        elif case == "command_gif":
            await check_gif_command(plugin, upstream, data_dir)
        elif case == "persona_permissions":
            await check_persona_permissions(plugin, upstream)
        elif case == "chat_search":
            await check_chat_search(plugin, upstream)
        elif case == "search":
            await check_search(plugin, FakeEvent(case, text="请搜索 AstrBot executor"), upstream)
        else:
            await check_image(plugin, FakeEvent(case), upstream, data_dir, case)
        assert len(upstream.requests) == 1, [
            (request.method, request.url.path) for request in upstream.requests
        ]
        assert all(request.method == "POST" for request in upstream.requests)
        context.conversation_manager.get_conversation.assert_not_called()
    finally:
        await plugin.service.close()
        if permissions_saved:
            if previous_permissions is None:
                await sp.global_remove("tool_permissions")
            else:
                await sp.global_put("tool_permissions", previous_permissions)
        await sp.close()
        await db_helper.engine.dispose()
    print("REAL_EXECUTION_OK " + json.dumps({"case": case, "posts": len(upstream.requests)}))


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1], Path(sys.argv[2]).resolve()))
