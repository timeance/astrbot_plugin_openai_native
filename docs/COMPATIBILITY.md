# 兼容范围与源码依据

协议研究基线为 2026-11-09，AstrBot 接口于 2026-12-08 补充核对。以下区分源码依据与模拟上游的框架验证。插件不依赖参考生图插件，不复制其 AGPL 代码。

| 项目 | 核验基线 | 结论 |
| --- | --- | --- |
| AstrBot | v4.29.4，`61335414433db721b3f7ecc93f90deafe0a59d78` | 公开 Provider 查询、标准 llm_tool、on_llm_request、ToolSet 和插件数据目录可用 |
| AstrBot | v4.30.3，`4942cf36c7f00f369486e58caff35780250d9b9f` | 适配会话级人设配置、执行结束诊断、Responses 参数和宿主主题变量 |
| Angel Heart | `562c8904e0fba7289880e52bab8c3a765e0e5778` | 群聊决策后进入标准主 Agent；请求钩子不清空工具 |
| NewAPI | main `bd6bb53019fb7e21804b31ab7365c9b2097f4b6c`，rc.49 | Alpha 渠道受限；直接 Codex 渠道 Images 转换不支持 |
| Sub2API | main `ee58c0013c76ccd3f36439881bc848d342ec1c9d`，v0.2.20 | 账号类型影响 Alpha/Responses/Images；2.6 路径保留帧参数 |

真实框架检查分别固定最低支持版本 v4.29.4 和 v4.30.3，运行结果见[验收与开发](VALIDATION.md)。

## 人格与工具权限

`build_tools(event)` 优先沿用标准请求钩子保存的工具快照。自定义 Agent 在请求钩子之前调用时，通过宿主解析当前人格，再按人格的工具白名单筛选，保留 AstrBot 的权限包装。

- 4.29.4 的 `resolve_selected_persona` 接受会话人格和供应商设置，返回四元组。插件读取已有会话的人格，不创建会话。
- 4.30.3 的同一方法仅接受 `umo`、`platform_name`，从生效的会话配置解析人格，返回三元组。插件直接使用该结果。

两版均使用返回值中的 persona。工具白名单为空时不提供工具，未限定白名单时再按插件能力筛选。结束钩子没有提供原因或原因为空时，诊断记为 `unknown`，控制台显示“未知”。能力检测中的 `unknown` 仍显示“尚未实测”。

## AstrBot 4.30 升级

- Responses 请求将 `reasoning_effort` 转为 `reasoning.effort`，将旧的 `max_tokens` 转为 `max_output_tokens`。同一配置同时填写新旧字段时，新字段优先；插件功能配置优先于继承的供应商配置。
- 搜索资料以 `_no_save` 标记排除在后续模型上下文之外。AstrBot 4.30 的会话存储仍可能保存其原文，相关内容的保留应结合宿主会话设置管理。插件诊断日志仅记录阶段摘要。

## AstrBot 接入

- `astrbot/api/event/filter/__init__.py` 导出 `llm_tool`、`command`、`on_llm_request`。
- `astrbot/core/star/register/star_handler.py` 解析工具 docstring 的 `Args` 类型，包括 `array[string]`；不能只写 Python 注解。
- `astrbot/core/agent/tool.py` 的 ToolSet 保存工具列表。请求钩子只浅复制集合及目标工具，再深复制参数，保留权限包装的调用逻辑。
- `astrbot/core/platform/astr_message_event.py` 的 `is_admin()` 等价于 `role == "admin"`；`get_platform_id()` 是实例 ID，`get_sender_id()` 才是用户 ID。
- `dashboard/src/components/shared/ConfigItemRenderer.vue` 支持 `_special=select_provider` 和 `type=dict`（ObjectEditor）；分组使用 `type=object`、`items`。

永久源码链接：

- https://github.com/AstrBotDevs/AstrBot/blob/61335414433db721b3f7ecc93f90deafe0a59d78/astrbot/core/star/register/star_handler.py
- https://github.com/AstrBotDevs/AstrBot/blob/61335414433db721b3f7ecc93f90deafe0a59d78/astrbot/core/provider/func_tool_manager.py
- https://github.com/AstrBotDevs/AstrBot/blob/61335414433db721b3f7ecc93f90deafe0a59d78/dashboard/src/components/shared/ConfigItemRenderer.vue

## 引用消息

OneBot 适配器通常按回复 ID 获取消息，并构造含 `chain=abm_reply.message` 的 Reply；失败时可能保留空链。`astrbot.core.utils.quoted_message.extract_quoted_message_images(event, reply_component)` 提供按引用 ID 补取和图片解析入口，其返回的临时素材必须在事件结束前复制。

只读取用户明确引用的消息，不扫描群共享历史。平台无法返回原引用图片时，应报缺少参考图或请用户重新发送，不能拿其他成员最近图片代替。

- https://github.com/AstrBotDevs/AstrBot/blob/61335414433db721b3f7ecc93f90deafe0a59d78/astrbot/core/platform/sources/aiocqhttp/aiocqhttp_platform_adapter.py
- https://github.com/AstrBotDevs/AstrBot/blob/61335414433db721b3f7ecc93f90deafe0a59d78/astrbot/core/utils/quoted_message/extractor.py

## 飞书图片收发

两版固定宿主的 `lark` 适配器均通过 `LarkMessageEvent.bot` 提供已认证的飞书 SDK 客户端。插件复用该客户端上传原文件，再回复源消息，分别要求上传成功且包含 `image_key`、发送成功且包含 `message_id`。成功后沿用 `AstrMessageEvent.send` 的跟踪、统计与发送标记。

宿主的标准图片发送实现会在部分上传失败时跳过图片，回复失败时也可能正常返回。插件因此单独核对飞书回执，异常时让已有任务机制记录 `delivery_status=unknown`。多图任务仅部分送达时也保留该状态与全部本地文件。

附图与引用图继续通过宿主消息组件读取。近期参考图按平台实例、机器人、用户和会话隔离。两版宿主声明的最低 SDK 依赖均为 `lark-oapi>=1.4.15`，本地使用 1.4.15 验证，CI 安装符合宿主约束的 SDK 运行回归。飞书 SDK 随宿主适配器提供。

- [4.29.4 飞书发送实现](https://github.com/AstrBotDevs/AstrBot/blob/61335414433db721b3f7ecc93f90deafe0a59d78/astrbot/core/platform/sources/lark/lark_event.py)
- [4.30.3 飞书发送实现](https://github.com/AstrBotDevs/AstrBot/blob/4942cf36c7f00f369486e58caff35780250d9b9f/astrbot/core/platform/sources/lark/lark_event.py)
- [4.30.3 飞书图片与引用消息解析](https://github.com/AstrBotDevs/AstrBot/blob/4942cf36c7f00f369486e58caff35780250d9b9f/astrbot/core/platform/sources/lark/lark_adapter.py)

## OpenAI 与网关

- Responses hosted search 读取搜索调用和 URL 引用；Alpha 使用其独立 commands 请求结构，`response_length` 位于 `commands` 中。其结构依据 openai/codex 提交 `e54a5713caf331f42a6eef0166186df5f7563c29` 的 `codex-rs/codex-api/src/search.rs`。
- Responses 生图的宿主模型与图片工具模型分开配置，不能假定 Images 模型在 Responses 同样可用。
- Images 与 Responses 均有原生 GIF 参数。Responses 的 `output_format`、`frame_count` 与 `frame_duration_ms` 位于 `image_generation` 工具配置中。插件统一使用 20–2000ms，账号仍需原生 GIF 权限。
- 入口服务识别不等于模型、渠道和账号能力检测。泛化的 400/403/500 不足以确定故障层级。

官方文档：

- https://developers.openai.com/api/docs/guides/tools-web-search
- https://developers.openai.com/api/docs/guides/image-generation
- https://developers.openai.com/api/docs/guides/tools-image-generation

源码依据：

- https://github.com/QuantumNous/new-api/blob/bd6bb53019fb7e21804b31ab7365c9b2097f4b6c/relay/alpha_search_handler.go
- https://github.com/QuantumNous/new-api/blob/bd6bb53019fb7e21804b31ab7365c9b2097f4b6c/relay/channel/codex/adaptor.go
- https://github.com/Wei-Shaw/sub2api/blob/ee58c0013c76ccd3f36439881bc848d342ec1c9d/backend/internal/service/openai_alpha_search.go
- https://github.com/Wei-Shaw/sub2api/blob/ee58c0013c76ccd3f36439881bc848d342ec1c9d/backend/internal/service/openai_images_direct.go
