# Responses transport experiments

The [study](../../docs/transport-results.md) and [design notes](../../docs/upstream-transport.md) describe the measured sample and runtime behavior. This directory is excluded from the plugin archive. No benchmark runs on plugin startup or in the integration suite.

## Inspect a result without credentials

Open `index.html` from the results archive locally. The page embeds the data, runs without a server and offers per-turn JSON and filtered CSV downloads. The full tables include additional per-request metrics, matching decisions and local controls.

From the original plugin root, regenerate the tables and page from the exported JSON using Python 3.12. This command requires neither AstrBot nor a Codex login.

```sh
uv run python tests/transport_bench/analyze.py \
  --from-report dist/transport-v2.12.0/report.json --require-matrix \
  --output dist/rebuilt
cmp dist/transport-v2.12.0/report.json dist/rebuilt/report.json
```

The default build uses system fonts. The delivered page also embeds Public Sans under the included OFL. To bundle a local font, use `--font DIRECTORY` with a self-contained `font.css` and its `OFL.txt`. Only use trusted local styles and licenses.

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
