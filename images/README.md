# README screenshots

| File | Locale | Purpose |
| --- | --- | --- |
| `providers-overview-zh.webp` | `zh-CN` | Expanded account allowance panels showing settings and enable controls. |
| `providers-overview-en.webp` | `en-US` | Expanded account allowance panels showing settings and enable controls. |
| `provider-settings-zh.webp` | `zh-CN` | Device-account settings dialog with Automatic fallback selected (unsaved). |
| `provider-settings-en.webp` | `en-US` | Device-account settings dialog with Automatic fallback selected (unsaved). |
| `enable-device-code-auth-codex-zh.webp` | `zh-CN` | Reference screenshot showing the ChatGPT device-code authorization toggle. |
| `enable-device-code-auth-codex.webp` | `en-US` | Reference screenshot showing the ChatGPT device-code authorization toggle. |
| `reasoning-effort-preset-zh.webp` | `zh-CN` | Reference screenshot showing where to set default Reasoning Effort on a model. |
| `reasoning-effort-preset-en.webp` | `en-US` | Reference screenshot showing where to set default Reasoning Effort on a model. |

The `providers-overview-*` and `provider-settings-*` images are headless Chrome captures of `views/providers/` (`1024 × 800` viewport, `2×` scale, light theme, `zh-CN` / `en-US`, cropped to `.account-center` and `#settings-dialog`) backed by a local bridge fixture with synthetic accounts (`codex@example.com` Plus and `backup@example.com` Pro). Refresh both locales when updating, and never include real account data or device codes.

The device-authorization and reasoning-effort images are reference screenshots for those setup steps; exact appearance varies by AstrBot and ChatGPT version.
