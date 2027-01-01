<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/logo.webp" alt="OpenAI Subscribe" width="200">
</p>

<h1 align="center">OpenAI Subscription Sign-in</h1>

<p align="center">
  Chat, generate images, search the web, and analyze audio & video in AstrBot with your ChatGPT subscription—no API key needed.
</p>

<p align="center">
  <a href="https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/releases/tag/v2.12.13"><img src="https://img.shields.io/badge/version-2.12.13-10A37F?style=flat-square&logo=openai&logoColor=white" alt="Version 2.12.13"></a>
  <a href="https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/wcqqq1214/astrbot_plugin_openai_oauth/test.yml?branch=main&style=flat-square&logo=githubactions&logoColor=white&label=tests" alt="Tests"></a>
  <a href="https://github.com/AstrBotDevs/AstrBot"><img src="https://img.shields.io/badge/AstrBot-%E2%89%A54.27.1-0EA5E9?style=flat-square" alt="AstrBot ≥ 4.27.1"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-%E2%89%A53.12-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python ≥ 3.12"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-64748B?style=flat-square" alt="License: AGPL-3.0"></a>
</p>

<p align="center">
  <img src="https://count.getloli.com/get/@astrbot_plugin_openai_oauth?theme=moebooru" alt="Repository visitor counter">
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#accounts-and-quotas">Accounts & Quotas</a> ·
  <a href="#native-audio-and-on-demand-video-analysis">Audio & Video</a> ·
  <a href="#gpt-image-and-image-inputs">Images</a> ·
  <a href="#native-web-search">Native Web Search</a> ·
  <a href="#commands-and-reasoning-effort">Commands & Effort</a> ·
  <a href="#plugin-settings">Plugin Settings</a> ·
  <a href="#faq">FAQ</a>
</p>

---

Uses the Codex quota included with your ChatGPT subscription rather than an OpenAI API balance. Requires **AstrBot 4.27.1+** and a ChatGPT account with Codex access.

> [!NOTE]
> **[What's new in v2.12.13](CHANGELOG.md)**: Hides internal citation handles and duplicate footers when a tool takes responsibility for displaying its sources.

## Quick start

### Option 1: Reuse a local Codex login

If Codex CLI and AstrBot run on the same machine, the plugin reads your local login automatically. Select **OpenAI Subscribe** in AstrBot's model settings and add a model.

### Option 2: Sign in with a device code (multi-account)

1. In ChatGPT **Settings → Security and login**, turn on **Enable device code authorization for Codex**.
2. Open **Plugin Views → providers** on the plugin detail page and click **Add account → Get device code**.
3. Open the verification link in your browser and enter the device code; once authorized, add models under **OpenAI Subscribe** in AstrBot's model settings.

<details>
<summary>Where to find the ChatGPT device-code switch</summary>

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/enable-device-code-auth-codex.webp" alt="Enable Codex device-code authorization">
</p>

</details>

> [!IMPORTANT]
> You can add multiple independent accounts without overwriting existing logins. Enter device codes only on OpenAI's official verification page.

## Accounts and quotas

Manage all accounts under **Plugin Views → providers**:

- **Check quotas**: Click any account row to expand its quota windows (multiple rows can stay open and auto-refresh every 30 seconds while visible).
- **Edit or disable**: Click the gear icon to rename an account, change routing, set response speed, or reauthorize/remove device-code accounts. Use the toggle on the right to enable or disable an account.
- **Response speed**: Use **Response speed** in the gear menu to set a preferred tier per account (**Standard** / **Fast** / **Ultrafast**). It automatically steps down when a model doesn't support a higher tier; faster tiers may increase quota usage.
- **Default account & model bindings**: With multiple accounts, use the gear menu to **Set as default**, or bind individual models to a specific account under **Account** in AstrBot's model settings.
- **Automatic fallback**: Switch routing to **Automatic fallback** in the gear menu to try other enabled accounts in list order when the current account hits a quota limit, login expiry, or transient network error. Once a reply starts streaming text or tool calls, it will not switch mid-turn.

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/providers-overview-en.webp" alt="Account quota panels">
  <br>
  <sub>Follows AstrBot's language and theme colors (Chinese, English, Russian, and Japanese).</sub>
</p>

<details>
<summary>Account settings dialog</summary>

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/provider-settings-en.webp" alt="Choose automatic fallback in account settings">
</p>

</details>

## Native audio and on-demand video analysis

Choose **GPT-6.3 Astra** in AstrBot's **OpenAI Subscribe** model settings and enable audio input. Video analysis also requires image input, tool use, and both `ffmpeg` and `ffprobe` on the AstrBot process `PATH`. GPT Image generation can stay off.

- **Audio**: Send a voice message or audio attachment (e.g., *"What is playing in the background when the second speaker starts?"*). The model receives the recording directly. If transcription is enabled on the platform, keep the original audio attached.
- **Video**: Attach or quote a video (e.g., *"Summarize this clip, then check whether the narration matches the screen from 12 to 18 seconds."*). In AstrBot's native agent, the model can call `codex_video_view` to inspect metadata, sample frames, or read the audio track. AstrBot decodes the video locally and sends the selected frames and audio to Codex. The tool accepts only real attachments from the current turn, never paths from chat text; quote or attach the video again to reread it in a later turn.
- **Limits**: Each read returns up to 12 frames and 60 seconds of audio; each turn allows up to 8 media results totaling 24 MiB after encoding. Sampling can miss fast action—ask for a shorter interval to inspect details. Repeated reads consume additional subscription quota.

## GPT Image and image inputs

Oversized input images are resized automatically for Codex (2048 px max edge by default, 6000 px for original detail) without altering original attachments or chat history—even when GPT Image generation is off.

Enable **GPT Image generation** under **Plugin Views → providers** or in the plugin settings (off by default) to unlock:

- **In-chat generation**: Describe an image in chat (e.g., *"Draw a portrait poster of Manhattan on a rainy night, with space at the top"*), and the model will generate and send it automatically.
- **Image editing**: Attach a reference image with instructions (e.g., *"Keep the composition and change the background to a sunny street in Tokyo"*), or ask in ChatUI to edit the most recent image generated by the assistant.
- **Direct `/draw` command**: Send `/draw <prompt>` to generate an image directly using the conversation's active account.

## Native web search

Enable **Native web search** under **Plugin Views → providers** (off by default) to use Codex's built-in web search without extra search services or API keys:

- **Citations**: ChatUI shows search queries, clickable inline citation cards, and a **Sources** summary. Bot platforms show numbered markers (`〔1〕`) with links or source buttons.
- **Image search & scoping**: Use natural language to search for web images or narrow search scope:
  - *"Find a few night photos of Tokyo Tower"* (returns original image links and source pages; *"Draw Tokyo Tower at night"* uses GPT Image generation)
  - *"Only search docs.python.org for the official pathlib documentation"*
  - *"Find Python updates from the last 7 days and exclude example.com"*

## Commands and reasoning effort

`/usage` and `/draw` are available to all users; `/openai_login` and `/effort` require administrator permissions.

| Command | Access | Description |
| --- | --- | --- |
| `/usage` | All users | Show remaining quota for the account bound to the current model. |
| `/draw <prompt>` | All users | Generate an image with the conversation's active account (requires GPT Image). |
| `/openai_login` | Admin | Start a device-code login in an admin private chat. |
| `/openai_login cancel` | Admin | Cancel a pending login in the current private chat. |
| `/effort` | Admin | View the current conversation's reasoning effort and supported levels. |
| `/effort <level>` | Admin | Set reasoning effort for the current conversation (e.g. `/effort high`). |
| `/effort default` | Admin | Restore the model's default reasoning effort. |

Supported levels: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` (model-dependent). To set a persistent model default, enter a value under **Custom request body parameters → Reasoning Effort** in the model settings.

<details>
<summary>Where to set the model default</summary>

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/reasoning-effort-preset-en.webp" alt="Set Reasoning Effort">
</p>

</details>

## Plugin settings

Existing configurations need no migration. Reload the plugin after changing `codex_auth_path`, `proxy_mode`, `proxy`, or `chat_language` (saving via **Providers → Network proxy** applies to new requests immediately).

| Setting | Default | Description |
| --- | --- | --- |
| `codex_auth_path` | *(empty)* | Path to local Codex `auth.json`. Defaults to `$CODEX_HOME/auth.json` or `~/.codex/auth.json`. |
| `proxy_mode` | `inherit` | Plugin proxy mode: `inherit` (existing settings), `custom` (custom URL), or `direct` (no proxy). |
| `proxy` | *(empty)* | Full HTTP/HTTPS proxy URL for `custom` mode. Empty or invalid URLs block requests instead of falling back to direct. |
| `upstream_transport` | `http_sse` | Upstream transport: `http_sse` (default), `auto` (prefer WebSocket, fallback to HTTP on upgrade failure or oversized requests), or `websocket`. |
| `websocket_incremental` | `false` | Experimental. Sends only new input when history matches on the same connection. Cuts uploads, not guaranteed to cut tokens. |
| `chat_language` | `auto` | Language for command replies and chat errors (`auto`, `zh-CN`, `en-US`, `ru-RU`, `ja-JP`); the page follows the dashboard language. |
| `image_enabled` | `false` | Enable in-chat GPT Image generation, image editing, and `/draw`. |
| `image_account` | *(empty)* | Restrict image generation to a specific account ID; blank follows the active chat account. |

- Keep the default `http_sse` for routine use. Try `auto` if a proxy frequently interrupts long HTTP streams (WebSocket requires a working HTTP upgrade, and `auto` keeps SOCKS traffic on HTTP).
- For long reasoning runs, check the provider's `timeout`: HTTP measures inactivity between reads, while WebSocket measures time between application messages—heartbeats do not reset the latter.
- See the [transport design](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/upstream-transport.md) and [measurements](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/transport-results.md) (in Chinese).

<details>
<summary>Transport details: connection reuse, size limits, and replay protection</summary>

- **Same-account HTTP connection reuse**: Providers using the same account source can reuse idle HTTP connections. Switching models skips connection setup when the previous response was fully read and the connection remains valid. Each provider keeps its own cookies and custom headers; different accounts, proxies, and credential revisions use separate connections.
- **WebSocket size-limit cache**: In `auto` mode, an advertised WebSocket size limit or an explicit size rejection before response creation is remembered in memory for that account source for 10 minutes. Oversized requests go directly over HTTP, while smaller requests and incremental turns can still reuse WebSockets. Changing credentials or the configured proxy clears the limit.
- **Replay & fallback protection**: The plugin does not unconditionally resend an interrupted generation. After an observer receives tool arguments or a hosted tool starts, the plugin will not automatically resend the request. On compatible AstrBot runners, it also blocks non-streaming fallback when delivery is uncertain, while explicit request rejections remain eligible for fallback. If your runner lacks this protection, use streaming or disable cross-model fallback.
- **Long-reasoning timeouts**: One successful test had a gap of over 150 seconds between application events. Tool execution has its own timeout.

</details>

## FAQ

### Local Codex login not detected?

The plugin checks `$CODEX_HOME/auth.json` and `~/.codex/auth.json` by default, or the path in `codex_auth_path` (AstrBot needs read access to the file and write access to its directory for token refresh). If you don't have an `auth.json` file, use device-code login instead.

### Running AstrBot in Docker or on a remote server?

Use device-code login—no Node.js or Codex CLI installation is required on the server. To reuse a host Codex login in Docker, mount the entire credentials directory with write access and set `codex_auth_path` to the container path of `auth.json`.

### Need a proxy?

Configure it under **Providers → Network proxy** (footer) or **Plugin settings → Proxy mode**. Both edit the same settings without changing AstrBot's global proxy:

- **Inherit** *(default)*: Checks account → **OpenAI Subscribe** source (Advanced settings → Proxy URL) → environment in order. New WebUI logins start with the source proxy.
- **Custom proxy**: Overrides all three with a full HTTP/HTTPS URL (e.g. `http://127.0.0.1:7890`). Empty or invalid URLs block requests instead of connecting directly.
- **Direct**: Ignores all proxy settings. Switch back to **Inherit** to restore them.

**Notes**:

- Saving in **Providers** applies immediately to new requests while active requests and device-login sessions keep their original route. Saved URLs are never shown (leave blank to keep, enter a new URL to replace, and switching modes preserves the stored URL). If device login fails, open **Network proxy** directly from the dialog.
- Applies only to plugin requests (device login, token refresh, usage/models, chat, image generation, and version checks); your browser uses its own network for the authorization page. In Docker, `127.0.0.1` refers to the container itself.
- An `unsupported_country_region_territory` error means your exit IP region or account is restricted by OpenAI.

## Security and disclaimer

- **Credentials & backups**: Device-code credentials are encrypted in `data/cmd_config.json` with the key at `data/plugin_data/astrbot_plugin_openai_oauth/credential.key` (or `OPENAI_OAUTH_CREDENTIAL_KEY_FILE`). Keep the key file when backing up or migrating.
- **Dashboard access**: Use HTTPS, a VPN, or an SSH tunnel when exposing the AstrBot Dashboard over a public network.
- **Terms of use**: Use only your own account in accordance with OpenAI's Terms of Service. This plugin is an unofficial integration built on Codex client endpoints and may be affected by upstream changes at any time.

## Development and license

- [Development guide](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/development.md): project layout, local checks, compatibility guard, and release workflow.
- [Provider controls & routing API](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/provider-routing-api.md): single-source storage, WebUI endpoints, enable/disable, response speed, and automatic fallback rules.
- [Upstream transport design](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/upstream-transport.md) *(Chinese)*: HTTP/1.1 SSE, WebSocket, connection reuse, incremental context, and upstream comparisons.
- [Transport benchmark results](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/transport-results.md) *(Chinese)*: protocol benchmark data and findings.

Parts of this plugin were informed by [yetone/magpie](https://github.com/yetone/magpie).

Licensed under [AGPL-3.0](LICENSE).
