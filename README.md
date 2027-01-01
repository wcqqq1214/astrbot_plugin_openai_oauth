<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/logo.webp" alt="OpenAI Subscribe" width="200">
</p>

<h1 align="center">OpenAI 订阅登录</h1>

<p align="center">
  直接在 AstrBot 中使用 ChatGPT 订阅账号对话、生图、联网搜索与音视频理解，无需 API Key。
</p>

<p align="center">
  <a href="https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/releases/tag/v2.12.13"><img src="https://img.shields.io/badge/version-2.12.13-10A37F?style=flat-square&logo=openai&logoColor=white" alt="Version 2.12.13"></a>
  <a href="https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/wcqqq1214/astrbot_plugin_openai_oauth/test.yml?branch=main&style=flat-square&logo=githubactions&logoColor=white&label=tests" alt="Tests"></a>
  <a href="https://github.com/AstrBotDevs/AstrBot"><img src="https://img.shields.io/badge/AstrBot-%E2%89%A54.27.1-0EA5E9?style=flat-square" alt="AstrBot ≥ 4.27.1"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-%E2%89%A53.12-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python ≥ 3.12"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-64748B?style=flat-square" alt="License: AGPL-3.0"></a>
</p>

<p align="center">
  <img src="https://count.getloli.com/get/@astrbot_plugin_openai_oauth?theme=moebooru" alt="仓库访问计数">
</p>

<p align="center">
  <strong>简体中文</strong> · <a href="README_en.md">English</a>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#账号与额度管理">账号与额度</a> ·
  <a href="#原生音频与按需视频理解">音视频理解</a> ·
  <a href="#gpt-image-生图与识图">生图与识图</a> ·
  <a href="#原生网络搜索">原生网络搜索</a> ·
  <a href="#常用命令与思考强度">命令与思考强度</a> ·
  <a href="#插件设置">插件设置</a> ·
  <a href="#常见问题">常见问题</a>
</p>

---

使用 ChatGPT 订阅内置的 Codex 额度，不消耗 OpenAI API 余额。需要 **AstrBot 4.27.1+** 和支持 Codex 的 ChatGPT 账号。

> [!NOTE]
> **[v2.12.13 更新说明](CHANGELOG.md)**：图文工具接管参考资料时，流式首句不再显示内部引用标记和重复书目。

## 快速开始

### 方式一：复用本机 Codex 登录

如果本机已登录 Codex CLI，插件会自动读取凭据。直接在 AstrBot 模型配置中选择 **OpenAI Subscribe** 添加模型即可。

### 方式二：设备码登录（支持多账号）

1. 在 ChatGPT **设置 → 账户安全与登录** 中开启 **为 Codex 启用设备代码授权**。
2. 打开插件详情页 **Plugin Views → providers**，点击 **新增账号 → 获取设备码**。
3. 在浏览器中打开授权链接并输入设备码；授权成功后，在 AstrBot 模型配置中选择 **OpenAI Subscribe** 添加模型。

<details>
<summary>查看 ChatGPT 设备代码授权开关位置</summary>

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/enable-device-code-auth-codex-zh.webp" alt="开启 Codex 设备代码授权">
</p>

</details>

> [!IMPORTANT]
> 支持添加多个独立账号，不会覆盖已有登录。请仅在 OpenAI 官方授权页中输入设备码。

## 账号与额度管理

所有账号均在 **Plugin Views → providers** 页面管理：

- **查看额度**：点击账号行展开额度窗口（支持同时展开多行，页面可见时每 30 秒自动刷新）。
- **编辑与停用**：点击右侧齿轮可修改名称、切换路由、设置响应速度、重新授权或移除账号；右侧开关用于启用或停用账号。
- **响应速度**：在齿轮菜单的 **响应速度** 中可为每个账号单独设置首选档位（**标准** / **Fast** / **Ultrafast**）；模型不支持高档位时会自动降档，加速档位可能增加额度消耗。
- **默认账号与模型绑定**：多账号时可在齿轮菜单中 **设为默认账号**，或在 AstrBot 模型配置的 **绑定账号** 中为单个模型指定账号。
- **自动回退**：在齿轮菜单中将路由设为 **自动回退** 后，当前账号额度用尽、登录过期或网络临时故障时，会按列表顺序尝试其他已启用账号；一旦开始输出内容或调用工具，当轮请求不再中途切换。

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/providers-overview-zh.webp" alt="多账号额度页面">
  <br>
  <sub>页面跟随 AstrBot 语言与主题配色（支持中、英、俄、日）。</sub>
</p>

<details>
<summary>查看账号设置弹窗</summary>

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/provider-settings-zh.webp" alt="在账号设置中选择自动回退">
</p>

</details>

## 原生音频与按需视频理解

在 AstrBot 的 **OpenAI Subscribe** 模型设置中选择 **GPT-6.3 Astra** 并启用音频输入。如需分析视频，还需启用图片输入和工具调用，并确保 AstrBot 进程可以运行 `ffmpeg` 和 `ffprobe`。无需开启 GPT Image 生图。

- **音频**：直接发送语音或音频附件（例如「第二个人说话时，背景里有什么声音？」），模型会直接接收音频本身。若平台开启了语音转文字，请保留原始音频。
- **视频**：发送或引用一段视频（例如「先概括这段视频，再听一下第 12 到 18 秒，旁白与画面同步吗？」）。在 AstrBot 原生 Agent 中，模型可调用 `codex_video_view` 查看元数据、按时间抽帧或读取音轨。视频在 AstrBot 主机解码，选中的画面和音频会发给 Codex。工具仅读取本轮真实附件，不接受聊天文本中的路径；下一轮如需重新查看，请引用或再次附上视频。
- **采样与用量限制**：每次最多采样 12 帧、60 秒音频，每轮最多返回 8 批媒体，编码后合计不超过 24 MiB。抽帧可能漏掉快速动作，指定更短的时间范围可查看细节；多次读取会增加订阅额度消耗。

## GPT Image 生图与识图

发送超大图片时，插件会自动将其缩放至 Codex 支持的尺寸（默认长边 2048px，原始细节模式 6000px），不影响原图与聊天历史，且无需开启生图功能。

在 **Plugin Views → providers** 或插件设置中开启 **GPT Image 生图**（默认关闭）后，还可使用：

- **对话生图**：在对话中直接描述画面（如「画一张纽约曼哈顿雨夜的竖版海报，画面上方留白」），模型会自动生成并返回图片。
- **改图与连续编辑**：附带参考图并描述修改要求（如「保留构图，把背景换成东京街头的白天」），或在 ChatUI 中直接对机器人上一张生成的图片继续提出修改。
- **命令生图**：发送 `/draw <提示词>` 直接出图（复用当前对话最近一次使用的账号）。

## 原生网络搜索

在 **Plugin Views → providers** 中开启 **原生网络搜索**（默认关闭），即可使用 Codex 内置联网搜索，无需额外配置搜索服务或 API Key：

- **来源展示**：ChatUI 中可查看搜索词，点击正文引用卡片与底部来源列表；Bot 平台会在句末标注 `〔编号〕` 并附带来源链接或按钮。
- **搜图与范围限定**：支持自然语言搜图或限定搜索范围，例如：
  - 「找几张东京塔夜景照片」（返回原图与来源网页；若说「画一张东京塔夜景」则使用 GPT Image 生图）
  - 「只查 docs.python.org，找 pathlib 的官方说明」
  - 「查最近 7 天的 Python 更新，排除 example.com」

## 常用命令与思考强度

`/usage` 和 `/draw` 可供普通用户使用；`/openai_login` 和 `/effort` 仅限管理员使用。

| 命令 | 权限 | 说明 |
| --- | --- | --- |
| `/usage` | 所有用户 | 查看当前模型绑定账号的剩余额度。 |
| `/draw <提示词>` | 所有用户 | 使用当前对话最近一次使用的账号直接生图（需开启 GPT Image）。 |
| `/openai_login` | 管理员 | 在管理员私聊中发起设备码登录。 |
| `/openai_login cancel` | 管理员 | 取消当前私聊中正在进行的登录。 |
| `/effort` | 管理员 | 查看当前会话思考强度及模型支持的档位。 |
| `/effort <档位>` | 管理员 | 设置当前会话的思考强度（如 `/effort high`）。 |
| `/effort default` | 管理员 | 恢复模型默认思考强度。 |

可选思考强度档位：`none`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max`（视模型支持而定）。如需为模型设置固定默认值，可在模型配置的 **自定义请求体参数 → Reasoning Effort** 中填写。

<details>
<summary>查看模型默认思考强度的设置位置</summary>

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/reasoning-effort-preset-zh.webp" alt="填写 Reasoning Effort">
</p>

</details>

## 插件设置

已有配置无需迁移；修改 `codex_auth_path`、`proxy_mode`、`proxy` 或 `chat_language` 后需重载插件（在 **Providers → 网络代理** 保存代理时会立即对新请求生效）。

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `codex_auth_path` | 留空 | 本地 Codex `auth.json` 路径；留空时读取 `$CODEX_HOME/auth.json` 或 `~/.codex/auth.json`。 |
| `proxy_mode` | `inherit` | 插件代理模式：`inherit` 跟随现有配置，`custom` 使用自定义代理，`direct` 强制直连。 |
| `proxy` | 留空 | 仅 `custom` 模式生效，填写完整 HTTP/HTTPS 代理地址；留空或无效时不会回退直连。 |
| `upstream_transport` | `http_sse` | 上游传输协议：`http_sse`（默认）、`auto`（WebSocket 优先，握手失败或超限时回退 HTTP）、`websocket`（仅 WS）。 |
| `websocket_incremental` | `false` | 实验性。仅在同一连接历史完全一致时传新增内容；可省上传，不保证省 token。 |
| `chat_language` | `auto` | 命令回复与错误提示语言（`auto`、`zh-CN`、`en-US`、`ru-RU`、`ja-JP`）；页面语言跟随管理面板。 |
| `image_enabled` | `false` | 开启 GPT Image 对话生图、改图与 `/draw` 命令。 |
| `image_account` | 留空 | 指定允许生图的账号 ID；留空时跟随当前对话使用的账号。 |

- 日常使用保持默认 `http_sse` 即可；若代理经常中断长时间 HTTP 流，可尝试 `auto`（WebSocket 需要代理支持 HTTP 协议升级，SOCKS 代理在自动模式下沿用 HTTP）。
- 长时间推理请留意 Provider 的 `timeout`：HTTP 按读取数据间隔计时，WebSocket 按应用消息间隔计时，心跳不会重置后者。
- 详见[传输设计](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/upstream-transport.md)与[测试结果](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/transport-results.md)。

<details>
<summary>传输、连接复用与重试细节</summary>

- **同账号连接复用**：同一账号来源的多个 Provider 可复用空闲 HTTP 连接。切换模型时，如果上次响应已读完且连接仍有效，可省去重新建连时间。每个 Provider 的 Cookie 与自定义请求头各自独立；不同账号、代理或新旧凭证之间不会共用连接。
- **WebSocket 大小限制缓存**：在 `auto` 模式下，若上游声明了 WebSocket 大小上限，或在创建响应前明确拒绝了过大的消息，插件会在内存中记住该来源的限制 10 分钟。超限请求直接走 HTTP，短问与较小的增量请求仍可复用 WebSocket；更换凭证或配置的代理后会重新判断。
- **重放与回退保护**：正在生成的请求断线后不会无条件重发。工具参数已经交给观察者或上游工具已启动后，插件不会自动重发该请求。在支持插件回退保护的 AstrBot 中，非流式模式也会阻止备用模型重发交付状态不明的请求；普通请求被明确拒绝时仍可回退。若运行器不支持该保护，请使用流式模式或关闭跨模型回退。
- **长推理超时**：实测曾出现超过 150 秒没有应用事件的正常生成。工具执行另有独立时限。

</details>

## 常见问题

### 没检测到本地 Codex 登录？

插件默认读取 `$CODEX_HOME/auth.json` 或 `~/.codex/auth.json`，也可在 `codex_auth_path` 中指定完整路径（AstrBot 需有该文件的读权限及所在目录的写权限，以便自动刷新凭据）。无 `auth.json` 时请改用设备码登录。

### AstrBot 运行在 Docker 或远程服务器上？

推荐直接使用设备码登录，服务器无需安装 Node.js 或 Codex CLI。若需复用宿主机 Codex 登录，请将整个凭据目录以可写权限挂载到容器内，并在 `codex_auth_path` 中填写容器内 `auth.json` 路径。

### 需要配置代理？

可在 **Providers → 页面底部「网络代理」** 或 **插件设置 → 代理模式** 中配置（两者共用同一份配置，不影响 AstrBot 全局代理）：

- **跟随现有配置**（默认）：按账号 → **OpenAI Subscribe** 来源（高级配置 → 代理地址）→ 环境代理顺序查找；WebUI 新增账号时从来源代理开始。
- **自定义代理**：填写完整 HTTP/HTTPS 地址（如 `http://127.0.0.1:7890`），覆盖以上三处；留空或无效时不会回退直连。
- **强制直连**：忽略所有代理设置；切回跟随模式即可恢复。

**补充说明**：

- Providers 中保存后立即对新请求生效，进行中的请求与设备码登录沿用原路由；页面不回显已保存的地址（留空沿用、输入新值替换、切换模式保留）。设备码获取失败时可直接在登录弹窗中打开网络代理。
- 仅作用于插件自身请求（设备码登录、凭据刷新、额度与模型查询、对话、生图、版本检查）；浏览器授权页使用浏览器自身网络。Docker 中 `127.0.0.1` 指容器本身。
- 若报错 `unsupported_country_region_territory`，说明出口 IP 地区或账号受 OpenAI 限制。

## 安全与说明

- **凭据与备份**：设备码凭据加密存储在 `data/cmd_config.json`，密钥位于 `data/plugin_data/astrbot_plugin_openai_oauth/credential.key`（可用 `OPENAI_OAUTH_CREDENTIAL_KEY_FILE` 自定义路径）。备份或迁移时请一并保留密钥文件。
- **访问安全**：公网访问 AstrBot Dashboard 请使用 HTTPS、VPN 或 SSH 隧道。
- **使用条款**：请仅使用本人账号并遵守 OpenAI 服务条款。本插件基于 Codex 客户端接口实现，非 OpenAI 官方公开 API，可能随上游策略变化而受限。

## 开发与许可证

- [开发说明](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/development.md)：项目结构、本地测试、兼容性守卫与发布流程。
- [接口与路由说明](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/provider-routing-api.md)：单源存储、WebUI 接口、启用/停用、响应速度与自动回退规则。
- [上游传输设计](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/upstream-transport.md)：HTTP/1.1 SSE、WebSocket、连接复用、增量上下文及外部实现对照。
- [传输实测结果](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/transport-results.md)：协议对照基准测试数据与结论。

部分实现参考了 [yetone/magpie](https://github.com/yetone/magpie)，在此致谢。

本项目采用 [AGPL-3.0](LICENSE) 许可证。
