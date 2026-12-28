# Changelog

## [v2.12.9] - 2026-12-28

### 修复

- 修复旧版 AstrBot 非流式展示时，交付状态不明仍可能切换备用模型的问题。
- 防止 SSE 解压失败、托管工具启动后遭内容过滤或图片续问返回空结果时重复提交请求。
- 账号自动轮换期间，若路由超时打断 WebSocket 发送，停止重发。

### Fixes

- Prevent fallback after uncertain delivery in non-streaming mode on older AstrBot versions.
- Prevent replay on SSE decompression errors and on filtered or empty image follow-up responses after hosted tool activity.
- Stop replay when the account routing deadline interrupts a WebSocket send.

## [v2.12.8] - 2026-12-28

### 优化与修复

- 按账号缓存模型档位能力 15 分钟，重启后可复用。服务端明确拒绝档位时清除缓存。
- 同一来源的多个模型合并预加载，按来源和代理隔离进行中的目录请求与失败退避。

### Improvements and fixes

- Cache model tier capabilities per account for 15 minutes across restarts. Invalidate the cache on explicit tier rejection.
- Coalesce provider preloads and isolate pending catalog requests and failure cooldowns by source and proxy.

## [v2.12.7] - 2026-12-28

### 优化与修复

- 在支持回退桥接的 AstrBot 中，非流式展示遇到投递结果未知的中断时，阻止备用模型重复生成。覆盖等待响应头时的路由超时和损坏的 SSE 帧。
- 额度耗尽时优先读取响应中的重置时间，自动轮换时在后台补查用量。提前加载已启用加速档位的模型目录，标准档位不预取。

### Improvements and fixes

- Prevent fallback replay after uncertain delivery in non-streaming mode on compatible AstrBot runners. Handle routing deadlines during SSE dispatch and corrupt event frames.
- Use quota reset hints and move missing usage lookups off the automatic failover path. Preload account capabilities for active fast-tier models only.

## [v2.12.6] - 2026-12-28

### 优化与修复

- 默认 HTTP SSE 在确认业务请求未写入、TCP 或 TLS 建连失败时，在原预算内最多快速重试两次，分别等待 250 毫秒和 1 秒。写入或读取时断线且结果不明时停止重放。
- 基准测试记录 HTTP/1.1 连接年龄、上次请求体写完的相对时间、距写完的时长和响应结束后的空闲时长。

### Improvements and fixes

- Default HTTP SSE retries confirmed pre-send dial or handshake failures after 250 ms and 1 s within the original attempt budget. Ambiguous write and read failures stop replay.
- Benchmarks report HTTP/1.1 connection age, the previous body write offset, time since that write and idle duration since response release.

## [v2.12.5] - 2026-12-28

### 优化与修复

- 默认 HTTP SSE 请求跳过 WebSocket 代理解析和连接池初始化。每份不可变凭证快照复用登录摘要，继续校验登录变化、代理和连接归属。
- WebSocket 预热基准与真实请求共用路由逻辑，并核验首个请求是否命中预热连接。
- HTTP/1.1 基准记录连接空闲时长、回池状态和淘汰原因。保留现有连接复用与增量解码。

### Improvements and fixes

- Skip WebSocket proxy resolution and pool setup on the default HTTP SSE path. Reuse the login digest within each immutable snapshot while retaining credential, proxy and ownership checks.
- Use the same route for WebSocket prewarming and dispatch. Verify that the first request uses the prewarmed connection.
- Record HTTP/1.1 idle durations, pool returns and retirement reasons in benchmarks. Keep connection reuse and incremental decoding enabled.

## [v2.12.4] - 2026-12-28

### 优化与修复

- 默认继续使用 HTTP SSE 和增量解码。同账号的模型目录查询和推理可复用连接，减少长流式响应的重复拼接，并按会话缓存图片缩放结果。
- 修复仅刷新令牌变化、热重载和跨线程回收时的连接清理。登录标记只保留摘要，移除账号时清除相关状态。
- WebSocket 续传遇到超长工具调用 ID 或无法无损匹配的参数时回退到完整历史。改进代理信息脱敏、流式错误处理和基准计时。

### Improvements and fixes

- Keep HTTP SSE and incremental decoding as defaults. Reuse connections for model discovery and inference within an account, reduce repeated stream concatenation and cache resized images per session.
- Retire stale connections on refresh-token rotation and hot reload. Schedule cleanup on the owning event loop and clear login fingerprints when accounts are removed.
- Fall back to full history for oversized tool call IDs or lossy argument matches in WebSocket continuations. Improve proxy redaction, stream error handling and benchmark timing.

## [v2.12.3] - 2026-12-27

### 优化与修复

- 同一账号来源的多个 Provider 可以复用空闲 HTTP 连接，切换模型时有机会省去一次代理建连和 TLS 握手。每个 Provider 各自维护 Cookie 和请求头。默认仍为 HTTP/1.1 SSE，保留逐事件增量解码。
- 凭证或代理变化时更换连接池。停用账号、移除 Provider 或卸载插件时停止发放相关连接，正在读取的响应可以正常结束。
- 修正基准测试将代理 CONNECT 误认为业务请求已经发送的问题。分别记录每次尝试的代理握手、隧道应答、目标握手、请求体写入和失败阶段。

### Improvements and fixes

- Let providers on the same account source reuse idle HTTP connections across model switches. Each provider keeps its own cookies and headers. HTTP/1.1 SSE and incremental event decoding remain the defaults.
- Rotate connections when credentials or proxy settings change. Stop issuing affected leases when an account is disabled, a provider is removed or the plugin unloads. Let active responses finish.
- Fix benchmark traces that counted proxy CONNECT as a completed POST. Track proxy TLS, CONNECT responses, origin TLS, request writes and failures for each attempt.

## [v2.12.2] - 2026-12-27

### 优化与修复

- 失败响应里已有上游工具调用记录时，阻止同账号重试、换号重发和协议回退。额度耗尽仍会冷却，尚未交付的本地函数参数仍可恢复。
- 修复 SDK 读尾或关流报错时可能吞掉调用方取消的问题。内部读尾超时仍保留完整回答。
- HTTP/1.x 对端明确要求关闭时，终态后直接释放连接。默认仍为 HTTP/1.1 SSE，保留可复用连接的限时读尾和逐事件 JSON 解码。
- 统一基准测试中类型化事件与 JSON 事件的读尾策略。新增响应创建、首个输出项、推理、工具、正文回调和 HTTP 收尾分阶段计时。

### Improvements and fixes

- Prevent retry, account failover and transport fallback when a failure snapshot shows hosted tool activity. Keep quota cooldown and recovery for undelivered local function arguments.
- Preserve caller cancellation even when the SDK reports a close error during teardown. An internal drain timeout still preserves a completed answer.
- Close immediately after completion when an HTTP/1.x peer requests closure. Keep HTTP/1.1 SSE as the default with bounded drains for reusable connections and incremental JSON decoding.
- Align the typed and JSON benchmark controls through HTTP EOF. Record response creation, first output item, reasoning, tools, text delivery and teardown separately.

## [v2.12.1] - 2026-12-27

### 优化与修复

- 默认仍使用 HTTP/1.1 SSE。正常完成后，即使收到 `[DONE]` 尾帧也会在原有的 100 毫秒上限内读完响应，方便后续请求复用连接。
- 普通函数的参数还未交付时，明确的临时错误和额度耗尽仍按原有规则重试或切换账号。参数已交给观察者或上游工具已启动时不重放，耗尽的账号仍会进入冷却。
- 工具已开始但正文尚未输出时，流式请求会发送中断提示并保留错误终态，防止 AstrBot 再调用备用模型。
- 复用 WebSocket 时，拒绝无法归属到本轮的响应 ID，避免迟到的错误帧引发误重试或误换号。仅带错误码的明确服务故障与 SSE 使用相同的重试预算。
- 按账号来源临时记住 WebSocket 消息大小上限。自动模式下，超限请求走 HTTP，较小请求仍可复用 WebSocket。更换凭证或配置的代理后清除限制。

### Improvements and fixes

- HTTP/1.1 SSE remains the default. After completion, drain the response within the existing 100 ms deadline even when the server sends a `[DONE]` marker, keeping the connection reusable.
- Restore retry and account failover on explicit errors before local function arguments reach a consumer. After preview delivery or hosted tool activity, record quota exhaustion without replaying the request.
- Report an interruption before the first text delta as a streaming error and a terminal failure when a tool has already started. This prevents AstrBot from trying a fallback model in streaming mode.
- Reject unbound response IDs on reused WebSockets before handling errors. Recognized service error codes without a status follow the same retry budget as SSE.
- Remember WebSocket message size limits temporarily per account source. Automatic mode sends oversized requests over HTTP and keeps small requests eligible for WebSocket reuse. Changing credentials or the configured proxy clears the limit.

## [v2.12.0] - 2026-12-27

### 新增

- 增加 `http_sse`、`auto` 和 `websocket` 三种聊天上游传输模式。已有配置继续使用 HTTP/1.1 SSE。自动模式在安全条件下可回退 HTTP。
- 支持按账号、会话和模型隔离的 WebSocket 连接复用。并发生成各用独立连接。可选的增量上下文仅在完整历史匹配时启用，默认关闭。

### 优化与修复

- 在终态后限时读完 SSE 尾部，让 HTTP 连接可以再次使用。凭证轮换时保留正在使用的旧租约，避免并发替换造成连接泄漏。
- 关闭 SSE 连接时发生的网络错误不再覆盖完整回答、原始异常或主动取消。
- SSE 继续使用 OpenAI SDK 处理流式分帧和错误。直接读取中间事件的 JSON 字段，减少密集正文和工具参数的解析开销。完整终态保留 SDK 响应对象，从分段事件重建结果时也保留嵌套的 SDK 类型。
- 两种协议共用原有推理、正文、工具参数预览与用量统计。已推送工具参数或开始原生工具后遇到中断时避免重复生成。
- 内置 Codex 客户端版本更新至 `0.180.0`。模型与推理强度设置保持不变。

### Added

- Added `http_sse`, `auto` and `websocket` for upstream chat. Existing configurations keep HTTP/1.1 SSE. Automatic mode can fall back to HTTP when safe.
- Reuse WebSockets within an account, session and model. Concurrent generations use independent sockets. Optional incremental input requires matching history and defaults to off.

### Improved and fixed

- Bound the final SSE drain so the HTTP pool can reuse connections. Keep active leases valid during credential rotation and avoid leaking clients during concurrent replacements.
- Preserve completed answers, original errors and cancellation if closing an SSE connection raises a network error.
- Read intermediate SSE events as JSON with the OpenAI SDK to reduce the cost of processing bursts of text or tool arguments. Preserve SDK framing, error handling, the final response object and nested SDK types in responses reconstructed from streamed items.
- Preserve reasoning, text, argument previews and usage accounting across transports. Avoid replay after tool argument delivery or hosted tool activity.
- Updated the built-in Codex client version to `0.180.0`. Existing model and reasoning settings are unchanged.

## [v2.11.0] - 2026-12-22

### 新增

- 支持插件通过 `with_tool_argument_observer` 在当前请求中订阅指定工具的流式参数。回调只接收本次调用的标识和未校验的 JSON 片段。重试、并行调用和其他提供商相互隔离。
- 已排队的预览可在参数接收期间运行。预览异常不会触发模型重试。工具最终参数、权限检查和实际执行仍由 AstrBot 处理。

### 优化

- 对 GPT-6.2 及更高版本，将系统提示词放在 `input` 的首条 `developer` 消息中，让多轮对话和工具调用更容易复用提示词缓存。其他模型沿用原有请求格式。

### Added

- Let plugins use `with_tool_argument_observer` to observe one active tool on a request-local tool set. A callback receives an opaque call identity and untrusted JSON fragments. Retries, concurrent calls and providers are isolated.
- Allow queued previews to run during argument delivery. A failed observer cannot trigger a model retry. AstrBot retains the final arguments, permission checks and tool execution.

### Improved

- For GPT-6.2 and later, send system instructions as the first `developer` message in `input` to improve prompt cache reuse across turns and tool calls. Other models keep their existing request format.

## [v2.10.1] - 2026-12-21

### 修复

- 适配 AstrBot 新增的 `replay_origin` 参数，恢复订阅模型的普通对话、工具调用和流式回复。旧版 AstrBot 仍可使用原有接口。
- 按本次请求实际使用的模型标记推理状态，包括会话指定的模型和请求体覆盖的模型。切换模型或提供商后，由 AstrBot 按来源隔离加密推理记录。

### Fixed

- Support AstrBot's new `replay_origin` argument in subscription chats, tool calls and streaming responses. Keep the existing interface on older AstrBot versions.
- Scope reasoning state to the model used for each request, including session and request-body overrides. AstrBot can now filter encrypted reasoning when the provider or model changes.

## [v2.10.0] - 2026-12-15

### 新增

- 支持 GPT-6.3 Astra 原生音频输入，按 Codex 模型目录和 AstrBot 的音频设置启用。
- 在 AstrBot 原生 Agent 中增加按需视频读取工具。模型可查看当前或引用视频的元数据，按时间段采样画面和音轨。需要 FFmpeg 和 ffprobe。

### 修复

- 仅处理当前请求保留的音视频附件。文件形式的音频只发送给支持音频的 Codex 模型，不写入共享历史或传给其他备用供应商。
- 按需读取视频时复用 AstrBot 已解析的本地文件，避免重复下载导致一次性链接失效。

### Added

- Send native audio to GPT-6.3 Astra when both the model catalog and AstrBot audio settings allow it.
- Let the native AstrBot agent inspect metadata, frames and audio from selected time ranges of attached or quoted videos using FFmpeg and ffprobe.

### Fixed

- Respect attachment filtering in the current request. Send audio files only to audio-capable Codex models and keep them out of shared history and other providers' fallback requests.
- Reuse the video file resolved by AstrBot so viewing it does not download a single-use link twice.

## [v2.9.1] - 2026-12-12

### 修复

- 将内置 Codex 客户端版本提升至 `0.177.1`，让有权限的账号在没有本地 Codex 缓存、尚未获取 npm 版本时也能拉取 GPT-6.3 Astra。WebUI 的备用模型列表同步加入 GPT-6 系列。
- `/effort` 的帮助和错误提示只列出插件可设置的思考强度，不再将 `persistent` 列为可选档位。
- 与其他同样包装 `ProviderConfigService` 的插件共存时，单独卸载本插件不再残留旧回调。即使本插件的包装已位于调用链内部，卸载后也只做转发，不再执行来源写入保护、模型 schema 装饰与模型保存回调；重载后只执行一份当前回调，不会重复加锁或死锁。
- 重载时只解包本插件自己的包装，不会绕过用普通 `@wraps` 包装并继承了本插件标记的其他插件。

### Fixed

- Raise the built-in Codex client version to `0.177.1` so eligible accounts can discover GPT-6.3 Astra without a local Codex cache or an npm lookup. Add GPT-6 models to the WebUI fallback list.
- Show only selectable reasoning levels in `/effort` help and error messages. The command no longer lists `persistent` as an option.
- Uninstalling this plugin no longer leaves stale callbacks when another plugin wraps the same `ProviderConfigService` methods. A wrapper that stays inside the call chain only forwards calls, so source write protection, model schema decoration and model save callbacks stop running, and a reload runs exactly one current callback without double locking or deadlocking.
- A reload now unwraps only this plugin's own wrapper, so a plugin that wraps the same hooks with a plain `@wraps` and inherits the marker is no longer bypassed.

## [v2.9.0] - 2026-12-03

### 新增

- 在 **Plugin Views → providers** 的账号设置中新增 **响应速度** 选项（**标准** / **Fast** / **Ultrafast**），按账号保存并作用于 Codex 对话请求（可能增加额度消耗）。模型不支持高档位时按 `Ultrafast → Fast → 标准` 自动适配，目录未知时保留所选档位；自动回退切换账号后按新账号配置重新适配。账号设置会覆盖旧模型自定义请求体中的 `service_tier`（不影响 `reasoning.effort` 与 `/effort`）；上游明确拒绝实际发送的档位时直接报错，不降档重试或切号。
- 开启原生网络搜索后，可查找已有图片并打开原图及来源页，也可为单次搜索指定允许域名、排除域名和最近天数。

### 修复

- 纯搜图由 AstrBot 发送原图与来源页。若还要求介绍照片，机器人会把链接和基于图注的说明合并在同一条回复中。
- 搜索过程中追加新问题时，可以继续搜索。中文冒号后的裸网址与相邻引用指向同一页时只展示一次。
- 限定搜索保留指定的完整域名，搜索后仍可调用网页提取等独立工具。支持行内链接的 Bot 平台会省去来源区中与正文重复的网址。
- 普通网页搜索、已有图片和限定范围的搜索由模型在首轮选择，支持更多自然语言表达。
- 限定最近天数时，只展示上游发布时间能确认在范围内的结果。只有抓取时间的页面不会被列为近期更新。
- 仅要求画图或改图时，图片送达后遇到空正文会正常结束。若还要求解释构图或改动，机器人会继续给出文字回复。

### Added

- Add a per-account **Response speed** setting (**Standard** / **Fast** / **Ultrafast**) in account settings under **Plugin Views → providers** (faster tiers may increase quota usage). Requests automatically step down (`Ultrafast → Fast → Standard`) when a model does not list a higher tier, keep the selected tier when catalog capability is unknown, and recalculate per account on automatic fallback. Account settings override any legacy `service_tier` in model custom request bodies while preserving `reasoning.effort` and `/effort`; explicit upstream tier rejections fail without downgrading or switching accounts.
- Native web search can find existing images with links to originals and source pages. Each search can include or exclude domains and limit results to the last N days.

### Fixed

- Send links-only image search results through AstrBot. When the user also requests descriptions, include the original-image and source-page links alongside the caption-based descriptions in a single reply.
- Allow a new search when the user adds a follow-up during a lookup. Collapse a bare URL after a Chinese colon when the adjacent citation links to the same page.
- Preserve the requested hostname in scoped searches and keep tools such as page extraction available afterward. On bot platforms with inline links, omit source URLs already visible in the answer.
- Let the model choose native web search or image and scoped search on the first request across differently phrased prompts.
- For searches limited to the last N days, only include results whose reported publication age fits the window. A recent crawl alone no longer qualifies a page.
- Finish image-only generation and editing requests when the picture has been delivered and the model returns no text. Continue the reply when the user also asks for an explanation.

## [v2.8.0] - 2026-11-28

### 新增

- 支持使用本轮聊天的订阅账号编辑同一条消息中的一张参考图。ChatUI 也可直接继续编辑同一会话中机器人最近发的图片，中间的文字回复会被跳过，本条消息的附件优先。只询问图片内容时仍以文字回答。
- Providers 页面可直接切换 GPT Image，与插件设置共用同一开关。ChatUI 在图片生成和加载期间显示动画，图片加载完成后即可点击放大。

### 修复

- ChatUI 在机器人回复期间收到的新参考图会单独处理。机器人发出图片后，即使还在输出文字，用户也可以直接追问改图。附件失效时提示重新上传，本轮编辑失败后不会再调用文生图。
- 修复旧版 ChatUI 中 Providers 页面入口的兼容问题。

### Added

- Edit one reference image with the subscription account serving the chat turn. In ChatUI, follow up to edit the most recent image the assistant sent in the same chat, even after intervening text replies. A new attachment takes priority. Questions about the image still receive a text answer.
- The Providers page now shares the GPT Image toggle with plugin settings. ChatUI shows a loading animation until the image is ready. Click the image to enlarge it.

### Fixed

- In ChatUI, a reference image sent while the assistant is responding gets its own turn. Once the image appears, users can request an edit while the caption is still streaming. An expired attachment prompts for a new upload, and a failed edit blocks text-to-image generation for that turn.
- Restore access to the Providers page on older ChatUI versions.

## [v2.7.0] - 2026-11-28

### 新增

- ChatUI 在运行记录中显示 Codex 原生网络搜索的查询词，并在回复正文的引用位置显示可点击的来源卡片。
- Bot 回复在引用处标注编号，同一网址复用同一编号。根据平台能力，读者可通过正文链接、来源按钮或文末的网址访问原文。

### 修复

- 保留原文中的有效链接，合并 ChatUI 来源卡片旁指向同一网址的重复链接，并保留上游流式回复的输出行为。
- 在支持逐请求用量统计的 AstrBot 版本中，分别记录每次上游 Codex 对话请求的用量，并在交付最终回复前完成结算。

### Added

- ChatUI now shows native Codex web search queries in the run history and places clickable source cards at the cited passages.
- Bot replies number citations and reuse the same number for repeated URLs. Readers can open sources through inline links, source buttons, or a list of URLs, depending on the platform.

### Fixed

- Preserve links in the answer, collapse duplicate links next to ChatUI cards for the same URL, and preserve upstream streaming behavior.
- On AstrBot versions with per-request accounting, record usage for each upstream Codex chat request and settle it before delivering the final response.

## [v2.6.1] - 2026-11-27

### 修复

- 插件全局改用公开的 `astrbot.api.logger`，使 AstrBot 将日志路由到插件专属 logger 并遵循所配置的日志级别。

### Fixed

- Use the public `astrbot.api.logger` throughout the plugin so AstrBot routes messages to the plugin's own logger and respects its configured log level.

## [v2.6.0] - 2026-11-27

### 新增

- 支持在插件账号页面开启 Codex 原生网络搜索（默认关闭）。流式与非流式对话均会在回复中附带去重后的来源列表。
- 在 `/usage` 与账号页面展示 Codex 对话响应返回的账号额度窗口。各窗口独立过期，被动读取额度不会将账号置入冷却状态。

### 变更

- 聊天命令、搜索来源标题与 Provider 报错可跟随 AstrBot 系统语言。仍支持显式指定语言；自动模式下旧版宿主环境回退为简体中文。
- 优先使用 AstrBot Dashboard 主题配色，并将插件归入服务商适配器（provider adapter）分类。

### 修复

- 函数工具默认使用非严格（non-strict）schema，同时保留显式 strict 设置与原生工具。
- 忽略格式异常的搜索引用 URL，避免坏链接中断回复。
- 在部分额度更新时保留已确认的额度限制，并在额度被拒后共享并发的额度查询；额度请求现会携带所选账号配置的 originator。

### Added

- Enable native Codex web search from the plugin's account page. Search is off by default. Answers include a deduplicated list of sources in both streaming and non-streaming chats.
- Show account quota windows reported by Codex chat responses in `/usage` and the account page. Each window expires independently. A passive reading never puts an account into cooldown.

### Changed

- Chat commands, search source headings and provider errors can follow AstrBot's system language. Explicit language settings remain available, and older hosts fall back to Simplified Chinese in automatic mode.
- Use AstrBot's dashboard theme colors when available and list the plugin in the provider adapter category.

### Fixed

- Default function tools to non-strict schemas while preserving explicit strict settings and native tools.
- Ignore malformed search citation URLs so a bad link cannot interrupt the answer.
- Preserve confirmed quota restrictions across partial updates and share concurrent quota lookups after a quota rejection. Usage requests now carry the selected account's configured originator.

## [v2.5.1] - 2026-11-21

### 修复

- 将内置 Codex 客户端版本提升至 0.171.0，使符合条件的订阅用户在服务器与 Docker 部署中也能获取 GPT-6.2 Astra 和 Sol。
- 在后台检查 npm 上的最新稳定版 Codex 客户端版本，当其高于内置版本与本地目录缓存版本时自动采用。
- 补充 Docker 部署下的设备码登录说明与本地 Codex 凭据挂载文档。

### Fixed

- Raise the built-in Codex client version to 0.171.0 so eligible subscribers can fetch GPT-6.2 Astra and Sol in server and Docker deployments.
- Check npm for the latest stable Codex client version in the background and use it when it is newer than the built-in version and the local catalog version.
- Document device-code login and local Codex credential mounting for Docker deployments.

## [v2.5.0] - 2026-11-14

### 新增

- 在插件账号列表中直接显示默认账号徽标（含仅配置单个账号的情况）。
- 支持在每个模型的原生 OpenAI Subscribe 编辑器中选择指定账号或跟随默认账号；保留已有模型绑定，并在仅有一个可用账号时隐藏选择器。

### 变更

- 多账号配置下将默认账号选择移入账号设置齿轮菜单，移除原先独立的账号选择区域，并优化账号设置布局与操作反馈。

### 修复

- 从 OAuth 刷新失败中自动恢复，不再将临时网络故障或上游异常误判为登录过期。
- 启动前校验关键 AstrBot 集成钩子，当接口契约不兼容时阻止写入订阅配置；可选的图片钩子安全降级。
- 将临时凭据刷新错误作为生图失败上报，并在重试与生图失败日志中记录上游状态码。

### Added

- Show a default-account badge directly in the plugin account list, including when only one account is configured.
- Select an account or follow the default from each model's native OpenAI Subscribe editor. Preserve existing model bindings and hide the selector when only one account is available.

### Changed

- Move default-account selection into the account settings gear menu for multi-account setups, replacing the separate account-selection section. Refine the account settings layout and feedback.

### Fixed

- Recover from OAuth refresh failures without treating temporary network or upstream failures as an expired login.
- Validate critical AstrBot integration hooks before startup and block subscription configuration writes when those contracts are incompatible. Optional image hooks degrade safely.
- Report transient credential refresh errors as image-generation failures and include upstream status in retry and image-failure logs.

## [v2.4.0] - 2026-11-11

### 新增

- 支持通过 Codex 使用与当前聊天相同的 ChatGPT OAuth 账号和订阅额度生成图片。可在对话中直接描述画面，或使用 `/draw` 跳过追问直接出图；画面方向与构图可在提示词中描述，由 Codex 选择像素尺寸，插件按原样发送返回的 PNG。
- 为 Codex 自动缩放超尺寸的聊天输入图片，同时保留原始附件与 AstrBot 共享历史记录。长边默认限制为 2048 像素，请求原始细节时限制为 6000 像素。

### 变更

- 从「新增 Provider」列表中移除 OpenAI Subscribe（插件会自动创建该来源）。升级或重载插件时清理旧版手动添加模板，同时保留现有来源与已配置模型。

### 修复

- 区分订阅额度耗尽与普通请求速率限制（包括 Codex 在 `error.type` 中上报额度错误的情况）；生图固定使用处理当前聊天的账号。
- 适配 AstrBot 迁移后的主 Agent 构建器与图片钩子位置，同时保持对最低支持版本 AstrBot 4.27.1 的兼容。

### Added

- Generate images through Codex with the same ChatGPT OAuth account and subscription used for the chat. Describe the image in chat, or use `/draw` to skip follow-up questions. Describe orientation and composition in the prompt. Codex chooses the pixel dimensions, and the plugin sends the returned PNG as-is.
- Resize oversized chat image inputs for Codex while preserving the original attachments and AstrBot's shared history. The longest edge is limited to 2048 pixels by default or 6000 pixels when original detail is requested.

### Changed

- Remove OpenAI Subscribe from the Add Provider list because the plugin creates its source automatically. Clear the old manual-add template when upgrading or reloading the plugin while preserving the existing source and models.

### Fixed

- Distinguish exhausted subscription allowance from ordinary request rate limits, including when Codex reports the allowance error in `error.type`. Image generation stays on the account that handled the chat.
- Support AstrBot's relocated main-agent builder and image hooks while retaining compatibility with the minimum supported version, AstrBot 4.27.1.

## [v2.3.0] - 2026-10-28

### 新增

- 按 AstrBot 会话发送稳定的 `prompt_cache_key` 与 Codex 会话请求头，使长对话能够复用后端缓存的提示词，节省订阅额度并降低首字延迟。
- 与 Codex 一致请求加密推理内容与推理摘要，并由流式输出的完成项构建最终回复，使推理跨轮次与工具调用延续，且并行工具调用参数与对应调用保持绑定。
- 新增 `chat_language` 设置，支持将 `/usage`、`/effort` 与 `/openai_login` 的回复设为中文、英文、俄文或日文。
- 支持通过 `/openai_login cancel` 取消等待授权的聊天登录；未指定名称的新增账号默认以其 ChatGPT 邮箱命名，而非统一命名为 ChatGPT。

### 变更

- 以当前 Codex CLI 版本标识身份（User-Agent、`version` 请求头及模型目录查询参数），并在检测到更新的本地 Codex 时自动跟随，以便后端返回最新模型；已有来源中保存的旧版占位 User-Agent 会自动升级，自定义值则予以保留。
- 在请求之间复用各账号的 HTTP 连接，不再为每条消息新建 TCP 与 TLS 连接；当账号或代理变更时自动替换传输连接。
- `/effort` 支持 `none` 与 `minimal`，并对照当前模型的目录条目校验档位；当模型不支持会话所设档位时回退至模型默认设置，避免因 HTTP 400 报错失败。
- 对未发生变更的本地 Codex `auth.json` 解析结果最多复用 1 秒，避免单次请求中重复读取文件；刷新凭据时仍会重新读取最新文件。
- WebUI API 改为返回稳定错误码，由 Plugin View 按 Dashboard 语言（中文、英文、俄文或日文）展示本地化提示，不再混用中英文服务端文本。
- 发布压缩包仅包含 AstrBot 加载所需的文件（不含测试、截图与开发文档）；README 图片与文档链接指向 GitHub，使其在 Dashboard 的 README 弹窗中也能正常渲染。
- GitHub Release 说明直接提取自对应版本的 CHANGELOG 章节，缺少对应章节时拒绝发布。

### 修复

- 将旧版凭据列表和字典与字符串记录一并迁移至加密存储。
- 聊天登录在完成授权并开始保存账号后，取消操作会提示正在保存，且插件卸载会等待保存完成，确保内存与磁盘配置一致。
- 拼接流式推理片段时不再在每个片段之间插入换行符。
- 仅将额度接口返回的明确认证失败视为凭据过期，普通 HTTP 403 不再提示重新登录。
- 当额度接口在令牌尚未过期前拒绝该令牌时，自动刷新一次令牌并重试。
- 从实时模型目录中为每个模型仅列出一个 ID，跳过隐藏模型并遵循 Codex 选择器的排序。
- 自动回退不再在 120 秒后取消仍在思考中的模型请求；启动超时截止时间在流式连接建立后即结束，后续回退来源会获得全新的超时窗口。
- 针对无状态 Codex 后端整形请求：移除重放历史中保存的条目 ID 与状态、跳过无法重放的推理条目、缩短超长的工具调用 ID，并剔除后端拒绝的采样参数、输出长度限制及不受支持的服务等级（service-tier）参数。

### 安全

- 使用保存在插件数据目录中的密钥加密 `cmd_config.json` 内的设备码登录凭据，使 AstrBot 的 Provider 来源 API、Dashboard 响应及共享配置中不再携带可用令牌。既有明文记录会在启动时一次性加密。备份时请一并保留密钥；降级至旧版本需重新登录。

### Added

- Send a stable `prompt_cache_key` and Codex's session headers per AstrBot session so long conversations reuse the backend's cached prompt, saving allowance and first-token latency.
- Request encrypted reasoning and reasoning summaries like Codex, and build the final reply from the stream's completed output items, so reasoning carries across turns and tool calls and parallel tool call arguments stay with their call.
- A `chat_language` setting for /usage, /effort and /openai_login replies in Chinese, English, Russian or Japanese.
- `/openai_login cancel` stops a chat login that is waiting for authorization, and new accounts added without a name are named after their ChatGPT email instead of all being called ChatGPT.

### Changed

- Identify as a current Codex CLI version (User-Agent, `version` header and catalog query), following a newer local Codex when present, so the backend serves its newest models. The old placeholder User-Agent saved in existing sources upgrades automatically; custom values are kept.
- Reuse each account's HTTP connection between requests instead of opening a new TCP and TLS connection for every message; a transport is replaced when its account or proxy changes.
- `/effort` accepts `none` and `minimal` and checks the level against the current model's catalog entry; a session level the model does not support falls back to the model setting instead of failing with HTTP 400.
- Reuse a parse of an unchanged local Codex `auth.json` for up to a second instead of reading it several times per request; refreshing still reads the file fresh.
- The WebUI API reports errors as stable codes that the Plugin View shows in the dashboard's language (Chinese, English, Russian or Japanese), instead of mixing Chinese and English server text.
- Release archives contain only the files AstrBot loads (no tests, screenshots or development docs); README images and docs links point at GitHub so they also render in the dashboard's README dialog.
- GitHub release notes come from the version's CHANGELOG section, and a release without one is refused.

### Fixed

- Migrate legacy credential lists and dictionaries to encrypted storage alongside string records.
- Once a chat login starts saving an authorized account, cancellation reports that saving is in progress and plugin unload waits for it to finish, keeping in-memory and on-disk configuration consistent.
- Join streamed reasoning fragments without inserting a line break between every fragment.
- Treat only explicit authentication failures from the allowance endpoint as expired credentials; a plain HTTP 403 no longer asks you to sign in again.
- Refresh the token once and retry when the allowance endpoint rejects a token before its own expiry.
- List one ID per model from the live catalog, skip hidden models and follow Codex's picker order.
- Automatic fallback no longer cancels a request whose model is still thinking after 120 seconds; the startup deadline now ends once a stream opens, and a later fallback source gets a fresh window.
- Shape requests for the stateless Codex backend: drop stored item IDs and statuses from replayed history, skip reasoning items that cannot be replayed, shorten oversized tool call IDs, and leave out sampling, output-limit and unsupported service-tier parameters the backend rejects.

### Security

- Encrypt device-login credentials stored in `cmd_config.json` with a key kept in the plugin data directory, so AstrBot's provider source API, dashboard responses and shared configs no longer carry usable tokens. Existing plaintext records are encrypted once on startup. Keep the key with backups; downgrading to an older version requires signing in again.

## [v2.2.0] - 2026-10-18

### 新增

- 统一为单个 OpenAI Subscribe 来源，并在插件页面支持默认账号与按模型选择账号。

### 修复

- 插件更新后重新加载已有模型实例，确保已保存的模型可继续使用。
- 保存较早打开的来源编辑器快照时，保留当前账号列表、轮换后的凭据以及路由设置。
- 固定来源 ID，并拒绝过期的单账号来源保存请求。
- 当账号未单独配置代理时，使用共享来源代理刷新令牌。
- 首次迁移时保留继承的超时时间与请求参数，同时以显式模型设置优先。
- 对已合并但缺少可靠原始来源依据的模型跳过参数恢复，保护新建模型与已变更的账号绑定。

### Added

- One OpenAI Subscribe source with default and per-model account selection in the plugin page.

### Fixed

- Reload existing model instances after plugin updates so saved models remain usable.
- Preserve current accounts, rotated credentials, and routing when saving an older source editor snapshot.
- Keep the source ID fixed and reject outdated per-account source saves.
- Use the shared source proxy for token refresh when an account has no proxy override.
- Preserve inherited timeout and request parameters during first-time migration, with explicit model settings taking precedence.
- Skip parameter recovery for already consolidated models without reliable original-source evidence, protecting new models and changed account bindings.

## [v2.1.0] - 2026-10-16

### 新增

- 为 Provider 页面与插件元数据提供中文、英文、俄文和日文翻译，并跟随 AstrBot 语言设置。
- 支持独立展开多个额度面板，可同时查看多个账号的额度。

### 变更

- 将账号命名、路由设置、重新授权与移除整合至同一个设置弹窗。
- 简化设备码登录流程，提供复制按钮以及更清晰的进度和结果反馈。
- 在保持 AstrBot 入口不变的前提下将实现迁移至 `src/` 目录。
- 精简中英文 README，更新示例截图并新增开发指南。

### 修复

- 防止旧账号的额度查询（包括命中缓存数据的情况）对新替换的登录账号施加冷却。
- 恢复中断或过期的登录会话，并忽略过时的弹窗关闭事件。
- 切换语言时保留设置草稿与本地化默认名称。
- 保持窄屏下的状态标签可读性，并同步各语言的插件描述。
- 更新 README 工作流测试以匹配当前的 Plugin Views 入口。

### Added

- Chinese, English, Russian, and Japanese translations for the provider page and
  plugin metadata, following AstrBot's language setting.
- Independent allowance panels so multiple accounts can be viewed at once.

### Changed

- Combined account naming, routing, reauthorization, and removal in one settings dialog.
- Simplified device-code login with copy controls and clearer progress and results.
- Moved the implementation into `src/` while preserving the AstrBot entry point.
- Shortened both READMEs, refreshed example screenshots, and added a development guide.

### Fixed

- Prevent an old account's quota lookup from applying a cooldown to a replacement login,
  including when the lookup uses cached data.
- Recover interrupted or expired login sessions and ignore stale dialog close events.
- Preserve settings drafts and localized default names across language changes.
- Keep status tags readable on narrow screens and synchronize localized plugin descriptions.
- Update the README workflow test to match the current Plugin Views entry.

## [v2.0.0] - 2026-10-16

### 新增

- 统一 Provider 管理：支持本地 Codex 账号跟随、独立的设备码账号，以及旧版配置的自动迁移。
- 支持持久化启用开关与可选的跨可用账号自动回退，具备账号去重能力，且在开始输出后不再切换账号。

### 变更

- 优化账号列表行、行内设置、自适应主题图标及紧凑型额度窗口布局。
- 将插件页面名称从 `login` 改为 `providers`，并精简界面文案。
- 发布版本改为必须推送匹配的版本标签（Tag），直接推送到 `main` 分支不会触发发布。

### 修复

- 显式禁用 SDK 内置重试，使旧版 AstrBot 也能保持额度回退、冷却处理以及共享请求尝试次数限制。
- 在并发更新以及过期的列表或额度响应下保留账号标识与已保存设置。
- 对齐额度标签与重置时间显示，适配窄屏布局及仅返回周额度窗口的订阅计划。

### Added

- Unified Provider management with local Codex account following, independent
  device-code providers, and automatic migration of existing configurations.
- Persistent enable switches and opt-in automatic fallback across available
  providers, with account deduplication and no switching after output starts.

### Changed

- Refined provider rows, inline settings, theme-aware icons, and compact quota windows.
- Renamed the Plugin Page from `login` to `providers` and simplified its copy.
- Release publishing now requires pushing a matching version tag; pushes to `main`
  do not publish a release.

### Fixed

- Disable SDK retries explicitly so older AstrBot versions preserve quota fallback,
  cooldown handling and the shared request-attempt budget.
- Preserve provider identity and saved settings across concurrent updates and
  stale list or quota responses.
- Align quota labels and reset times, including narrow layouts and weekly-only plans.

## [v1.3.2] - 2026-10-05

### 修复

- 在尚未输出任何响应前，对明确的 Codex 流式过载和临时服务错误按指数退避与共享尝试次数上限自动重试。
- 防止开始输出后重复回放响应，并在重试时丢弃未完成的工具调用状态，同时保留凭据恢复与订阅额度冷却处理。
- 新增针对重试、重试耗尽、取消及输出安全的 SDK SSE 回归测试。

### Fixed

- Retry explicit Codex streaming overload and temporary service errors before any
  response is emitted, using exponential backoff and a shared request-attempt limit.
- Prevent response replay after output and discard partial tool-call state on retry,
  while preserving credential recovery and subscription quota cooldown handling.
- Add SDK SSE regression coverage for retries, exhaustion, cancellation, and output safety.

## [v1.3.1] - 2026-09-28

### 修复

- WebUI 拉取模型目录时保留来源中的 OAuth 凭据，避免意外回退到缺少 GPT-6 的旧模型列表。
- 新增共享来源配置下重复模型发现的回归测试。

### Fixed

- Preserve source OAuth credentials when the WebUI fetches the model catalog,
  preventing an unintended fallback to an outdated model list without GPT-6.
- Add regression coverage for repeated model discovery with shared source configuration.

## [v1.3.0] - 2026-08-28

### 新增

- 新增仅限管理员使用的 `/effort` 命令，支持按会话控制 Codex 思考强度。

### 修复

- 将会话思考强度覆盖正确应用到 WebChat 中所选的 Provider。

### Added

- Administrator-only `/effort` controls for per-session Codex reasoning effort.

### Fixed

- Apply the session reasoning-effort override to the provider selected in WebChat.

## [v1.2.0] - 2026-08-18

### 新增

- 基于来源作用域的 OAuth 凭据协调机制，支持版本化凭据记录、单飞（single-flight）刷新、冷却状态及安全的插件页账号状态展示。
- 在原生插件页面中提供显式额度查询与取消控件。
- 新增离线协议、凭据并发、Provider 隔离与 Web 边界回归测试，以及 AstrBot 兼容性 CI 工作流。

### 变更

- 保持插件为原生单账号 OpenAI OAuth 集成，不下载、不运行也不依赖 CLIProxyAPI。
- Codex 请求改用请求级作用域的 OAuth 客户端，并对订阅额度耗尽错误禁用通用 429 重试。

### Added

- Source-scoped OAuth credential coordination with versioned credential records,
  single-flight refresh, cooldown state, and safe Plugin Page account status.
- Explicit quota lookup and cancellation controls in the native Plugin Page.
- Offline protocol, credential-concurrency, provider-isolation, and Web-boundary
  regression coverage with an AstrBot compatibility CI workflow.

### Changed

- Kept the plugin as a native, single-account OpenAI OAuth integration; it does
  not download, run, or depend on CLIProxyAPI.
- Made Codex requests use request-scoped OAuth clients and disabled generic 429
  retries for subscription quota failures.

## [v1.1.0] - 2026-08-09

### 新增

- 支持通过 AstrBot 原生插件页面在云端与 Docker 环境中进行设备码登录。
- 新增管理员私聊发起设备码登录的备用方式。

### 变更

- 补充云端部署下已授权 `HTTP_PROXY` 与 `HTTPS_PROXY` 的配置说明。
- 明确不受支持地区的诊断提示以及设备码登录的代理优先级。

### Added

- Cloud and Docker-compatible device login through AstrBot's native Plugin Page.
- Administrator private-chat fallback for starting device login.

### Changed

- Documented authorized `HTTP_PROXY` and `HTTPS_PROXY` requirements for cloud deployments.
- Clarified unsupported-region diagnostics and proxy precedence for device login.

## [v1.0.0] - 2026-08-08

### 新增

- 支持通过 Codex OAuth 设备码流程登录 ChatGPT 订阅账号。
- 支持在 AstrBot WebUI 中使用 OpenAI Subscribe 来源并自动发现模型。
- 支持通过 `custom_extra_body` 配置 Codex 思考强度。
- 支持在 WebChat 中统计其他输入、缓存输入与输出 Token 用量。
- 支持服务端凭据持久化保存与自动刷新。

### 修复

- 当 Codex 流式响应以空输出结束时仍保留 Token 用量统计。
- 在 AstrBot 插件热重载时正确刷新 Provider 类。
- 加固设备码登录边界检查与额度查询重试处理。

### Added

- ChatGPT subscription login through the Codex OAuth device flow.
- OpenAI Subscribe provider and model discovery in AstrBot WebUI.
- Configurable Codex reasoning effort through `custom_extra_body`.
- WebChat token statistics for input-other, cached input, and output tokens.
- Server-side credential persistence and refresh handling.

### Fixed

- Preserved token usage when Codex streaming responses finish with empty output.
- Refreshed the provider class correctly during AstrBot plugin hot reload.
- Hardened device-login boundaries and quota-query retry handling.
