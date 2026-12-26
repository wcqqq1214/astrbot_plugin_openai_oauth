# Codex 上游传输设计

本次改动只覆盖聊天的 Responses 请求，包括工具和图文输入。设备码、刷新、模型目录、额度查询、原生图像生成和 WebChat 传输仍走各自原有路径。[实测结果](transport-results.md)给出默认设置的依据。以下发布版与开发分支的核对时间为 2026 年 12 月 26 日 19 时 43 分 UTC。

## 原版的连接在哪里断开

基线为 [a7eaf4d](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/tree/a7eaf4d88b39bc0ea1a26adc38fa91127ea31771)。原版按账号来源复用 httpx 客户端，每次用 `with_options` 绑定当前令牌、请求头和已选账号的 transport。SDK 自带重试已关闭。上层路由、凭证协调和请求统计各有边界。新建 SDK 包装对象本身不会强制 TCP 重连。

原版在拿到终态后立即退出消费并关闭 SDK 流。HTTP/1.1 的分块结束标记可能仍在未读的数据里，httpcore 无法把这条连接当作空闲连接交给下个请求。只延长 Keep-Alive 无法解决这种提前关闭。现在先逐个转发增量，终态解析成功后再给 SDK 最多 100 ms 读到 EOF。尾部异常或迟到不推翻已完成的响应。超过上限直接关流，调用方取消仍会传播。连接池上限沿用 100 个连接和 20 个空闲槽，空闲保留时间从 httpx 默认的 5 秒延长至 60 秒。并发换凭证时先登记新客户端，再等待旧客户端退出。

## 请求路径和失败边界

1. [Provider](../src/provider.py) 继续解析当前模型、会话努力等级、工具权限、服务等级、媒体、回复语言和账号。模型默认设置与会话覆盖顺序不变。两条路径共用 [codex_request](../src/codex_request.py) 的请求构造，保留 `store=false`、加密推理重放、工具声明和会话头。
2. `http_sse` 使用 OpenAI Python SDK 的 `client.post("/responses", stream=True, ...)`，固定使用 HTTP/1.1。SDK 负责 HTTP 客户端和 SSE 分帧。选择 [`cast_to=object`](https://github.com/openai/openai-python/blob/v2.23.0/src/openai/_base_client.py#L633-L653) 和 [`AsyncStream[object]`](https://github.com/openai/openai-python/blob/v2.23.0/src/openai/_streaming.py#L149-L205) 直接消费 JSON 事件。只在有完整输出的终态构造一次 `Response`，保留 AstrBot 的 `raw_completion` 类型。`websocket` 用 aiohttp 连接同域的 `wss://chatgpt.com/backend-api/codex/responses`，协商 `responses_websockets=2026-02-06`，用一条 `response.create` 文本消息提交相同逻辑请求。`auto` 优先尝试后者。模式从插件配置读取，缺省和非法值走 HTTP。不同账号的代理、标头和会话不会从上一次请求继承。
3. [codex_socket](../src/codex_socket.py) 将每个响应消息解码成一个事件，HTTP 提供 SDK 事件。两者共用 [codex_stream](../src/codex_stream.py) 与搜索追踪。正文、推理摘要、工具参数、引用、用量和错误仍通过原 Provider 接口交付。工具预览继续按工具实例、请求、调用和 item ID 绑定。仅在观察者要求让出执行权时调度一次事件循环，最终工具权限检查与执行仍由 AstrBot 负责。
4. 不把同一条 WebSocket 交给两个活动请求。空闲连接满足作用域才复用。繁忙时独立建连，主答与绘图可以并发。每个 Provider 的 WS 连接器限制 108 条连接，其中最多保留 8 条空闲连接。空闲 120 秒或累计 55 分钟后淘汰。活动流不会因达到空闲池上限被截断。空闲时保留一个接收任务处理 Ping、Pong 和对端关闭。意外数据会淘汰该连接。终止时清理定时器、读任务、活动连接、两种客户端及回收任务。关闭或换账号期间的握手失败不会启动新的 HTTP 请求。

| 事件 | 处理方式 |
| --- | --- |
| 不支持的代理、请求选项、握手不可用、发送前超限 | 自动模式回到原完整 SSE 请求。仅 WS 模式明确失败。WS 只用 HTTP(S) 代理，沿用 HTTPS 的系统路由，禁用重定向和 Cookie 持久化。 |
| 消息过大 | 本地单条消息上限 16 MiB。握手返回更小的 `x-codex-websocket-max-message-bytes` 时按更小值处理。收到明确的 1009、413 等拒绝时，只有在 `response.created` 之前且预算允许才可转 HTTP。 |
| 连续两次连接故障 | 该来源在该 Provider 上暂走 HTTP 300 秒。成功或账号凭证更换清除失败计数。切换为仅 WS 可以主动验证。 |
| 401、429、额度耗尽 | 交回原有登录刷新、限流和账号冷却逻辑。握手失败不会绕过认证。刷新后新请求使用新 HTTP 池和新 WS 握手，仍在使用旧租约的请求不会把旧连接交给新凭证。 |
| 已发送但不确定是否执行、响应身份错误、流中断 | 丢弃连接。遇到发送后断线、已公开的正文或工具参数、已启动的原生工具，不盲目重发。公开流以错误响应结束，避免外层切换账号重复生成。 |
| 主动取消 | 原样传播取消，关闭未完成流。只有成功终态且消费正常退出的连接可以进入空闲池。 |

## 增量上下文和缓存

- 默认关闭 `websocket_incremental`。会话作用域包含来源、账号、令牌代次、登录来源、代理、有效模型、握手头、AstrBot 会话与会话记录标识。存在消息事件时再校验消息来源和发送者。没有可用会话标识时使用一次性连接。调用方须为无事件的后台请求提供正确、独立的会话 ID。
- [continuation](../src/continuation.py) 仅在同一物理连接上记住上一成功响应 ID、非输入参数的摘要、历史前缀的摘要和条目数。前缀包括上次完整输入与可无损重放的输出。只移除历史适配器不重放的服务端 ID 和状态。单段最终文本、完整函数参数和加密推理必须与下一请求逐项对应。含引用、多段内容、不完整输出或无法确认的历史宁可使用全量请求。没有新增条目也不发送增量。
- 历史编辑、裁剪、改系统指令、切换模型、工具、努力等级或缓存键等导致匹配失败时，请求携带完整上下文。模型自己返回的前一条 ID 必须与发送的 ID 对应。若明确收到 `previous_response_not_found` 且尚未开始响应，在原重试预算内另建连接发一次全量。若已经开始生成但回显不匹配，立即中止，不交付错误上下文中的文本。
- 保持 `prompt_cache_key`、`session-id` 与 `thread-id` 的原策略。GPT-6.2 及以后沿用首条 developer 消息，协议之间不移动指令。缓存键用于路由提示，不能证明历史相同。用 `input_tokens_details.cached_tokens` 观察实际复用。上下文增量是上传优化，后端仍可以按完整上下文统计输入。参考 [OpenAI 提示词缓存文档](https://developers.openai.com/api/docs/guides/prompt-caching)。
- 连接及续接状态只存在进程内。没有新增聊天记录、凭证文件、响应 ID 数据库或后台预热任务。WebSocket 握手本身需要当前的鉴权头。空闲连接淘汰、重新登录或 Provider 终止后，相应的续接状态不再可用。

## 与官方 Codex 对照

对照本机 [0.179.0 源码](https://github.com/openai/codex/tree/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs) 和已发布的 [0.180.0](https://github.com/openai/codex/releases/tag/rust-v0.180.0)。两版的 WebSocket endpoint 与 provider 默认配置文件相同，核心的握手协议、续接条件和降级策略一致。另核对 [main 快照](https://github.com/openai/codex/tree/2c3aa99b28a441c46d5ccff3deb0e794d7cef93b/codex-rs)，该快照在模型回退时清除旧续接和 turn state，对复用连接上的错误也加强了响应身份绑定。插件不自动切换模型。

| 官方实现 | 对 AstrBot 的取舍 |
| --- | --- |
| [client.rs 的请求前缀比较](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/client.rs#L1987-L2048) 用上次请求加返回条目匹配前缀 | 只存摘要。保留的条件更严格，无法逐项还原时发全量。 |
| [会话头与认证归属](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/client.rs#L1857-L1978) 和 [缓存键策略](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/client.rs#L854-L876) 分开管理 | 保留现有会话头。AstrBot 后台绘图与主回答共享会话名，不假定它们属于同一个 Codex turn，不跨请求复制 `x-codex-turn-state`。 |
| [预连接](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/client.rs#L2055) 与 [不生成的预热请求](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/client.rs#L2793) 是两个步骤 | G 组只提前握手并单列握手开销。`generate=false` 单独验证，不在运行时自动发送输入。 |
| [WebSocket endpoint](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/codex-api/src/endpoint/responses_websocket.rs#L912-L946) 协商消息大小和 permessage-deflate，[事件消费](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/codex-api/src/endpoint/responses_websocket.rs#L1257-L1278) 复用 Responses 解析器 | 复用原有 Python 事件消费接口和额度追踪，保持工具参数即时转发。读到的每个文本消息直接解码。 |
| [HTTP 压缩与升级失败](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/client.rs#L2238-L2278) 受提供商、凭证和特性开关约束。[传输回退](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/client.rs#L3126-L3196) 有冷却期 | 仅在安全边界降级，不叠加 SDK 与插件重试。压缩单独实验。 |
| [model-provider-info](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/model-provider-info/src/lib.rs#L75-L80) 默认握手 15 秒、流静默 300 秒，内置 [OpenAI provider](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/model-provider-info/src/lib.rs#L600-L626) 声明 WS 支持 | 握手至多 15 秒且遵守更小的 Provider 超时。每次读取使用 AstrBot 的现有超时，不扩大用户的等待上限。 |

[官方公开 API WebSocket 指南](https://developers.openai.com/api/docs/guides/websocket-mode/) 描述的是 `/v1/responses`，包括长工具链、预热、续接和用 `stream_id` 并发。这里实测的是 ChatGPT Codex Backend。保留独占租约和独立并发连接，不把公开 API 的多路复用、状态存储或缓存保证外推到该后端。上游采用长连接的主要价值在于多步任务复用通道、缩小每次续传，并可避开某些 HTTP 中间设备的流限制。首个工具参数何时生成仍由服务端决定。

## 与 Magpie 对照

下表链接锁定 [v0.1.7772](https://github.com/yetone/magpie/releases/tag/v0.1.7772) 的源码。对比 [v0.1.7756 到该版](https://github.com/yetone/magpie/compare/v0.1.7756...v0.1.7772)，所列文件中只有网关 backend 的候选账号筛选有变动。从该版到 [v0.1.7780](https://github.com/yetone/magpie/compare/v0.1.7772...v0.1.7780) 的 13 个提交，以及随后 [HEAD 快照的一个提交](https://github.com/yetone/magpie/compare/v0.1.7780...0577570158599fb1402f55de38453328ff528754) 都没有再修改这十个文件。

| 文件 | 设计与本插件的取舍 |
| --- | --- |
| [codex_socket.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/gateway/codex_socket.go#L26-L68) | 把上游 WebSocket 包装成 SSE 供网关调用者消费。注释记录个别网络 HTTP 约 120 秒中断。插件直接交付统一事件，避免重新编码 SSE。 |
| [codex_socket_keep.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/gateway/codex_socket_keep.go#L64-L74) | 空闲 10 分钟、最长 55 分钟、上限 32，按连接核对增量。插件在单个 Provider 内缩小空闲数和保留时间。 |
| [codex_socket_alive.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/gateway/codex_socket_alive.go#L42-L49) | 将静默探测、Pong 和写入停滞分开。插件用 aiohttp 的 30 秒心跳和独立的应用层超时。 |
| [codex_socket_twice.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/gateway/codex_socket_twice.go#L16-L78) | 从连续重复上传推断异常主机或消息尺寸。这里避免用重复提交去探测，超限优先在发送前判断。 |
| [responses_ws.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/gateway/responses_ws.go#L23-L48) | 处理客户端到网关的下游 WS。插件不新增外部服务端口。 |
| [codex_backend.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/gateway/codex_backend.go#L70-L83) | 网关还处理路由、额度及转发。插件沿用已有账号协调器和尝试预算。 |
| [codex_request.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/provider/codex_request.go#L286-L306) | 会话头参与缓存路由，缓存键与会话身份的含义不同。各实验组保持逻辑请求一致。 |
| [codex_http1.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/provider/codex_http1.go#L9-L22) | 选择 HTTP/1.1 以规避遇到过的 HTTP/2 重置和代理协议错误。这里单独验证实际协商和失败率。 |
| [codex_warmup.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/provider/codex_warmup.go#L3-L18) | 在额度窗口重置后主动发起请求。与提前握手用途不同，插件不实施此行为。 |
| [codex_zstd.go](https://github.com/yetone/magpie/blob/9484360ea8e7815ccba92c1ec9127c00dbb96632/internal/provider/codex_zstd.go#L44-L95) | 对指定端点压缩 HTTP 请求体。压缩率、压缩耗时、首个有效输出和 token 分开计量。 |
