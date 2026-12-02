<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/logo.webp" alt="OpenAI Subscribe" width="200">
</p>

<h1 align="center">OpenAI Subscription Sign-in</h1>

<p align="center">
  Chat, generate images, and search the web in AstrBot with your ChatGPT subscription—no API key needed.
</p>

<p align="center">
  <a href="https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/releases/tag/v2.8.0"><img src="https://img.shields.io/badge/version-2.8.0-10A37F?style=flat-square&logo=openai&logoColor=white" alt="Version 2.8.0"></a>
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
  <a href="#gpt-image-and-image-inputs">Images</a> ·
  <a href="#native-web-search">Native Web Search</a> ·
  <a href="#commands-and-reasoning-effort">Commands & Effort</a> ·
  <a href="#plugin-settings">Plugin Settings</a> ·
  <a href="#faq">FAQ</a>
</p>

---

Uses the Codex quota included with your ChatGPT subscription rather than an OpenAI API balance. Requires **AstrBot 4.27.1+** and a ChatGPT account with Codex access.

## Quick start

### Option 1: Reuse a local Codex login

If Codex CLI and AstrBot run on the same machine, the plugin reads your local login automatically. Select **OpenAI Subscribe** in AstrBot's model settings and add a model.

### Option 2: Sign in with a device code (multi-account)

1. In ChatGPT **Settings → Security and login**, turn on **Enable device code authorization for Codex**.
2. Open **Plugin Views → providers** on the plugin detail page and click **Add account → Get device code**.
3. Open the verification link in your browser, enter the device code, and then add models under **OpenAI Subscribe** in AstrBot's model settings.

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
- **Response speed**: Use the **Response speed** selector in the gear menu to set a per-account preferred tier: **Standard** (default, omits `service_tier`), **Fast** (`priority`), or **Ultrafast** (`ultrafast`). The plugin adapts per request using that account's model catalog in `Ultrafast → Fast → Standard` order when a model does not list the higher tier, and keeps the selected tier if the catalog is unknown (without altering saved account settings; faster tiers may increase quota usage). This setting is the sole effective source of `service_tier` for Codex chat requests, overriding any `service_tier` in a legacy model's custom request body while preserving model configs and `reasoning.effort` / `/effort`. If upstream explicitly rejects the sent tier, the plugin surfaces an error without retrying at a lower tier or switching accounts.
- **Default account & model bindings**: With multiple accounts, use the gear menu to **Set as default**, or bind individual models to a specific account under **Account** in AstrBot's model settings.
- **Automatic fallback**: Switch routing to **Automatic fallback** in the gear menu to try other enabled accounts in list order when the current account hits a quota limit, login expiry, or transient network error (applying the selected fallback account's own response speed). Once a reply starts streaming text or tool calls, it will not switch mid-turn.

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

## GPT Image and image inputs

Enable **GPT Image generation** under **Plugin Views → providers** or in the plugin settings (off by default):

- **In-chat generation**: Describe an image in chat (e.g., *"Draw a portrait poster of Manhattan on a rainy night, with space at the top"*) and the model will generate and send the image automatically.
- **Image editing**: Attach a reference image with instructions (e.g., *"Keep the composition and change the background to a sunny street in Tokyo"*), or ask in ChatUI to edit the most recent image generated by the assistant.
- **Direct `/draw` command**: Send `/draw <prompt>` to generate an image directly using the conversation's active account.
- **Automatic input resizing**: Oversized input images are resized automatically for Codex (2048 px max edge by default, 6000 px for original detail) without altering original attachments or chat history.

## Native web search

Enable **Native web search** under **Plugin Views → providers** (off by default) to use Codex's built-in web search without extra API keys:

- **Citations**: ChatUI shows search queries, clickable inline citation cards, and a **Sources** summary. Bot platforms show numbered markers (`〔1〕`) with links or source buttons.
- **Image search & scoping**: Use natural language to search for web images or narrow search scope:
  - *"Find a few night photos of Tokyo Tower or Times Square in New York"* (returns original image links and source pages, whereas *"Draw Tokyo Tower at night"* uses GPT Image generation)
  - *"Only search docs.python.org for the official pathlib documentation"*
  - *"Find Python updates from the last 7 days and exclude example.com"*

## Commands and reasoning effort

`/openai_login` and `/effort` require administrator permissions.

| Command | Description |
| --- | --- |
| `/usage` | Show remaining quota for the account bound to the current model. |
| `/openai_login` | Start a device-code login in an admin private chat. |
| `/openai_login cancel` | Cancel a pending login in the current private chat. |
| `/effort` | View the current conversation's reasoning effort and supported levels. |
| `/effort <level>` | Set reasoning effort for the current conversation (e.g. `/effort high`). |
| `/effort default` | Restore the model's default reasoning effort. |

Supported levels: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` (model-dependent). To set a persistent model default, enter a value under **Custom request body parameters → Reasoning Effort** in the model settings.

<details>
<summary>Where to set the model default</summary>

<p align="center">
  <img src="https://raw.githubusercontent.com/wcqqq1214/astrbot_plugin_openai_oauth/main/images/reasoning-effort-preset-en.webp" alt="Set Reasoning Effort">
</p>

</details>

## Plugin settings

| Setting | Default | Description |
| --- | --- | --- |
| `codex_auth_path` | *(empty)* | Path to local Codex `auth.json`. Defaults to `$CODEX_HOME/auth.json` or `~/.codex/auth.json`. |
| `chat_language` | `auto` | Language for command replies and chat errors (`auto`, `zh-CN`, `en-US`, `ru-RU`, `ja-JP`). |
| `image_enabled` | `false` | Enable in-chat GPT Image generation, image editing, and `/draw`. |
| `image_account` | *(empty)* | Restrict image generation to a specific account ID. Blank follows the active chat account. |

## FAQ

### Local Codex login not detected?

The plugin checks `$CODEX_HOME/auth.json` and `~/.codex/auth.json` by default, or the path in `codex_auth_path` (AstrBot needs read access to the file and write access to its directory for token refresh). If you don't have an `auth.json` file, use device-code login instead.

### Running AstrBot in Docker or on a remote server?

Use device-code login—no Node.js or Codex CLI installation is required on the server. To reuse a host Codex login in Docker, mount the entire credentials directory with write access and set `codex_auth_path` to the container path of `auth.json`.

### Need a proxy?

Set `proxy` on the **OpenAI Subscribe** source, or configure `HTTP_PROXY` / `HTTPS_PROXY` environment variables. An `unsupported_country_region_territory` error means your exit IP region or account is restricted by OpenAI.

## Security and disclaimer

- **Credentials & backups**: Device-code credentials are encrypted in `data/cmd_config.json` with the key at `data/plugin_data/astrbot_plugin_openai_oauth/credential.key` (or `OPENAI_OAUTH_CREDENTIAL_KEY_FILE`). Keep the key file when backing up or migrating.
- **Dashboard access**: Use HTTPS, a VPN, or an SSH tunnel when exposing the AstrBot Dashboard over a public network.
- **Terms of use**: Use only your own account in accordance with OpenAI's Terms of Service. This plugin is an unofficial integration built on Codex client endpoints and may be affected by upstream changes at any time.

## Development and license

See the [development guide](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/development.md) for testing and release workflows, and the [API guide](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth/blob/main/docs/provider-routing-api.md) for routing rules and WebUI endpoints.

Licensed under [AGPL-3.0](LICENSE).
