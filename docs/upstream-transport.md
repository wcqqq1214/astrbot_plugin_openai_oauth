# Codex 上游传输设计

- [范围与总览](#范围与总览)
- [请求路径与失败边界](#请求路径与失败边界)
- [HTTP/1.1 连接复用与生命周期](#http11-连接复用与生命周期)
- [增量上下文与提示词缓存](#增量上下文与提示词缓存)
- [外部实现对照](#外部实现对照)
- [验证与连接池诊断](#验证与连接池诊断)

## 范围与总览

本次改动只覆盖聊天的 Responses 请求，包括工具和图文输入。设备码、刷新、模型目录、额度查询、原生图像生成和 WebChat 传输仍走各自原有路径。[实测结果](transport-results.md)给出默认设置的依据，[基准工具说明](../tests/transport_bench/README.md)描述采集和复现方式。原版对照核对于 2026 年 12 月 26 日 19 时 43 分 UTC。v2.12.1 的 Magpie 对照更新到 2026 年 12 月 27 日 09 时 02 分 UTC。

## 请求路径与失败边界

1. [Provider](../src/provider.py) 继续解析当前模型、会话努力等级、工具权限、服务等级、媒体、回复语言和账号。模型默认设置与会话覆盖顺序不变。两条路径共用 [codex_request](../src/codex_request.py) 的请求构造，保留 `store=false`、加密推理重放、工具声明和会话头。
2. `http_sse` 使用 OpenAI Python SDK 的 `client.post("/responses", stream=True, ...)`，固定使用 HTTP/1.1。SDK 负责 HTTP 客户端和 SSE 分帧。选择 [`cast_to=object`](https://github.com/openai/openai-python/blob/v2.23.0/src/openai/_base_client.py#L633-L653) 和 [`AsyncStream[object]`](https://github.com/openai/openai-python/blob/v2.23.0/src/openai/_streaming.py#L149-L205) 直接消费 JSON 事件。只在有完整输出的终态构造一次 `Response`，保留 AstrBot 的 `raw_completion` 类型。`websocket` 用 aiohttp 连接同域的 `wss://chatgpt.com/backend-api/codex/responses`，协商 `responses_websockets=2026-02-06`，用一条 `response.create` 文本消息提交相同逻辑请求。`auto` 优先尝试后者。模式从插件配置读取，缺省和非法值走 HTTP。不同账号的代理、标头和会话不会从上一次请求继承。
3. [codex_socket](../src/codex_socket.py) 将每个响应消息解码成一个事件，HTTP 提供 SDK 事件。两者共用 [codex_stream](../src/codex_stream.py) 与搜索追踪。正文、推理摘要、工具参数、引用、用量和错误仍通过原 Provider 接口交付。工具预览继续按工具实例、请求、调用和 item ID 绑定。仅在观察者要求让出执行权时调度一次事件循环，最终工具权限检查与执行仍由 AstrBot 负责。
4. 不把同一条 WebSocket 交给两个活动请求。空闲连接满足作用域才复用。繁忙时独立建连，主答与绘图可以并发。每个 Provider 的 WS 连接器限制 108 条连接，其中最多保留 8 条空闲连接。空闲 120 秒或累计 55 分钟后淘汰。活动流不会因达到空闲池上限被截断。空闲时保留一个接收任务处理 Ping、Pong 和对端关闭。意外数据会淘汰该连接。终止时清理定时器、读任务、活动连接、两种客户端及回收任务。关闭或换账号期间的握手失败不会启动新的 HTTP 请求。

| 事件 | 处理方式 |
| --- | --- |
| 不支持的代理、请求选项、握手不可用、发送前超限 | 自动模式回到原完整 SSE 请求。仅 WS 模式明确失败。WS 只用 HTTP(S) 代理，沿用 HTTPS 的系统路由，禁用重定向和 Cookie 持久化。 |
| 消息过大 | 本地上限 16 MiB。握手中的 `x-codex-websocket-max-message-bytes` 是允许的最大值，1009、413、`payload_too_large` 拒绝的大小则从该值起回退。按实际发送的 UTF-8 字节数比较，含增量请求。只有在 `response.created` 之前且预算允许才可转 HTTP。 |
| 连续两次连接故障 | 该来源在该 Provider 上暂走 HTTP 300 秒。成功或账号凭证更换清除失败计数。切换为仅 WS 可以主动验证。 |
| 401、429、额度耗尽 | 交回原有登录刷新、限流和账号冷却逻辑。握手失败不会绕过认证。刷新后新请求使用新 HTTP 池和新 WS 握手，仍在使用旧租约的请求不会把旧连接交给新凭证。 |
| 已发送但不确定是否执行、响应身份错误、流中断 | 丢弃连接。复用连接在新一轮 `response.created` 前收到带响应 ID 的错误，或创建后错误的 ID 与当前响应不符，均以中断结束。不能据此重发、换号、刷新凭证或记录错误的额度和大小限制。 |
| 工具参数与重试 | 普通函数参数在内部拼装时仍可按明确的临时错误或额度错误恢复。即将调用已核验的观察者时标记已交付，即使回调报错也不重放。已交付正文或参数、已启动上游工具时，记录额度耗尽并终止本轮。 |
| 错误码 | 无 HTTP 状态的流事件只按明确服务故障码处理临时故障，例如 `server_error` 和 `service_unavailable`。沿用原有尝试上限，未知错误不据此重发。 |
| 主动取消 | 原样传播取消，关闭未完成流。已经发送请求的连接只有在成功终态且消费正常退出后才能回到空闲池。 |

大小限制参考 [Magpie 的按字节降级](https://github.com/yetone/magpie/blob/214ed0ecd4d477e948cb81ed87daaaf7ae6cc6bd/internal/gateway/codex_socket.go#L165-L195) 和[发送前判断](https://github.com/yetone/magpie/blob/214ed0ecd4d477e948cb81ed87daaaf7ae6cc6bd/internal/gateway/codex_socket.go#L343-L371)。每个 Provider 按账号来源只记上限和单调时钟期限，10 分钟过期，凭证或配置的代理变化时清除。超限不计入连续连接故障，发送前判定超限也不拿走健康的空闲连接。已有连接仍遵守自身协商的上限。显式 `websocket` 模式遇到超限直接报错。

### 失败快照、托管工具与重试边界（v2.12.2）

失败快照可能是第一次出现上游工具调用的地方。SSE 和 WebSocket 都检查 `response.output` 中的工具项。即使只有失败终态，看到搜索、图像生成等上游动作后也会停止重试、切换账号和切换传输。本轮明确耗尽额度时仍登记冷却。未交付的本地 `function_call` 参数沿用原有恢复规则。

WebSocket 先核对响应归属，再处理带状态码的失败。SSE 遇到顶层 `error` 时，SDK 可能在交付事件前抛错，异常体中没有同级的 `response`。此时才重新检查当前帧。正常中间事件仍逐条解码一次。

如果尚未输出正文或推理分片就发生不可重放的中断，Provider 先交付一条可显示的错误分片，再以同一错误结束。已输出过分片则只交付错误终态。[AstrBot 流式路由回归](../tests/provider_routing_test.py)验证了工具预览后不会调用备用模型。非流式模式下，AstrBot 会在路由前过滤分片。若运行器提供两个回退钩子，插件会在选择备用模型时为交付状态不明的错误恢复分片信号，随后移除内部标记。明确拒绝请求的普通错误仍可回退。

## HTTP/1.1 连接复用与生命周期

### 基线提前断连原因与尾部读取

基线为 [a7eaf4d](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/tree/a7eaf4d88b39bc0ea1a26adc38fa91127ea31771)。原版按账号来源复用 httpx 客户端，每次用 `with_options` 绑定当前令牌、请求头和已选账号的 transport。SDK 自带重试已关闭。上层路由、凭证协调和请求统计各有边界。新建 SDK 包装对象本身不会强制 TCP 重连。

原版在拿到终态后立即退出消费并关闭 SDK 流。HTTP/1.1 的分块结束标记可能仍在未读的数据里，httpcore 无法把这条连接当作空闲连接交给下个请求。只延长 Keep-Alive 无法解决这种提前关闭。现在先逐个转发增量，终态解析成功后再给 SDK 最多 100 ms 读到 EOF。尾部异常或迟到不推翻已完成的响应。超过上限直接关流，调用方取消仍会传播。连接池上限沿用 100 个连接和 20 个空闲槽，空闲保留时间从 httpx 默认的 5 秒延长至 60 秒。并发换凭证时先登记新客户端，再等待旧客户端退出。

HTTP/1.x 响应头明确带有 `Connection: close` 时，终态后直接关流。其余连接保留原有的 100 毫秒读尾超时。超时是事件循环中的取消期限，调度和清理可能让实测耗时略长。读尾超时或关闭时的传输错误不丢弃已完成的回答。若关闭错误覆盖调用方的取消，清理后重新传播取消。

部分服务在终态后另发 `data: [DONE]`。例如 [OpenAI Python SDK 2.23.0](https://github.com/openai/openai-python/blob/v2.23.0/src/openai/_streaming.py#L156-L210) 在这行停止解析并关闭响应，底层 HTTP 数据可能还没读完。v2.12.1 的 `_CodexSSEStream` 继承 `AsyncStream[object]`，只在终态成功交付给内部解析器后丢弃剩余的 SSE 帧，让同一次读取走到 HTTP EOF。没有增加等待预算。升级 SDK 时需复查其内部 `_iter_events` 接口，运行 [SSE 连接复用和取消测试](../tests/stream_retry_test.py)。

### 同账号跨 Provider 连接复用（v2.12.3）

AstrBot 为不同模型创建独立的 Provider。过去每个实例各自缓存 HTTP 客户端，同一账号从模型 A 切换到 B 时，即使 A 的连接空闲，B 也要重新连接。现在由凭证协调器管理每个账号来源的 HTTP 连接。参考 Magpie [按路由查找或创建传输层](https://github.com/yetone/magpie/blob/5ac6a95b2bd881a6b5041d70cc7ee4bcc273dffe/internal/netproxy/netproxy.go#L382-L431)和[对 Codex 后端使用 HTTP/1.1](https://github.com/yetone/magpie/blob/5ac6a95b2bd881a6b5041d70cc7ee4bcc273dffe/internal/provider/codex_http1.go#L9-L23)的实现。这里还要求账号来源和登录凭证匹配，避免不同来源通过相同代理时共用连接。

- 同一协调器内按来源 ID 分开。再核对账号、登录方式、访问令牌、刷新令牌、目标地址、代理设置、TLS 上下文和事件循环。显式代理优先，未指定代理时跟随 HTTPX 的环境代理和 `NO_PROXY`。路由摘要只存在内存中。
- 每个 Provider 和来源组合保留自己的 HTTPX 客户端，包括 Cookie。每次请求重新绑定认证和请求头。共享的网络客户端只负责按 URL 选择底层传输和关闭连接。借用方通过 [HTTPX 自定义传输接口](https://www.python-httpx.org/advanced/transports/)转发。选择传输依赖 [HTTPX 0.28.1 的内部方法](https://github.com/encode/httpx/blob/0.28.1/httpx/_client.py#L1474-L1484)，该方法缺失、SDK 使用其他 HTTP 模块或客户端工厂被替换时，使用该实例独有的客户端。协调器仍统一管理它的有效期。
- 每个来源只保留一条当前共享路由，私有客户端另按实例区分。登录刷新后停止发放旧连接，后续请求遇到路由变化也会重建。每次重试前都会核对实例、登录、路由和连接租约，避免在等待重试期间卸载后继续发送。移除一个 Provider 只释放它在各个来源上的客户端，其余实例可以继续使用共享连接。最后一个使用者离开、账号停用或删除、插件卸载时退役相应连接。活跃请求在退出租约后释放资源。

复用依赖 HTTP/1.1 响应体已读完、未达到原有 60 秒空闲期限以及对端仍保留连接。首个请求仍需要握手。没有预热流量，不改变账号选择、重试预算、SSE 解码或 WebSocket 的独占策略。沿用同一账号发起的工具请求仍需通过发送前的身份检查。

## 增量上下文与提示词缓存

- 默认关闭 `websocket_incremental`。会话作用域包含来源、账号、令牌代次、登录来源、代理、有效模型、握手头、AstrBot 会话与会话记录标识。存在消息事件时再校验消息来源和发送者。没有可用会话标识时使用一次性连接。调用方须为无事件的后台请求提供正确、独立的会话 ID。
- [continuation](../src/continuation.py) 仅在同一物理连接上记住上一成功响应 ID、非输入参数的摘要、历史前缀的摘要和条目数。前缀包括上次完整输入与可无损重放的输出。只移除历史适配器不重放的服务端 ID 和状态。单段最终文本、完整函数参数和加密推理必须与下一请求逐项对应。含引用、多段内容、不完整输出或无法确认的历史宁可使用全量请求。没有新增条目也不发送增量。
- 历史编辑、裁剪、改系统指令、切换模型、工具、努力等级或缓存键等导致匹配失败时，请求携带完整上下文。模型自己返回的前一条 ID 必须与发送的 ID 对应。若明确收到 `previous_response_not_found` 且尚未开始响应，在原重试预算内另建连接发一次全量。若已经开始生成但回显不匹配，立即中止，不交付错误上下文中的文本。
- 保持 `prompt_cache_key`、`session-id` 与 `thread-id` 的原策略。GPT-6.2 及以后沿用首条 developer 消息，协议之间不移动指令。缓存键用于路由提示，不能证明历史相同。用 `input_tokens_details.cached_tokens` 观察实际复用。上下文增量是上传优化，后端仍可以按完整上下文统计输入。参考 [OpenAI 提示词缓存文档](https://developers.openai.com/api/docs/guides/prompt-caching)。
- 连接及续接状态只存在进程内。即使关闭增量，每条连接也会暂存最近一次成功响应的 ID，用于拒绝重复或迟到的事件，连接关闭时清除。没有新增聊天记录、凭证文件、响应 ID 数据库或后台预热任务。WebSocket 握手本身需要当前的鉴权头。空闲连接淘汰、重新登录或 Provider 终止后，相应的续接状态不再可用。

## 外部实现对照

### 与官方 Codex 对照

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

### 与 Magpie 对照

v2.12.1 在 [Magpie 的后续四个提交](https://github.com/yetone/magpie/compare/0577570158599fb1402f55de38453328ff528754...214ed0ecd4d477e948cb81ed87daaaf7ae6cc6bd)和[之后的 93 个提交](https://github.com/yetone/magpie/compare/214ed0ecd4d477e948cb81ed87daaaf7ae6cc6bd...78e6cd318f2bd1eca4d45713e154dbd623a5a678)之后分别比较了十个文件的内容。[codex_backend.go](https://github.com/yetone/magpie/blob/78e6cd318f2bd1eca4d45713e154dbd623a5a678/internal/gateway/codex_backend.go#L165-L182) 更新了模型路由、候选账号处理与配置读取，[codex_warmup.go](https://github.com/yetone/magpie/blob/78e6cd318f2bd1eca4d45713e154dbd623a5a678/internal/provider/codex_warmup.go#L675) 修改了配置读取。其余八个文件内容一致，包括本文参考的消息大小判断与连接复用实现。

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

## 验证与连接池诊断

### 回环对照（v2.12.1）

在 AstrBot `f39e1ce71` 与 OpenAI Python SDK 2.23.0 下，对照 v2.12.0 的 `dc60267` 和修复后的 `7e03900`。只使用本机服务和模拟账号，顺序执行。HTTP 使用真实的 HTTP/1.1 分块传输。WebSocket 使用本机握手和消息，回退时用模拟 HTTP 服务记录请求。每组从空连接池开始。9 个场景每版各跑 10 组，再做每场景 20 组成对测试，新旧版各先跑 10 组。共记录 3,720 次调用，所有响应内容与预期相符，连接计数在两批测试中一致。

| 序列 | v2.12.0 | v2.12.1 |
| --- | --- | --- |
| 三个账号各轮换三次，九次 SSE 终态后带 `[DONE]`，分别测立即发送和延迟 3 ms | 两组均用 9 条 TCP 连接 | 两组均用 3 条连接，每个账号各 1 条 |
| 同样九次 SSE，无尾帧或仅附元数据 | 每组 3 条连接 | 每组 3 条连接 |
| `auto` 握手声明 1024 字节上限。依次发送短问、两次跨会话大请求、原会话续问，开启增量 | 3 次握手，2 次 HTTP，续问发送全量 | 1 次握手，2 次 HTTP，续问带上前一响应 ID |
| 两个会话依次发送含 4096 个汉字的输入，上游用 1009 拒绝大消息，随后发一次短问 | 2 次大消息上传，3 次 HTTP，短问走 HTTP | 1 次大消息上传，2 次 HTTP，短问走 WebSocket |
| 前两个账号依次收到 429 限流，第三个可用 | 3 次握手，第三个账号成功 | 3 次握手，第三个账号成功 |

配对耗时按整组顺序请求相加，差值为新版减旧版。SSE 立即发送 `[DONE]` 时，九次请求耗时差的中位数为 −40.2 ms，P90 为 +0.6 ms，20 对中有 17 对新版更快。延迟 3 ms 发送时为 −15.4 ms 和 +76.8 ms，12 对新版更快。四组无尾帧或元数据对照的中位差在 −13.8 至 +10.1 ms 之间。可以确认的是少建连接、少上传超限消息。这些回环耗时包含测试环境开销，不能推算线上首字时间或模型生成速度。

对应的 [SSE 回归](../tests/stream_retry_test.py)覆盖尾帧拆包、迟到、超时与取消。[WebSocket 回归](../tests/websocket_test.py)覆盖大小边界、有效期、换号、旧登录的迟到拒绝和增量消息大小。

### HTTP/1.1 空闲连接诊断

基准测试参考 [Magpie 逐次记录建连、复用和写入](https://github.com/yetone/magpie/blob/5ac6a95b2bd881a6b5041d70cc7ee4bcc273dffe/internal/gateway/nettrace.go#L88-L142)的做法。代理的 CONNECT 有自己的请求头和响应头，不能作为业务 POST 的时间戳。HTTP 和 HTTPS 代理分别记录隧道应答及可选的外层握手。成功的目标 TLS 握手才有 `tls_ms`，失败阶段和代理错误单列。复用时该字段留空。详见[字段说明](../tests/transport_bench/README.md#request-timing)和[代理回归测试](../tests/transport_bench_test.py)。

基准工具在一次 instrument 作用域内跟踪连接。每次 HTTP 尝试的 `returned_idle` 表示响应关闭后是否进入空闲状态；`connection_close` 表示服务端是否显式要求关闭。只有实际取回复用的连接才会写入 `connection_idle_ms`。每次尝试的 `pool_events` 记录本次观察到的连接池事件及其空闲毫秒数，`pool_counts` 在整轮汇总。

- `reused` 表示空闲连接再次承接 POST。
- `local_expiry` 表示池检查时已超过本地期限，期间对端也可能已经断开。
- `idle_readable` 表示期限内 httpcore 发现空闲套接字可读而淘汰它。仅据此无法确定是哪一端断开。
- `pool_close` 表示连接仍空闲时被关闭，未观测到上述过期判断。
- `connection_close` 和 `not_returned` 分别表示有关闭头和无关闭头的响应未回池。

一次清扫可能淘汰其他连接，不能把所有事件归因给当前请求。缺失字段表示没有对应观测。诊断仅安装在基准进程，不读取额外响应字节，不记录令牌、账号或代理地址。WebSocket 预热单独记录保留情况和实际发送命中数，未命中不计作预热成功。
