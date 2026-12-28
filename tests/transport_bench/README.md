# Responses transport experiments

The [study](../../docs/transport-results.md) and [design notes](../../docs/upstream-transport.md) describe the measured sample and runtime behavior. This directory is excluded from the plugin archive. The integration suite checks timing and socket reuse against a loopback fixture. Live collection always requires an explicit opt-in.

## Inspect a result without credentials

Open `index.html` from the results archive locally. The page embeds the data, runs without a server and offers per-turn JSON and filtered CSV downloads. The full tables include additional per-request metrics, matching decisions and local controls.

From the original plugin root, regenerate the tables and page from the exported JSON using Python 3.12. This command requires neither AstrBot nor a Codex login.

```sh
uv run python tests/transport_bench/analyze.py \
  --from-report dist/transport-v2.12.0/report.json --require-matrix \
  --output dist/rebuilt
uv run python tests/transport_bench/analyze.py \
  --from-report dist/rebuilt/report.json --require-matrix \
  --output dist/verified
cmp dist/rebuilt/report.json dist/verified/report.json
```

Rebuilding a historical export adds stages that can be recovered from recorded timestamps. Missing boundaries stay empty. The default build uses system fonts. The delivered page also embeds Public Sans under the included OFL. To bundle a local font, use `--font DIRECTORY` with a self-contained `font.css` and its `OFL.txt`. Only use trusted local styles and licenses.

## Request timing

The benchmark follows [Magpie's distinction between first content and first text](https://github.com/yetone/magpie/blob/af228b07bf8f6ae08b4e48db91bbdce8d60a2a7d/internal/gateway/ttft.go#L537-L558). It also measures delivery to AstrBot and HTTP teardown. The probes run only in the benchmark process. Every clock below is monotonic and relative to one request, in milliseconds.

| Clock | Observation |
| --- | --- |
| `dispatches`, `sends` | Application send attempts and completed body writes. A failed TCP connection, CONNECT, TLS handshake or body write never counts as a completed send. |
| `connect_ms`, `proxy_tls_ms`, `proxy_connect_ms`, `proxy_status` | HTTP TCP setup, optional outer HTTPS proxy handshake, tunnel request through its response headers and the proxy's status. The TCP span may include DNS. |
| `tls_ms`, `headers_ms`, `status` | Duration of a completed target TLS handshake, timestamp of the POST response headers and application response code. No target TLS sample is recorded for a failed handshake or reused connection. |
| `http_dispatch_ms`, `dispatch_to_sent_ms` | HTTPX send entry, then elapsed time until the POST body write completes. This span includes pool acquisition and any connection setup. |
| `sent_to_headers_ms`, `headers_to_text_ms`, `text_to_provider_ms` | Body write to POST response headers, headers to first decoded nonblank text, then text to first Provider text callback. Network, proxy and upstream work overlap. Tool arguments and reasoning do not substitute for text. |
| `sent_ms`, `created_ms` | Request body handed to the transport, then decoded `response.created`. Neither measures server queue time directly. |
| `first_item_ms`, `first_reasoning_item_ms` | First output item and first reasoning item. An empty message or reasoning item alone does not count as content. |
| `first_content_ms` | First nonblank text, refusal, reasoning, argument or custom tool input delta, or the start of a function or custom tool call. |
| `first_reasoning_ms`, `first_tool_ms` | First nonblank reasoning delta and first function or custom tool declaration. No reasoning text or arguments are stored. |
| `first_text_ms`, `first_args_ms`, `useful_ms` | First nonblank text and function argument deltas at decode. The earlier of these two retains the historical definition of useful output. |
| `provider_text_ms`, `provider_args_ms`, `provider_ms` | First nonblank text delivered by the Provider, first argument callback and the earlier of the two. These measure callback delivery, before any UI rendering. |
| `terminal_network_ms`, `terminal_ms` | Last user-space read associated with the terminal event, then terminal decode. The same read can contain many earlier deltas. |
| `drain_start_ms`, `http_eof_ms`, `drain_end_ms`, `elapsed_ms` | Start of the SDK drain, normal exhaustion of HTTPX's raw iterator, end of drain including SDK cleanup and end of the request. An expired drain may have no EOF. Skipped drains and WebSockets have no drain duration. |

From v2.12.3 the HTTPX probe distinguishes CONNECT from POST and reports each HTTP attempt separately in `http_attempts.csv`. Absolute timestamps are relative to the start of the logical request. The flat HTTP timing fields describe the last attempt. `failed_phase` identifies a failed phase. A CONNECT rejection includes the proxy status. A failed operation records its duration as `failed_<phase>_ms`. The request size describes the prepared body even if the POST was never sent. A pre-write failure or an explicit HTTP rejection does not qualify as a stream interruption. DNS, TCP, pool waits and HTTP EOF stay with their own attempts. A WebSocket handshake is attributed to the target only after the upgrade succeeds. Historical exports without `dispatches` or `http_attempts` cannot disambiguate failed tunnel attempts. Recollect them for failure or handshake analysis.

For single attempts with one completed send and ordered boundaries, sum `sent_ms`, `sent_to_created_ms`, `created_to_item_ms`, `item_to_provider_ms`, `provider_to_terminal_ms` and `terminal_tail_ms` to reconstruct total time, within rounding. The final interval can be split into `terminal_to_drain_ms`, `drain_ms` and `drain_to_exit_ms`. Never add a subinterval to its parent. A read gap includes network, proxy and local scheduling delay. HTTP/2 shared reads cannot establish per-stream arrival times. [stages.py](stages.py) skips unobserved, reversed or cross-attempt intervals.

Since v2.12.2, B, C and L use the same POST, framing and bounded EOF drain as H with the SDK's typed event union. B versus H isolates event construction on HTTP/1.1. C also changes the protocol and L uses the original connection pool settings. A remains pinned to the original implementation. HTTP traces mark the collector's typed strategy with `sse_control_version=2`. Older typed controls may stop at `[DONE]` before HTTP EOF. An absent marker means version 1. The analyzer rejects mixing versions of B, C or L in one report. It also checks local HTTP replays separately, so old and new replay controls cannot be pooled.

## Local experiments

Run shell commands from this checkout. The probes import AstrBot, so use its own virtual environment. The collector targets Python 3.12 on macOS or Linux. It uses private timing hooks in the tested versions of httpcore, HTTPX, aiohttp, asyncio and the OpenAI SDK. Verify them again after upgrades. The offline analyzer uses only the standard library.

```sh
py=../AstrBot/.venv/bin/python
bench=tests/transport_bench
lab=../AstrBot/data/plugin_data/astrbot_plugin_openai_oauth/transport-lab
umask 077
mkdir -p "$lab"
"$py" -B "$bench/replay.py" > "$lab/local-replay.json"
"$py" -B "$bench/timeout_probe.py" > "$lab/local-timeouts.json"
```

- `replay.py` serves synthetic SSE and WebSocket events on loopback. It checks all 512 callbacks in a burst and all 64 callbacks across four paced writes, with and without tracing. Its elapsed CPU includes the loopback server.
- `timeout_probe.py` exercises the SDK, the release SSE path, the WebSocket reader and AstrBot's local tool executor concurrently. It takes just over 123 seconds plus imports. `--short` checks wiring only and finishes before the WebSocket heartbeat.
- Both programs isolate the framework data tree and Codex home. Neither uses an authorized upstream account.

## Opt-in live collection

Only run a live experiment with permission to consume the current user's subscription. The measured setup used the sibling AstrBot checkout, its existing Python packages including psutil and h2, and a signed-in local Codex CLI. No token belongs in a shell command, environment override, trace or report. The collector reads an existing local session, never refreshes it and stops on login changes or account rejection. It checks usage periodically. `--reserve-percent` defaults to 15 and sets a stop threshold for each reported window. It cannot account in advance for usage by other clients.

The baseline is read in memory with `git show` from this repository at `a7eaf4d88b39bc0ea1a26adc38fa91127ea31771`. UI cases read the sibling Intelligent UI checkout at `d97a1b98625527b0c214033f025f4892d2feef54` and the archived one-pass guide at `91fbcf6be1869d76580f49b2569027b7b50562bd`. These objects must exist in the respective local repositories. The collector does not change the checkouts, deploy a plugin or read chat history. Prompts are synthetic or taken from previously published test fixtures in that workspace. Tool results are simulated.

Start with one small batch. Each command below is independent. Use fresh, non-identifying labels for new measurements. Reusing a label skips completed rows in `run.py` and does not restore live connections. The runner refuses partial S03/S06 groups because it discards the shared encrypted history on process exit. Never use a resumed connection block to infer cold versus warm behavior.

```sh
"$py" -B "$bench/run.py" --live --label short --cases 1 \
  --models astra,sol --arms ABCDEFG --runs 2 --limit 28
```

The default seed is 261227. Each model and scene uses a seeded shuffled order with two adjacent variants per provider. The second variant may reuse a connection. F runs first for S03 and S06 so all subsequent arms can submit the exact same prior output and encrypted reasoning. `--limit` bounds model requests per invocation using the worst-case next turn size. The live harness uses one attempt per request and no cross-account retries. Allowance reads and the G handshake do not generate model output. Use the recovery tests for deliberate failures.

| Cases | Path | Upper bound per arm, model and repetition |
| --- | --- | ---: |
| 1, 2, 4 | Chat, essay, simple tool | 1 |
| 3, 12 | Long history, concurrent requests | 2 |
| 6 | Chained tools | 3 |
| 5, 8, 9, 14 | Tool card, single-pass drawings, fixed-prefix continuation | 1 |
| 7, 11 | Compiler-controlled continuation | 2 |
| 10 | Parallel lead and drawing with optional continuation | 3 |
| 13 | Extended upstream generation, 240-second read limit | 1 |

For browser measurements, provide a free loopback port and load the printed URL in a visible Chromium tab. The page connects only to the local benchmark process. It waits up to 240 seconds for the view before dispatch. If detached mid-turn, it keeps the upstream trace and marks the missing renderer. Reconnect before continuing. Omitting the port measures the compiler only.

```sh
"$py" -B "$bench/run.py" --live --label cards --cases 5 \
  --ui-port 35833 --models astra,sol --arms ABCDEFGH --limit 32
"$py" -B "$bench/run.py" --live --label tls --cases 1 \
  --models astra,sol --arms BCH --prepared-tls --limit 12
"$py" -B "$bench/controls.py" --live --label controls \
  --models astra --cases 15,16,17,18 --limit 23
```

The TLS control prepares separate HTTP/1.1 and HTTP/2 contexts before starting the clocks. The compression controls also require the `zstd` executable. S15 separates reading the terminal tail from extending the pool lifetime. S16 and S17 compare encoded bytes and latency on synthetic text and a generated color strip. S18 includes both the input-only request and the follow-up when measuring the cost of `generate=false`.

## Supplied data sets

The release sample uses seed `261227`. Order within a batch can be recovered from the first request's UTC timestamp and the recorded arm and repetition. Each row below identifies the observations kept. Old runs used the developing code, so the final collector can reproduce the procedure but cannot restore a previous session, cache, route or generated output.

| Study | Cases in order | Models | Arms | Turns / calls |
| --- | --- | --- | --- | ---: |
| main | 1, 4, 3, 6, 12, 2 | Both | A–G | 163 / 275 |
| cards | 7, 10, 5, 8 | Both | A–G | 112 / 140 |
| essay | 2 | Astra | A–H | 16 / 16 |
| animation | 9 | Both | A–H | 32 / 32 |
| stages | 11 | Sol, Astra | A–H | 32 / 63 |
| tls | 1, 4 | Both | A, B, C, E, H with prepared trust contexts on B/C/H | 40 / 40 |
| decodeui | 5 | Both | A, B, H | 12 / 12 |
| chain | 3, 6 | Both for S03, Sol for the two isolated F turns of S06 | B, E, F, H | 18 / 38 |
| stability | 13 | Astra | H, E, C, one repetition | 3 / 3 |
| fixed | 14 | Both | B, E | 8 / 8 |
| controls | 15–18 | Both | Per mechanism, one repetition | 28 / 46 |

The nine partial S02 Astra turns from `main` and the two unpaired S06 turns from `chain` are retained as supplements. Use the provided JSON to rebuild the results without consuming quota. For the original collection directory the corresponding analysis options are `--main main,cards,essay,animation,stages --validation tls,decodeui,chain --controls controls,stability,fixed --require-matrix`. The matrix check verifies both variants, models and A–G arms. It checks each successful turn's request sequence, including the follow-up in S03, all three calls in S06 and both parallel calls in S10 and S12.

## Rebuild from local traces

Use labels for the batches you actually completed. A main group needs both variants of A through G in one label. Incomplete groups are retained as supplements. H and explicitly named validation batches are analyzed separately. `--controls` separates mechanism tests from the main comparisons.

```sh
uv run python "$bench/analyze.py" --main short,cards --validation tls \
  --controls controls --replay "$lab/local-replay.json" \
  --timeouts "$lab/local-timeouts.json" --output dist/transport-example
```

Each row in `turns.csv` is a turn. Join `requests.csv` on `id` and join the event and read tables on `id,part`. `aggregate.csv` covers the primary sample across scenes and `summary.csv` separates each case and request part. Timing fields ending in `_ms` use relative monotonic milliseconds. A request's `offset_ms` is relative to the turn. Browser timestamps use the browser's local start signal. G's advance handshake is excluded from the turn clock and included in `paid_*`. Empty fields are unavailable. HTTP event source indices refer to raw HTTPX chunks. HTTP/2 shared reads are deliberately excluded from the per-request network summaries.

The sign of each matched difference is right arm minus left. `full_match` requires the entire ordered list of logical body digests to match. Initial-only matches retain early metrics, excluding later timings and token differences for diverging continuations. S18 deliberately compares one and two calls with the same generation input. `contrasts.csv` reports medians, P90 and an exploratory two-sided sign test over per-study, per-case, per-model block medians. Do not interpret individual deltas or adjacent repetitions as independent model trials.

### HTTP/1.1 connection lifetime

Each reuse or idle eviction in `pool_events.csv` measures monotonic milliseconds
at the pool decision. The origin is creation of the HTTP/1.1 protocol object
(after the TCP/TLS setup for HTTPS). `age_ms` is its age, `last_write_ms` is
the offset of the last successful POST body write from that origin, and
`since_write_ms` includes the time spent waiting for and reading the response.
`idle_ms` starts only when the response releases the connection to the pool.
An eviction timestamp describes detection, not when the peer actually closed.
Only reuse populates the corresponding `connection_*` request fields.
