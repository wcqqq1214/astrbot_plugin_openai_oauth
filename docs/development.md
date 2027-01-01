# Development

## Project layout

`main.py` holds the AstrBot entry point, lifecycle hooks, and command registration. The implementation lives in `src/`:

- `runtime.py`: shared configuration, compatibility validation, and credential coordinator setup.
- `provider.py`: AstrBot provider adapter, retry handling, account routing, and stream orchestration.
- `codex_request.py`, `codex_stream.py`: shape Responses requests and consume the same events from SSE and WebSocket.
- `transport_pool.py`, `codex_socket.py`, `continuation.py`: manage account-scoped HTTP connections, provider-local clients, exclusive WebSocket leases, and exact context matching. See the [transport design](upstream-transport.md), [benchmark results](transport-results.md), and [benchmark guide](../tests/transport_bench/README.md).
- `codex_search.py`, `scoped_search.py`, `chatui_citations.py`, `bot_citations.py`: native `web_search` call tracking, image search and per-query search filters, ChatUI inline source cards, image-generation loading indicator, duplicate-link collapsing, and platform-adaptive bot citations (inline links, action-row buttons, or trailing source lists).
- `oauth.py`, `login.py`: OAuth constants/requests, background npm Codex CLI version discovery, device-login sessions, and task cleanup.
- `web_api.py`: authenticated WebUI endpoints under `/astrbot_plugin_openai_oauth/`, including shared feature toggles and plugin-scoped proxy settings.
- `usage.py`, `effort.py`, `messages.py`: allowance queries and passive response quota windows, per-session reasoning overrides, and localized chat replies.
- `image_generation.py`, `image_input.py`, `chatui_images.py`, `astrbot_image_bridge.py`: GPT Image generation and reference image editing (`codex_edit_image`), oversized input image resizing, ChatUI image attachment/edit continuity, and optional AstrBot image hooks.
- `media_input.py`, `video_input.py`: native audio normalization and request-time expansion for audio-capable models, plus on-demand `codex_video_view` metadata, frame, and audio sampling via `ffmpeg`/`ffprobe` on verified current-turn attachments.
- `credential_store.py`, `credential_seal.py`, `local_codex.py`, `provider_registry.py`, `provider_routing.py`: credential coordination, plugin proxy override resolution, Fernet sealing, local Codex sync, account registry/migration, and routing budgets.
- `source_editor.py`, `model_editor.py`: AstrBot source-write guard and model-account selector hooks.

WebUI assets live under `views/providers/` (account management page and Network proxy dialog; translations in `strings.js`) and `views/image_progress/` (ChatUI image-generation progress card). See [the routing & API guide](provider-routing-api.md) for endpoint and dispatch details, and [screenshot notes](../images/README.md) for README capture setup.

## Streaming tool arguments

An extension can opt in to previews for its own active tool in `on_llm_request`.
Check the issuing provider, the tool owner, the event's permissions and the
destination before subscribing. Assign the returned set to this request only.

```python
observe = getattr(provider, "with_tool_argument_observer", None)
if callable(observe):
    request.func_tool = observe(request.func_tool, tool, on_delta)
```

The synchronous `on_delta(token, fragment)` callback receives untrusted JSON
fragments. The opaque token is unique to each call in each stream attempt.
Keep parsing bounded, validate complete fields, and discard state when the run
ends. Return `True` to let scheduled display work run at a boundary. Avoid
blocking I/O, logging arguments or executing the tool inside a callback.

Observation requires unambiguous item IDs and the original tool object. Request-scoped dynamic tool sets and observers are preserved when the plugin adds scoped search or video tools. A provider switch, replaced tool, missing deltas or an observer error may leave the preview incomplete. Always handle the actual tool call independently. AstrBot owns validation hooks, final permissions and execution.

Optionally pass `on_sources(call_id, urls)` when registering an observer to receive public URLs cited or consulted by hosted `web_search` for a single completed tool decision (excluding search queries and raw responses). When a source observer is active, the plugin requests `web_search_call.action.sources` and strips private inline citation handles (`\ue200cite\ue202...\ue201`) from plain streaming text deltas. Return `True` from `on_sources` if the view renders its own bibliography so the plain streaming footer is omitted for that decision; the completed response still carries the sources.

The first nonempty fragment delivered to an active observer blocks automatic
replay, even if that callback raises. Merely assembling a local function's
arguments does not execute the tool. Before delivery, explicit upstream
failures remain eligible for normal retry and account routing. Hosted tool
activity and uncertain WebSocket delivery still block replay. Quota exhaustion
is recorded independently so the next request can use an available account.

On interruption before any public output, streaming clients receive one
error chunk followed by a terminal error carrying the same text. Render the
text once. On compatible non-streaming runners, the plugin marks uncertain
delivery on the final error and restores the chunk signal only during fallback
selection. Ordinary errors remain eligible for fallback.

## Local checks

The plugin's `uv` environment contains development dependencies only. AstrBot supplies `httpx`, `aiohttp`, the OpenAI SDK, `cryptography`, and Pillow at runtime, so `requirements.txt` and `pyproject.toml` keep additional runtime dependencies empty.

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run python tests/run_unit_tests.py
uv run mypy
node tests/view_test.mjs
```

- `tests/run_unit_tests.py` runs without an AstrBot checkout (blocks `astrbot` imports, isolates temporary credential paths) and executes `tests/credential_store_test.py` plus `tests/unit/`.
- `uv run mypy` checks the framework-free core modules listed in `pyproject.toml` with `check_untyped_defs = true` and `follow_imports = "skip"`.
- `node tests/view_test.mjs` runs Plugin View frontend regressions.

Run the full integration suite with a local AstrBot checkout's virtualenv:

```sh
/path/to/AstrBot/.venv/bin/python tests/run_tests.py
```

By default, this looks for `../AstrBot`; set `ASTRBOT_ROOT=/path/to/AstrBot` otherwise. Tests use isolated fixtures rather than real user accounts or an installed plugin copy. Follow [AGENTS.md](../AGENTS.md) for repo conventions.

## AstrBot compatibility guard

Before registering metadata or WebUI routes, startup validates `CONFIG_METADATA_2` provider fields and the async `ProviderConfigService.upsert_provider_source(service, source_id, config)` signature (`src/source_editor.py`). Runtime bridges for image hooks (`src/astrbot_image_bridge.py`) and ChatUI citations (`src/chatui_citations.py`) are optional and degrade safely.

- **On critical failure**: startup aborts, account operations return HTTP 503 `incompatible_astrbot`, and a fail-closed blocker replaces `upsert_provider_source` for that config instance (blocking only subscription writes if the signature is still recognizable, or all writes on that config instance otherwise). A subsequent reload on a compatible AstrBot version restores the normal guard; if `ProviderConfigService` cannot be imported or patched, startup still fails and logs that protection is unavailable.
- **At runtime write boundaries**: if startup failed, queued registry mutations roll back in-memory changes, and credential persistence and token refreshes abort before modifying the source or dispatching.

## CI and releases

### Continuous integration

- PRs and pushes to `main` run lint, unit tests, mypy, Plugin View tests, version consistency checks, and the integration suite against the declared minimum and newest verified AstrBot releases (`.github/workflows/test.yml`; update the newest version there when a newer AstrBot release passes).
- A weekly schedule tests AstrBot `latest` and runs `codex-release` (also runnable manually) to detect drift against the latest stable `openai/codex` release. Drift or fetch errors fail the job to alert maintainers without altering constants; verify protocol compatibility, offline model fallbacks, and the image model before bumping the built-in version.
- Dependabot checks pinned GitHub Actions and `uv` dev dependencies weekly.

### Publishing a release

Pushing to `main` runs tests without publishing. To cut a release:

1. Bump the version in `metadata.yaml`, `pyproject.toml`, `main.py`, and both README badges, then run `uv lock`.
2. Add a bilingual `## [vX.Y.Z]` section to `CHANGELOG.md` (Chinese first, then English) and keep `.astrbot-plugin/i18n/` aligned with `metadata.yaml` if descriptions changed.
3. Verify `uv run python .github/scripts/release_check.py versions`, local checks, and CI on the target commit.
4. Create and push the `vX.Y.Z` tag (local tags do not trigger releases).

The release workflow validates the tag and `CHANGELOG.md` entry, packages runtime files per `.gitattributes`, and publishes the GitHub release using that changelog section.
