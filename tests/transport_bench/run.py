"""Opt-in, redacted transport benchmark using the local Codex login read-only."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.abc
import importlib.util
import json
import logging
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from contextlib import AsyncExitStack, ExitStack, aclosing
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
ASTRBOT = ROOT.parent / "AstrBot"
LAB = ASTRBOT / "data" / "plugin_data" / ROOT.name / "transport-lab"
BASE = "a7eaf4d88b39bc0ea1a26adc38fa91127ea31771"
MODELS = {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol"}
sys.path[:0] = [str(ROOT), str(ROOT.parent), str(ASTRBOT)]


class PinnedSource(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Load a fixed package directly from the original local Git repository."""

    package = "bench_base"
    commit = BASE
    root = ROOT
    directory = "src/"

    def find_spec(self, fullname, path, target=None):
        if fullname == self.package or fullname.startswith(self.package + "."):
            return importlib.util.spec_from_loader(
                fullname, self, is_package=fullname == self.package
            )
        return None

    def read(self, path):
        return subprocess.check_output(
            ["git", "show", f"{self.commit}:{path}"], cwd=self.root
        )

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        name = module.__name__.partition(".")[2] or "__init__"
        if not re.fullmatch(r"[a-z_]+", name):
            raise ModuleNotFoundError(name)
        path = f"{self.directory}{name}.py"
        code = self.read(path)
        module.__file__ = str(self.root / path)
        exec(compile(code, module.__file__, "exec"), module.__dict__)  # noqa: S102 - fixed local baseline commit


class PinnedUI(PinnedSource):
    package = "astrbot_plugin_intelligent_ui"
    commit = "d97a1b98625527b0c214033f025f4892d2feef54"
    root = ROOT.parent / package
    directory = ""


class Guard(RuntimeError):
    pass


class Account:
    """No refresh, persistence, user configs, cross-account routing or tool execution."""

    def __init__(self, reserve_percent=15):
        from src.credential_store import CredentialSnapshot
        from src.local_codex import LocalCodexStore
        from src.transport_pool import TransportPool

        self.http_transports = TransportPool()

        self.store = LocalCodexStore()
        login = self.store.read()
        if login is None:
            raise Guard("no_local_login")
        c = login.credentials
        self.snap = CredentialSnapshot(
            source_id="local",
            account_id=c["account_id"],
            access_token=c["access_token"],
            expires=c["expires"],
            refresh_token="",
            cooldown_until=None,
            cooldown_reason=None,
            credential_origin="local_codex",
        )
        self.providers = SimpleNamespace(
            resolve_model=lambda *args: "local",
            gateway=lambda: None,
            candidates=lambda *args: ["local"],
            routing_mode=lambda *args: "fixed",
            service_tier=lambda *args: "standard",
            native_web_search=lambda: False,
            ensure_enabled=lambda *args: None,
        )
        if not 10 <= reserve_percent <= 100:
            raise Guard("invalid_reserve")
        self.ceiling = 100 - reserve_percent

    def ensure_inference_available(self, source):
        login = self.store.read()
        if (
            not login
            or login.credentials["access_token"] != self.snap.access_token
            or self.snap.expires <= time.time() + 120
        ):
            raise Guard("login_changed_or_expired")
        return self.snap

    def read_snapshot(self, source):
        return self.ensure_inference_available(source)

    async def get_snapshot(self, source, **kwargs):
        if kwargs.get("force_refresh"):
            raise Guard("reauthentication_required")
        return self.ensure_inference_available(source)

    def source(self, source):
        return {}

    def source_settings(self, source):
        return {"proxy": "", "originator": "", "user_agent": ""}

    def record_passive_usage(self, *args, **kwargs):
        pass

    async def mark_cooling(self, *args, **kwargs):
        raise Guard("usage_limit")

    async def check(self):
        from src import oauth

        snap = self.ensure_inference_available("local")
        r = await oauth.fetch_rate_limits(snap.access_token, snap.account_id)
        if (
            not r["allowed"]
            or r["limit_reached"]
            or not r["windows"]
            or any(
                w.get("used_percent") is None or w["used_percent"] >= self.ceiling
                for w in r["windows"]
            )
        ):
            raise Guard("usage_guard")
        print("Allowance check passed.", flush=True)


def provider_for(mod, model, account, arm, *, timeout=120, prepared_tls=False):
    import httpx

    from src.codex_socket import SocketPool, tls_context

    mod.runtime.get_coordinator = lambda: account
    mod.messages.set_language("en-US")

    async def no_override(session_id):
        return None

    mod.effort.get_session_effort = no_override
    mod.runtime.transport_settings = lambda: (
        "websocket" if arm in "DEFG" else "http_sse",
        arm == "F",
    )
    provider = mod.ProviderOpenAICodex(
        {
            "id": "benchmark",
            "type": "OpenAI Subscribe",
            "provider_source_id": "local",
            "model": model,
            "key": "",
            "proxy": "",
            "timeout": timeout,
            "custom_extra_body": {"reasoning_effort": "high"},
        },
        {},
    )
    if prepared_tls and arm in "BH":
        tls_context()
    if arm == "C":
        from astrbot.utils.http_ssl_common import build_ssl_context_with_certifi

        # httpcore sets ALPN on the supplied context. Never expose h2 ALPN
        # to aiohttp. Match B's cached trust roots in the additional control.
        prepared = build_ssl_context_with_certifi() if prepared_tls else None
        provider._create_http_client = lambda _: httpx.AsyncClient(
            http2=True,
            verify=prepared or build_ssl_context_with_certifi(),
            limits=httpx.Limits(
                max_connections=100, max_keepalive_connections=20, keepalive_expiry=60
            ),
        )
    if arm == "D":

        class Fresh(SocketPool):
            def _keep(self, conn):
                conn.scope = None
                super()._keep(conn)

        provider._sockets = Fresh()
    if arm in ("B", "C"):
        from sdk_control import typed_events

        typed_events(provider)
    return provider


def socket_route(provider, snap, client, model, session, key):
    from src import codex_request
    from src import provider as adapter

    return provider._socket_route(
        snap,
        session=adapter._session_scope(session, session),
        model=model,
        headers={**client.default_headers, **codex_request.session_headers(key)},
        timeout=120,
        auto=False,
        incremental=False,
    )


async def prewarm(provider, account, model, session, parallel):
    from metrics import Trace, clock, current, prewarmed

    from src import codex_request

    async def one(route):
        t = Trace("handshake", zero)
        token = current.set(t)
        try:
            conn = await provider._socket_pool._connect(route)
            provider._socket_pool._keep(conn)
            return conn, {**t.row, "elapsed_ms": t.now()}
        finally:
            current.reset(token)

    prewarmed.clear()
    zero = clock()
    snap = account.snap
    async with provider._source_client(snap) as client:
        key = codex_request.prompt_cache_key(session, {"model": model})
        route = socket_route(provider, snap, client, model, session, key)
        opened = await asyncio.gather(*(one(route) for _ in range(parallel)))
        measures = []
        for conn, measurement in opened:
            retained = conn in provider._socket_pool._idle and not conn.ws.closed
            if retained:
                prewarmed.add(conn.ws)
            measures.append({**measurement, "success": retained})
    return {"elapsed_ms": round((clock() - zero) * 1000, 3), "sockets": measures}


async def request(provider, session, work, zero):
    from metrics import Trace, current

    from src import oauth

    t = Trace(work.name, zero)
    marker = current.set(t)
    answer = None
    row = t.row
    texts = []
    fragments = {}
    try:
        tools = work.tools

        def observe(token, fragment):
            t.callback("args", fragment)
            fragments.setdefault(token, []).append(fragment)
            if work.consumer:
                return work.consumer.args(t, token, fragment)
            return None

        if tools:
            for tool in tools.tools:
                tools = provider.with_tool_argument_observer(tools, tool, observe)
        async with aclosing(
            provider.text_chat_stream(
                prompt=work.prompt,
                session_id=session,
                conversation_id=session,
                contexts=work.contexts,
                system_prompt=work.system,
                func_tool=tools,
                tool_choice=work.choice,
                request_max_retries=1,
            )
        ) as responses:
            async for chunk in responses:
                if chunk.role == "err":
                    row["error"] = "terminal_error"
                    break
                if chunk.is_chunk and chunk.completion_text:
                    t.callback("text", chunk.completion_text)
                    texts.append(chunk.completion_text)
                    if work.consumer:
                        work.consumer.text(t, chunk)
                        if (
                            work.name == "drawing"
                            and ">" in chunk.completion_text
                            and time.monotonic() >= getattr(t, "next_yield", 0.0)
                        ):
                            t.next_yield = time.monotonic() + 0.004
                            await asyncio.sleep(0)
                if not chunk.is_chunk:
                    answer = chunk
                    if work.name == "lead" and work.consumer:
                        work.consumer.complete_lead(answer)
                    row["tool_count"] = len(chunk.tools_call_name)
                    row["tool_errors"] = len(chunk.tools_call_errors)
                    row["chars"] = len(chunk.completion_text or "")
                    if texts:
                        row["text_matches_final"] = "".join(texts) == (
                            chunk.completion_text or ""
                        )
                    if fragments:
                        try:
                            observed = [
                                json.loads("".join(v)) for v in fragments.values()
                            ]
                        except (TypeError, ValueError, RecursionError):
                            row["args_match_final"] = False
                        else:
                            row["args_match_final"] = observed == chunk.tools_call_args
                    row["success"] = bool(
                        row.get("terminal") == "completed"
                        and not chunk.tools_call_errors
                    )
        if row.get("model_ack") and (
            row["model_ack"] != provider.get_model() or not row["high_ack"]
        ):
            raise Guard("model_or_effort_changed")
        if row["dispatches"] and not (row.get("high") and row.get("store_false")):
            raise Guard("invalid_request_settings")
    except Guard:
        raise
    except Exception as exc:  # noqa: BLE001 - never log raw error payloads
        row["error"] = oauth.safe_error_summary(exc)
        import traceback

        row["frames"] = [
            (Path(f.filename).name, f.name, f.lineno)
            for f in traceback.extract_tb(exc.__traceback__)[-6:]
        ]
        if oauth.classify_codex_error(exc) in (
            "credential",
            "rate_limit",
            "usage_limit",
        ):
            raise Guard("account_or_limit_rejection") from None
    finally:
        current.reset(marker)
    return t.finish(), answer


def pool_counts(requests):
    counts = Counter()
    for request_row in requests:
        for attempt in request_row.get("http_attempts", []):
            counts.update(event["reason"] for event in attempt.get("pool_events", []))
            if attempt.get("returned_idle") is False:
                counts[
                    "connection_close"
                    if attempt.get("connection_close")
                    else "not_returned"
                ] += 1
    return dict(counts)


def append(dest, row):
    if counts := pool_counts(row["requests"]):
        row["pool_counts"] = counts
    with dest.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
    print(
        row["case"],
        row["model"],
        row["arm"],
        row["rep"],
        row["elapsed_ms"],
        [
            (
                r.get("protocol"),
                r.get("useful_ms"),
                r.get("success"),
                r.get("reused"),
                r.get("incremental"),
                r.get("error"),
            )
            for r in row["requests"]
        ],
        flush=True,
    )


async def run_trial(
    provider, account, model, arm, case, rep, session, shared, warm, ui=None
):
    import psutil
    from metrics import LoopProbe, clock
    from scenarios import continuation, work

    proc = psutil.Process()
    plan = await ui.plan(case, rep, provider) if ui else work(case, rep)
    row = {"case": case, "model": model, "arm": arm, "rep": rep, "requests": []}
    if ui:
        await ui.prepare(row)
    if warm:
        row["warmup"] = await prewarm(provider, account, model, session, len(plan))
    cpu = time.process_time()
    row["rss_start"] = proc.memory_info().rss
    row["fds_start"] = proc.num_fds()
    row["host_load_1m"] = round(os.getloadavg()[0], 2)
    zero = clock()
    async with asyncio.timeout(480), AsyncExitStack() as cleanup:
        cleanup.callback(LoopProbe(zero).finish, row)
        if ui:
            await ui.begin(row, zero)
        for step in range(1, 4):
            results = await asyncio.gather(
                *(request(provider, session, w, zero) for w in plan)
            )
            row["requests"].extend(res[0] for res in results)
            if not all(r[0]["success"] for r in results):
                break
            if ui:
                next_work = await ui.follow(plan, results, shared, step)
            elif case in (3, 6):
                if arm == "F":
                    shared[step] = continuation(case, plan[0], results[0][1], step, rep)
                next_work = shared.get(step)
            else:
                break
            if next_work is None:
                break
            plan = [next_work]
    row["elapsed_ms"] = round((clock() - zero) * 1000, 3)
    if ui:
        await ui.finish()
    row["cpu_ms"] = round((time.process_time() - cpu) * 1000, 3)
    row["rss_end"] = proc.memory_info().rss
    row["fds_end"] = proc.num_fds()
    row["ok"] = all(r["success"] for r in row["requests"])
    if warm:
        warmup = row["warmup"]
        first = row["requests"][: len(warmup["sockets"])]
        warmup["hits"] = sum(
            bool(r.get("prewarm_hit") and r.get("reused")) for r in first
        )
        retained = all(r["success"] for r in warmup["sockets"])
        warmup["success"] = retained and warmup["hits"] == len(warmup["sockets"])
        row["ok"] = row["ok"] and warmup["success"]
    return row


async def run(args, dest):
    from astrbot.core import db_helper
    from metrics import instrument

    if writer := getattr(db_helper, "chat_usage_writer", None):
        await writer.close()
    sys.meta_path.insert(0, PinnedSource())
    baseline = importlib.import_module("bench_base.provider")
    from src import provider as candidate

    account = Account(args.reserve_percent)
    await account.check()
    cases = [int(s) for s in args.cases.split(",")]
    models = [MODELS[m] for m in args.models.split(",")]
    ui = None
    completed = set()
    if dest.exists():
        for line in dest.read_text().splitlines():
            row = json.loads(line)
            completed.add((row["case"], row["model"], row["arm"], row["rep"]))
    count = 0
    failures = 0
    with ExitStack() as stack:
        instrument(stack)
        for ci, case in enumerate(cases):
            for model in models if ci % 2 == 0 else models[::-1]:
                if case in (5, 7, 8, 9, 10, 11, 14) and ui is None:
                    sys.meta_path.insert(0, PinnedUI())
                    from cards import Cards

                    ui = Cards(args)
                is_ui = case in (5, 7, 8, 9, 10, 11, 14)
                for first in range(0, args.runs, args.pair):
                    reps = range(first, min(first + args.pair, args.runs))
                    arms = list(args.arms)
                    rng = random.Random(f"{args.seed}-{case}-{model}-{first}")
                    rng.shuffle(arms)
                    if case in (3, 6) and "F" in arms:
                        arms.remove("F")
                        arms.insert(0, "F")
                    # A resumable, wholly synthetic session name. Never persist
                    # histories, encrypted reasoning or credentials to resume.
                    nonce = f"transport:{args.label}:{args.seed}:{case}:{model}:{first}"
                    session = f"synthetic-{uuid.uuid5(uuid.NAMESPACE_OID, nonce)}"
                    shared = {r: {} for r in reps}
                    if case in (3, 6):
                        complete = [
                            (case, model, a, r) in completed for a in arms for r in reps
                        ]
                        if any(complete) and not all(complete):
                            raise Guard("in_memory_history_lost_restart_with_new_label")
                    for arm in arms:
                        if all((case, model, arm, r) in completed for r in reps):
                            continue
                        mod = baseline if arm == "A" else candidate
                        async with AsyncExitStack() as closing:
                            timeout = 240 if case == 13 else 120
                            provider = provider_for(
                                mod,
                                model,
                                account,
                                arm,
                                timeout=timeout,
                                prepared_tls=args.prepared_tls,
                            )
                            closing.push_async_callback(provider.terminate)
                            for rep in reps:
                                if (case, model, arm, rep) in completed:
                                    continue
                                limit = {3: 2, 6: 3, 7: 2, 10: 3, 11: 2, 12: 2}.get(
                                    case, 1
                                )
                                if count + limit > args.limit:
                                    raise Guard("request_limit")
                                row = await run_trial(
                                    provider,
                                    account,
                                    model,
                                    arm,
                                    case,
                                    rep,
                                    session,
                                    shared[rep],
                                    arm == "G" and rep == first,
                                    ui if is_ui else None,
                                )
                                row.update(
                                    block=first,
                                    order=arms.index(arm),
                                    seed=args.seed,
                                    read_timeout_s=timeout,
                                    client_version=mod.oauth.codex_client_version(),
                                )
                                if args.prepared_tls:
                                    row["prepared_tls"] = arm in "BCH"
                                append(dest, row)
                                previous = count
                                count += len(row["requests"])
                                failures = 0 if row["ok"] else failures + 1
                                if failures >= 3:
                                    raise Guard("three_consecutive_failures")
                                if count // 8 != previous // 8:
                                    await account.check()
    if ui:
        await ui.close()
    await account.check()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--cases", default="1")
    parser.add_argument("--models", default="astra,sol")
    parser.add_argument("--arms", default="ABCDEFG")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--pair", type=int, default=2)
    parser.add_argument("--seed", type=int, default=261227)
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--reserve-percent", type=int, default=15)
    parser.add_argument("--label", required=True)
    parser.add_argument("--ui-port", type=int, default=0)
    parser.add_argument(
        "--prepared-tls",
        action="store_true",
        help="Prepare separate h1 and h2 trust contexts before timing B/C/H.",
    )
    args = parser.parse_args()
    if args.runs < 1 or args.pair < 1 or args.limit < 1:
        raise SystemExit("Runs, pair and limit must be positive.")
    if {3, 6} & {int(s) for s in args.cases.split(",")} and "F" not in args.arms:
        raise SystemExit("Multi-step cases need F as their shared history source.")
    if (
        not re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_-]*", args.label)
        or not re.fullmatch("[A-H]+", args.arms)
        or len(args.arms) != len(set(args.arms))
    ):
        raise SystemExit("Invalid run label or arm list.")
    os.umask(0o077)
    LAB.mkdir(parents=True, exist_ok=True)
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(dir=LAB) as scratch:
        os.environ["ASTRBOT_ROOT"] = scratch
        os.chdir(scratch)
        Path("data/plugins").mkdir(parents=True)
        try:
            asyncio.run(run(args, LAB / (args.label + ".jsonl")))
        except Guard as exc:
            raise SystemExit(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - never log raw error payloads
            import traceback

            for frame in traceback.extract_tb(exc.__traceback__):
                print(Path(frame.filename).name, frame.name, frame.lineno)
            raise SystemExit(type(exc).__name__) from None


if __name__ == "__main__":
    main()
