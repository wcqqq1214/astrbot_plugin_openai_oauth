# Provider controls and routing API

Reference for the single-source config layout, WebUI API endpoints, enable/disable behavior, feature toggles (`native_web_search`, `image_enabled`), shared proxy settings (`proxy`), per-account `service_tier`, and automatic fallback routing in `astrbot_plugin_openai_oauth`.

All endpoints are mounted under `/astrbot_plugin_openai_oauth/` using AstrBot's authenticated, same-origin dashboard bridge (API-key sessions are rejected). They never accept or return raw OAuth credentials or saved proxy URLs, and all responses set `Cache-Control: no-store`.

| Endpoint | Purpose |
| --- | --- |
| `POST /astrbot_plugin_openai_oauth/providers/list` | List accounts, routing bindings, `native_web_search`, `image_enabled`, and sanitized `proxy` state. |
| `POST /astrbot_plugin_openai_oauth/providers/update` | Rename an account, toggle `enabled`, switch `routing_mode` (`fixed` / `auto`), or set `service_tier` (`standard` / `priority` / `ultrafast`). |
| `POST /astrbot_plugin_openai_oauth/providers/delete` | Delete a device-code account (when not set as default or bound to any model). |
| `POST /astrbot_plugin_openai_oauth/routing/update` | Set the default account or pin/unpin a model's account binding. |
| `POST /astrbot_plugin_openai_oauth/settings/update` | Update one setting: `native_web_search`, `image_enabled`, or `proxy`. |
| `POST /astrbot_plugin_openai_oauth/account/status` | Query sanitized account status for a source ID. |
| `POST /astrbot_plugin_openai_oauth/account/usage` | Fetch live or cached quota windows for a source ID. |
| `POST /astrbot_plugin_openai_oauth/device/start` | Start a new or reauthorization device-code login session. |
| `POST /astrbot_plugin_openai_oauth/device/poll` | Poll the status of an owned device-code login session. |
| `POST /astrbot_plugin_openai_oauth/device/cancel` | Cancel a pending device-code login session before saving begins. |

## Single AstrBot source and account selection

### Storage and sealing

AstrBot stores a single provider source whose ID and type are both `OpenAI Subscribe`, marked with `oauth_gateway: true`. Account state lives inside that source in `data/cmd_config.json` (since AstrBot strips unknown top-level keys on startup):

- `oauth_accounts`: independent account records (`Local Codex` and `device_oauth` accounts).
- `oauth_routing`: holds `default_account_id`, `native_web_search` (boolean, defaults to `false`), and a legacy `models` map (`model_id -> account_id`).
- Gateway `key` stays empty; per-request credentials resolve from the chosen account immediately before dispatch.

Subscription models also expose `oauth_account_id` in AstrBot's model editor (`""` follows default; an account ID pins the model). When present, `oauth_account_id` overrides `oauth_routing.models`; the routing API reads both and keeps `oauth_account_id` synchronized on writes. The default-account badge is always shown in the plugin account list, while the "Set as default" action in the settings menu and the model-editor selector are hidden when fewer than two accounts exist.

Each device account's `key` is sealed at rest as an `enc:v1:` Fernet token using `credential.key` in the plugin data directory (or `OPENAI_OAUTH_CREDENTIAL_KEY_FILE`). Plaintext credentials from older versions are sealed once at startup.

### Migration and source guard

On first consolidation, legacy `OpenAI Subscribe` sources merge into the gateway: model IDs stay intact, `provider_source_id` rewrites to `OpenAI Subscribe`, former account IDs become preferences, and inherited `timeout` / `custom_extra_body` values are copied onto models unless already overridden. Migration is idempotent and rolls back on save failure. Once consolidated, later upgrades leave saved model and gateway settings untouched (current bindings are mutable and do not trigger inference-setting backfills; any legacy `oauth_routing.inference_settings_migrated` marker is ignored).

Plugin initialization or reload also reloads existing subscription model instances via AstrBot's provider manager so stale credential readers do not survive migration.

The plugin guards `ProviderConfigService.upsert_provider_source` for `OpenAI Subscribe`:

- Preserves `oauth_gateway`, `oauth_accounts`, `oauth_routing`, and empty `key` across full-snapshot Dashboard saves while accepting editable source fields (e.g. the source-level `proxy`, used when plugin `proxy_mode` is `"inherit"`), serialized against account edits and in-flight token refreshes.
- Rejects renaming `OpenAI Subscribe`, changing its adapter type, saving stale pre-migration tabs, or adding extra subscription sources. Migration repairs references to gateways renamed by earlier versions.
- Replaces cleanly without stacking on reload and unhooks on unload; non-subscription sources pass through untouched.

### Routing and gateway settings API

`POST providers/list` returns `{ "providers": [...], "routing": {...}, "settings": {...} }` (keeping historical `providers` / `source_id` names for accounts):

```json
{
  "providers": [...],
  "routing": {
    "default_account_id": "OpenAI Subscribe",
    "models": [{"id": "my-model", "account_id": null}]
  },
  "settings": {
    "native_web_search": false,
    "image_enabled": false,
    "proxy": {"mode": "inherit", "configured": false}
  }
}
```

`POST routing/update`:

- Set default: `{"account_id": "<account-id>"}` (`null` is rejected).
- Pin model: `{"model_id": "<model-id>", "account_id": "<account-id>"}`.
- Follow default: `{"model_id": "<model-id>", "account_id": null}`.

`POST settings/update` (exactly one key per request):

- Toggle native web search: `{"native_web_search": true}` (boolean; returns `{ "status": "success", "settings": { "native_web_search": true } }`).
- Toggle GPT Image generation: `{"image_enabled": true}` (boolean; persists to the AstrBot plugin config and controls `codex_generate_image`, `codex_edit_image`, and `/draw`).
- Update shared proxy mode: `{"proxy": {"mode": "inherit" | "custom" | "direct", "url"?: "http://..."}}`.
  - `url` is only allowed when `mode` is `"custom"`. Omitting `url` preserves the saved address; switching modes preserves it too.
  - Invalid HTTP/HTTPS URLs return HTTP 400 `invalid_proxy`; empty or invalid addresses in `custom` mode do not fall back to direct connections.
  - Responses never include the saved URL—only `{ "mode": "...", "configured": boolean }`. On save failure, in-memory config rolls back and returns HTTP 500 `save_failed`. On success, `coordinator.configure_proxy` applies the change immediately to new requests.

Success returns HTTP 200. Invalid payloads return HTTP 400 without changing config. Error responses always use `{ "status": "error", "message": "<code>" }` (translated by `views/providers/strings.js`).

Selection and setting changes take effect immediately on persistence without reloading AstrBot and are read dynamically on every request, without enabling disabled accounts or changing routing modes. An account cannot be deleted while set as default or bound to a model (`Local Codex` can never be deleted).

## Enable / disable

Account objects returned by `POST providers/list`, `POST providers/update`, and `POST account/status` include `enabled: boolean`, independent of health `status` (`ready`, `cooling`, `not_logged_in`, `reauth_required`, `refreshing`, `degraded`, `invalid`).

`POST providers/update` accepts partial updates (`source_id` plus at least one of `name`, `enabled`, `routing_mode`, `service_tier`):

```json
{"source_id": "OpenAI Subscribe", "enabled": false}
```

Validation and `service_tier` rules:

- `enabled` must be a JSON boolean (`null`, numbers, strings, and unknown keys return HTTP 400).
- `name` requires 1–80 non-whitespace characters.
- `service_tier` accepts `"standard"` (default, omits `service_tier` from outbound Codex chat requests), `"priority"` (Fast), or `"ultrafast"` (Ultrafast). Omitting `service_tier` in a partial update preserves the existing value.
- For `"priority"` and `"ultrafast"`, the plugin resolves the outbound tier per request from the active account's `/codex/models` `service_tiers[].id` capability list (`Ultrafast → Fast → Standard`) without mutating saved config: known-empty `service_tiers: []` omits `service_tier`, while missing/unknown catalog data keeps the configured tier.
- The first accelerated request fetches the active account’s catalog if it has not already been loaded. Faster tiers may increase quota consumption.

HTTP 200 response:

```json
{
  "status": "success",
  "provider": {
    "id": "OpenAI Subscribe",
    "name": "Local Codex",
    "enabled": false,
    "routing_mode": "fixed",
    "service_tier": "standard",
    "credential_mode": "local_codex",
    "credential_source": "local_codex",
    "status": "ready"
  }
}
```

Key rules:

- Disabling keeps credentials, bindings, settings/reauth access, and cooldowns intact (`Local Codex` stays first and cannot be deleted; re-enabling does not clear cooldowns or reauth state).
- In-flight attempts finish; new attempts (including retries) re-check `enabled`.
- All accounts may be disabled (none are implicitly re-enabled), and legacy records missing `enable` default to `true`.
- Persistence failures roll back (dispatch stays on the committed policy while saving), changes apply immediately without restarting the provider manager, and duplicate `enabled` writes are idempotent.
- Independent of AstrBot's per-model enable switch.

## Opt-in automatic fallback

Each account exposes `routing_mode: "fixed" | "auto"` (persisted internally as `oauth_routing_mode`, defaulting to `"fixed"`). The mode belongs to the model's preferred account and does not chain recursively across candidates. Update it via `POST providers/update` (`{"source_id": "...", "routing_mode": "auto"}`).

| Mode | Dispatch |
| --- | --- |
| `fixed` | Uses only the bound account (or default if unbound); fails explicitly if unavailable. |
| `auto` | Tries the bound account first, then remaining enabled, available accounts in `providers/list` order (`Local Codex` first, then saved order). |

Candidate order is resolved at request start, and `enabled` + health are re-checked before every HTTP attempt. There is no round-robin, sticky session, or nested fallback: the next request (including the next tool-loop turn) starts with the preferred account again.

### Failure handling

| Condition | Backend behavior |
| --- | --- |
| Disabled, logged out, reauth required, invalid credentials, or cooling | Skipped in `auto` mode; fails immediately in `fixed` mode. |
| Duplicate account in this request | Skipped (matched by `account_id`, or token identity if absent). |
| Subscription quota exhausted | Marks shared cooldown on that account, then tries next account. |
| Auth rejected (401) | Refreshes once within budget; on second failure/rejection, marks `reauth_required` and tries next account. |
| Network / temporary upstream error | Bounded same-account retries, then tries next account. |
| Ordinary rate limit (non-quota 429) | Tries next account without marking quota cooldown. |
| Configured `service_tier` rejected by upstream (`400`/`403`/`422`/SSE error) | Fails immediately with `ServiceTierUnsupportedError` (account, model, and tier); never downgrades or switches accounts. |
| Invalid request, unsupported model, unclassified error | Fails immediately; never changes model or rotates accounts. |
| Any output already emitted (including reasoning, text, tool arguments delivered to an active observer, or hosted tool activity) | Never replays; emits a final `role="err"` item so AstrBot's outer fallback will not re-run. On compatible non-streaming runners, uncertain delivery is also marked so cross-model fallback is blocked. See [transport design](upstream-transport.md) and [streaming tool arguments](development.md#streaming-tool-arguments). |
| Cancelled | Propagates cancellation with no fallback. |

### Transport, headers, and budgets

Fallback keeps the same model and base body while resolving per-account `service_tier` (stored internally as `oauth_service_tier`) and isolating credentials, `chatgpt-account-id`, `proxy`, `originator`, `User-Agent`, and pooled HTTP transports (replaced when account or proxy changes so cookies never cross accounts). When plugin-level `proxy_mode` is `"custom"` or `"direct"`, it overrides account and source proxies across all accounts.

Preferred-account overrides do not leak across fallback candidates:

- Inherited headers are re-read for the chosen account, and gateway headers apply across accounts.
- `service_tier` is re-applied from the chosen account's setting and catalog, overriding any `service_tier` in model `custom_extra_body` without mutating it.
- Auth and identity headers always come from the active account snapshot.

In `auto` mode, `request_max_retries` (AstrBot default `5`) caps **all inference HTTP attempts** across the request (max 2 attempts per temporary-retry batch; token refreshes do not reset it). Control-plane calls sit outside that counter under a 120s startup deadline, which clears once a response stream opens (allowing long reasoning before the first delta); if a stream fails pre-output, the next candidate gets a fresh 120s window. `fixed` mode keeps its normal per-source retry policy.

When `auto` mode exhausts candidates, `RoutingExhaustedError` reports source IDs and safe reason codes (`disabled`, `cooling`, `reauth_required`, `not_logged_in`, `invalid_credentials`, `duplicate_account`, `temporary`, `rate_limit`, `attempt_limit`), separating `attempt_limit` / `startup_timeout` from `unavailable` without leaking tokens or upstream bodies.

AstrBot's separate model fallback list is untouched and may still run after a pre-output failure. `/usage` always queries the model's bound account. `Local Codex` cooldown/reauth flags stay in memory; device-account cooldowns persist with credentials.

## Client & testing notes

- Lock controls while saving, treat the returned `provider` object as authoritative, and refetch `providers/list` after an ambiguous network failure.
- Verified offline by `tests/provider_routing_test.py` (real OpenAI SDK parsing against fake HTTP transports) inside `tests/run_tests.py`.
