"""Build the offline report and auditable tables from redacted JSONL traces."""

from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
import os
import re
import statistics
from collections import defaultdict
from pathlib import Path

from run import BASE, LAB, MODELS, ROOT
from sdk_control import SSE_CONTROL_VERSION
from stages import INTERVALS, add_stages

HERE = Path(__file__).resolve().parent
CASES = {
    1: "日常短问",
    2: "长文生成",
    3: "长上下文多轮",
    4: "简单工具调用",
    5: "大量工具参数",
    6: "连续工具调用",
    7: "普通交互卡片",
    8: "复杂矢量图解",
    9: "交互动画",
    10: "首句与绘图并行",
    11: "分阶段续画",
    12: "同会话并发",
    13: "长时间生成",
    14: "固定前缀续画",
    15: "SSE 连接复用拆解",
    16: "长文本压缩",
    17: "图文压缩",
    18: "预热请求",
}
ARMS = {
    "A": "原版 SSE",
    "B": "HTTP/1.1 连接池",
    "C": "HTTP/2 连接池",
    "D": "WS 每次新建",
    "E": "WS 复用",
    "F": "WS 增量",
    "G": "WS 提前握手",
    "H": "HTTP/1.1 快速解码",
    "K": "仅替换连接池配置",
    "L": "仅读完尾部",
    "Z": "HTTP/1.1 + Zstd",
    "W": "WS + Deflate",
    "N": "WS 普通生成",
    "P": "WS 预热再续接",
}
TOKENS = (
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
)
IDS = ("id", "sample", "study", "case", "model", "arm", "rep", "block", "order")
RATES = (
    "success",
    "interrupted",
    "retry",
    "fallback",
    "reused",
    "incremental",
    "cache_hit",
    "ui_complete",
    "card_seen",
    "text_matches_final",
    "args_match_final",
    "image_correct",
)
SCALARS = (
    "body_bytes",
    "full_body_bytes",
    "input_items",
    "input_full_items",
    "network_bytes",
    "post_send_bytes",
    "post_send_reads",
    "event_count",
    "reads",
    "network_read_count",
    "chars",
    "tool_count",
    "tool_errors",
    "requests_count",
    "publications",
    "updates",
    "max_marks",
    "fds_start",
    "fds_open",
    "fds_end",
    "rss_start",
    "rss_open",
    "rss_end",
    "payload_bytes",
    "frame_bytes",
    "encoded_bytes",
    "ws_message_limit_bytes",
    "cache_share",
)
PRIMARY = set("ABCDEFG")


def quantile(items, q):
    """Inclusive linear interpolation between adjacent order statistics."""
    nums = sorted(x for x in items if x is not None)
    if not nums:
        return None
    pos = (len(nums) - 1) * q
    lo = int(pos)
    fraction = pos - lo
    return round(nums[lo] * (1 - fraction) + nums[math.ceil(pos)] * fraction, 6)


def stats(items):
    items = [x for x in items if x is not None]
    return len(items), quantile(items, 0.5), quantile(items, 0.9)


def sign_test(deltas):
    """Exact two-sided binomial test, one vote per non-tied block."""
    n = sum(d != 0 for d in deltas)
    k = sum(d < 0 for d in deltas)
    if not n:
        return None
    return round(
        min(1, 2 * sum(math.comb(n, i) for i in range(min(k, n - k) + 1)) / 2**n), 7
    )


def median_interval(values):
    """Distribution-free 95% median interval for independent continuous draws."""
    ordered = sorted(values)
    n = len(ordered)
    tail = 0
    index = None
    for i in range(n // 2):
        tail += math.comb(n, i)
        if 40 * tail > 2**n:
            break
        index = i
    if index is None:
        return None, None
    return round(ordered[index], 6), round(ordered[-1 - index], 6)


def num(x):
    return type(x) in (int, float) and math.isfinite(x)


def clean(value, key=""):
    """Fail closed on unknown strings, identifiers or unbounded trace payloads."""
    if isinstance(value, dict):
        result = {}
        for field, item in value.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", field):
                raise ValueError("Invalid trace field")
            if field == "frames":
                continue
            if field == "error":
                # Exception text and remote HTTP bodies never reach the export.
                result[field] = (
                    item if item in ("terminal_error", "cancelled") else "request_error"
                )
                continue
            result[field] = clean(item, field)
        return result
    if isinstance(value, list):
        return [clean(item, key) for item in value]
    if value is None or isinstance(value, bool) or num(value):
        return value
    if not isinstance(value, str):
        raise TypeError("Non-scalar trace value")
    patterns = {
        "request_hash": "[a-f0-9]{64}",
        "model": r"gpt-6\.[23]-(sol|astra)",
        "model_ack": r"gpt-6\.[23]-(sol|astra)|other",
        "reason": "local_expiry|idle_readable|pool_close|reused",
        "failed_phase": "connect|proxy_tls|proxy_connect|tls|send_headers|send_body|headers",
        "protocol": r"HTTP(/1\.1|/2)?|WS",
        "part": "chat|essay|long|lookup|followup|leg[1-3]|left|right|drawing|detail|card_tool|lead|handshake|first|next|idle|image|prepare|generate",
        "fixture": "simple|daily|air|lift|curve|roll|motion|orbit",
        "client_version": r"[0-9.]{3,16}",
        "arm": "[A-Z]",
        "compiler_error": "[A-Za-z]{1,35}Error",
        "utc": r"[0-9T+.:\-]{20,35}",
        "status": "live|complete|interrupted|drawing|draft|working",
        "terminal": "completed|incomplete|failed|error",
        "events": r"created|progress|reasoning|text|refusal|args|args_done|custom_input|item_done|item|completed|failed|incomplete|metadata|codex_meta|quota|server|error|other|response\.(?:created|in_progress|completed)|tool\.completed",
        "transport": "http_sse|json_sse|websocket",
        "kind": "text|args",
        "path": "sdk|json_sse|socket|tool|missing_pong",
        "outcome": "completed|ReadTimeout|StreamInterrupted|tool_timeout",
    }
    if key not in patterns or not re.fullmatch(patterns[key], value):
        raise ValueError(f"Unrecognized string in {key}")
    return value


def load_export(path):
    """Recompute every summary from the distributed, redacted observations."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != 1 or data.get("baseline") != BASE:
        raise ValueError("Unknown report format or baseline")
    result = []
    for row in data["turns"]:
        uid, study, group = (row.pop(k) for k in ("id", "study", "sample"))
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", study):
            raise ValueError("Invalid study")
        short = row["model"].rsplit("-", 1)[1]
        expected = f"{study}-{row['case']:02d}-{short}-{row['arm']}{row['rep'] + 1}"
        if expected != uid or group not in (
            "main",
            "supplement",
            "validation",
            "controls",
        ):
            raise ValueError("Invalid observation")
        result.append({"id": uid, "study": study, "sample": group, **clean(row)})
    if len({r["id"] for r in result}) != len(result):
        raise ValueError("Duplicate turn identifier")
    return result, data["local"]


def traces(spec):
    result = []
    complete = set()
    for sample, labels in spec:
        for label in filter(None, labels.split(",")):
            if not re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_-]*", label):
                raise ValueError("Invalid trace name")
            rows = [
                clean(json.loads(l))
                for l in (LAB / (label + ".jsonl")).read_text().splitlines()
            ]
            coverage = defaultdict(set)
            for t in rows:
                coverage[t["case"], t["model"]].add((t["arm"], t["rep"]))
            for t in rows:
                case = t["case"]
                arm = t["arm"]
                pair = (case, t["model"])
                group = sample
                if sample == "validation" and not any(
                    other != arm and rep == t["rep"] for other, rep in coverage[pair]
                ):
                    # An interrupted block may have only the reference history.
                    # Keep it visible without treating it as a matched retest.
                    group = "supplement"
                if sample == "main":
                    if case > 12 or (
                        arm in PRIMARY
                        and not set(itertools.product(PRIMARY, (0, 1)))
                        <= coverage[pair]
                    ):
                        group = "supplement"
                    elif arm not in PRIMARY:
                        group = "validation"
                    else:
                        identity = (*pair, arm, t["rep"])
                        if identity in complete:
                            raise ValueError("Duplicate primary observation")
                        complete.add(identity)
                short = t["model"].rsplit("-", 1)[1]
                uid = f"{label}-{case:02d}-{short}-{arm}{t['rep'] + 1}"
                result.append({"id": uid, "study": label, "sample": group, **t})
    if len({r["id"] for r in result}) != len(result):
        raise ValueError("Duplicate turn identifier")
    return sorted(result, key=lambda t: t["requests"][0]["utc"])


def check_sse_controls(requests):
    versions = {r.get("sse_control_version", 1) for r in requests}
    if len(versions) > 1 or not versions <= {1, SSE_CONTROL_VERSION}:
        raise ValueError(
            "Incompatible SSE control versions. Analyze each policy separately."
        )


def check_observations(rows):
    """Apply the same protocol and account-independent checks on offline rebuilds."""
    check_sse_controls(
        r
        for t in rows
        if t["arm"] in ("B", "C", "L")
        for r in t["requests"]
        if r.get("dispatches", r.get("sends"))
    )
    for t in rows:
        arm = t["arm"]
        requests = t["requests"]
        warm = t.get("warmup", {})
        success = all(r["success"] for r in requests)
        if "hits" in warm:
            sockets = warm["sockets"]
            hits = sum(
                bool(r.get("prewarm_hit") and r.get("reused"))
                for r in requests[: len(sockets)]
            )
            matched = all(s["success"] for s in sockets) and hits == len(sockets)
            if not sockets or hits != warm["hits"] or matched != warm["success"]:
                raise ValueError("Inconsistent prewarm result")
            success = success and matched
        if not requests or t["ok"] != success:
            raise ValueError("Inconsistent turn status")
        expected = "HTTP/2" if arm == "C" else "HTTP/1.1" if arm in "ABHKLZ" else "WS"
        for r in requests:
            if not r["success"]:
                continue
            if not (
                r.get("high")
                and r.get("store_false")
                and r.get("high_ack")
                and r.get("model_ack") == t["model"]
            ):
                raise ValueError("Model, effort or retention mismatch")
            if r.get("terminal") != "completed":
                raise ValueError("Success without a completion")
            if arm not in ARMS or r.get("protocol") != expected:
                raise ValueError("Unexpected transport protocol")
            if r.get("incremental") != r.get("parent_ack") or (
                r.get("incremental") and arm not in ("F", "P")
            ):
                raise ValueError("Inconsistent continuation acknowledgement")
            if r["event_count"] != len(r["events"]):
                raise ValueError("Inconsistent event count")
            if all(
                num(r.get(k)) for k in ("input_tokens", "output_tokens", "total_tokens")
            ) and (r["input_tokens"] + r["output_tokens"] != r["total_tokens"]):
                raise ValueError("Inconsistent token count")


def annotate(t, r):
    # HTTP/2 can let one coroutine read both streams' frames. The raw read
    # trace remains auditable but cannot time the other stream's decoder.
    r["shared_reads"] = (
        r.get("protocol") == "HTTP/2"
        and t["case"] in (10, 12)
        and r["part"] in ("left", "right", "lead", "drawing")
        and r.get("reused") is not False
    )
    add_stages(r)
    # Earlier traces recorded only the first and last nonblank timestamps.
    # A boundary gap longer than their entire span is provably the maximum.
    if "effective_silence_ms" not in r and "last_useful_ms" in r:
        boundary = max(r["useful_ms"], r["elapsed_ms"] - r["last_useful_ms"])
        if boundary >= r["burst_ms"]:
            r["effective_silence_ms"] = round(boundary, 3)


def ids(t):
    return {key: t.get(key) for key in IDS}


def add_all(rows, k):
    return (
        sum(r[k] for r in rows) if rows and all(num(r.get(k)) for r in rows) else None
    )


def cache(row):
    amount = row.get("cached_tokens")
    if amount is not None:
        row["cache_hit"] = amount > 0
        if row.get("input_tokens"):
            row["cache_share"] = round(amount / row["input_tokens"], 6)


def turn(t):
    requests = t["requests"]
    header = {
        k: v for k, v in t.items() if k not in ("ui", "render", "warmup", "requests")
    }
    ui = t.get("ui", {})
    view = t.get("render", {})
    warm = t.get("warmup", {})
    row = {
        **header,
        "requests_count": len(requests),
        "utc": requests[0]["utc"],
        "success": t["ok"],
        "retry": any(r["retries"] for r in requests),
        "fallback": any(r["fallbacks"] for r in requests),
        "interrupted": any(r["interrupted"] for r in requests),
        "warmup_ms": warm.get("elapsed_ms"),
        "warmup_hits": warm.get("hits"),
        "warmup_success": warm.get("success"),
        "paid_elapsed_ms": round(warm.get("elapsed_ms", 0) + t["elapsed_ms"], 3),
        "request_hash": signature(requests),
        "initial_hash": signature(
            [
                r
                for r in requests
                if r["part"] not in ("leg2", "leg3", "followup", "detail", "prepare")
            ]
            or requests
        ),
        **{
            k: add_all(requests, k)
            for k in (
                *TOKENS,
                "body_bytes",
                "full_body_bytes",
                "event_count",
                "network_bytes",
                "retries",
                "fallbacks",
                "sends",
                "dispatches",
            )
        },
        **ui,
    }
    cache(row)
    for key in (
        "useful_ms",
        "first_text_ms",
        "first_args_ms",
        "args_done_ms",
        "provider_ms",
        "sentence_ready_ms",
    ):
        values = [r["offset_ms"] + r[key] for r in requests if r.get(key) is not None]
        if values:
            row[key] = round(max(values) if key == "args_done_ms" else min(values), 3)
    if "useful_ms" in row:
        row["paid_useful_ms"] = round(row["useful_ms"] + warm.get("elapsed_ms", 0), 3)
    if ui:
        row["ui_complete"] = ui.get("status") == "complete" and not ui.get(
            "compiler_error"
        )
    if view:
        row["hidden"] = view.get("hidden")
        row["render_error"] = view.get("render_error", False)
        if view.get("hidden") is False and not view.get("render_error"):
            row.update(view)
            row["card_seen"] = view.get("card_visible_ms") is not None
            if row.get("ui_complete"):
                row["card_complete_ms"] = view.get("settled_ms")
            for key in ("sentence_visible_ms", "card_visible_ms", "ink_ms"):
                if key in row:
                    row["paid_" + key] = round(row[key] + warm.get("elapsed_ms", 0), 3)
    return row


def signature(requests):
    if not requests or any(not r.get("request_hash") for r in requests):
        return None
    return hashlib.sha256(
        json.dumps([(r["part"], r["request_hash"]) for r in requests]).encode()
    ).hexdigest()


def request(t, r):
    row = {
        **ids(t),
        "fixture": t.get("fixture"),
        **{
            k: v
            for k, v in r.items()
            if k
            not in ("events", "network_reads", "counts", "server_ms", "http_attempts")
        },
    }
    row.update({"count_" + k: v for k, v in r.get("counts", {}).items()})
    row.update({"server_" + k: v for k, v in r.get("server_ms", {}).items()})
    row.update(retry=bool(r["retries"]), fallback=bool(r["fallbacks"]))
    row["tls_duration_ms"] = r.get("tls_handshake_ms", r.get("tls_ms"))
    # Only the compression controls observed bytes after content/frame coding.
    if "payload_bytes" in r or "frame_bytes" in r:
        row["encoded_bytes"] = r.get("payload_bytes", r.get("frame_bytes"))
    cache(row)
    if r.get("shared_reads"):
        row = {k: v for k, v in row.items() if "network" not in k}
    elif r.get("network_reads") and r.get("sent_ms") is not None:
        # A fresh tunnel has a proxy CONNECT response before the application
        # request is written. Keep those reads in the raw trace only.
        post = [(ms, size) for ms, size in r["network_reads"] if ms >= r["sent_ms"]]
        row["post_send_bytes"] = sum(size for _, size in post)
        row["post_send_reads"] = len(post)
        if post:
            reads = [r["sent_ms"], *(ms for ms, _ in post)]
            row["max_read_gap_ms"] = round(
                max(b - a for a, b in itertools.pairwise(reads)), 3
            )
    for dest, end, start in [
        ("args_span_ms", "args_done_ms", "first_args_ms"),
        ("text_span_ms", "last_text_ms", "first_text_ms"),
        ("args_network_span_ms", "args_done_network_ms", "first_args_network_ms"),
        ("text_network_span_ms", "last_text_network_ms", "first_text_network_ms"),
        ("ui_queue_ms", "parser_feed_ms", "text_ingest_ms"),
    ]:
        if row.get(end) is not None and row.get(start) is not None:
            row[dest] = round(r[end] - r[start], 3)
    return row


def grouped(rows, keys):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row.get(k) for k in keys)].append(row)
    for labels, items in groups.items():
        yield dict(zip(keys, labels)), items


def verify_primary(rows):
    """Check coverage and shared inputs without discarding unsuccessful trials."""
    observed = set()
    hashes = defaultdict(set)
    required = {
        1: ("chat",),
        2: ("essay",),
        3: ("lookup", "followup"),
        4: ("lookup",),
        5: ("card_tool",),
        6: ("leg1", "leg2", "leg3"),
        7: ("drawing",),
        8: ("drawing",),
        9: ("drawing",),
        10: ("lead", "drawing"),
        11: ("drawing",),
        12: ("left", "right"),
    }
    for row in rows:
        if row["sample"] != "main":
            continue
        key = row["case"], row["model"], row["rep"]
        identity = (*key, row["arm"])
        if identity in observed:
            raise ValueError("Repeated main observation")
        observed.add(identity)
        # Detail may depend on a generated diagram. S03/S06 histories are
        # fixed across arms, so check their follow-up bodies too.
        submitted = row["requests"]
        if (
            row["case"] in (7, 10, 11)
            and submitted
            and submitted[-1]["part"] == "detail"
        ):
            submitted = submitted[:-1]
        parts = tuple(r["part"] for r in submitted)
        if row["ok"] and parts != required.get(row["case"]):
            raise ValueError(f"Missing or unexpected request parts for {identity}")
        hashes[key].add(signature(submitted))
    expected = set(itertools.product(range(1, 13), MODELS.values(), (0, 1), PRIMARY))
    if observed != expected:
        raise ValueError(f"Expected {len(expected)} main trials, got {len(observed)}")
    for key, values in hashes.items():
        if len(values) != 1 or None in values:
            raise ValueError(f"Unmatched logical requests for {key}")
    print(
        f"Verified {len(observed)} main trials and {len(hashes)} matched input groups."
    )


def summaries(level, rows, *, aggregate=False):
    keys = ["sample", "model", "arm"]
    if not aggregate:
        keys.append("case")
    if not aggregate and level == "request":
        keys.append("part")
    for index, items in grouped(rows, keys):
        meta = {"level": level, **index, "rows": len(items)}
        fields = sorted(set().union(*(r.keys() for r in items)))
        for field in fields:
            if field in RATES:
                data = [int(r[field]) for r in items if r.get(field) is not None]
                if data:
                    yield {
                        **meta,
                        "metric": field,
                        "n": len(data),
                        "rate": round(statistics.mean(data), 6),
                        "sum": sum(data),
                    }
            elif field.endswith(("_ms", "_tokens", "_s")) or field in SCALARS:
                data = [
                    r[field]
                    for r in items
                    if r.get("success", True) and num(r.get(field))
                ]
                if data:
                    n, p50, p90 = stats(data)
                    yield {
                        **meta,
                        "metric": field,
                        "n": n,
                        "p50": p50,
                        "p90": p90,
                        "sum": sum(data)
                        if field in TOKENS or field in ("event_count", "body_bytes")
                        else None,
                    }


def split(rows):
    for key in ("reused", "cache_hit"):
        for index, items in grouped(
            rows, ["sample", "model", "case", "arm", "part", key]
        ):
            value = index.pop(key)
            if value is None:
                continue
            out = {**index, "factor": key, "value": value, "n": len(items)}
            for field in (
                "useful_ms",
                "elapsed_ms",
                "sent_ms",
                "cached_tokens",
                "input_tokens",
            ):
                n, p50, p90 = stats([r.get(field) for r in items])
                out.update({field + "_n": n, field + "_p50": p50, field + "_p90": p90})
            yield out


def comparisons(level, rows):
    keys = ["study", "model", "case", "rep"] + (["part"] if level == "request" else [])
    for meta, group in grouped(rows, keys):
        lookup = {r["arm"]: r for r in group}
        case = meta["case"]
        choices = [
            "AB",
            "AC",
            "AE",
            "BC",
            "BE",
            "BD",
            "DE",
            "EF",
            "EG",
            "DG",
            "BH",
            "AH",
            "EH",
        ]
        choices = {
            15: ["AK", "AL", "LB", "KB"],
            16: ["HZ", "EW"],
            17: ["HZ", "EW"],
            18: ["NP"],
        }.get(case, choices)
        for comparison in choices:
            left, right = (lookup.get(a) for a in comparison)
            if not left or not right or not left["success"] or not right["success"]:
                continue
            group = (
                left["sample"] if right["sample"] == left["sample"] else "validation"
            )
            out = {
                **meta,
                "block": left.get("block"),
                "sample": group,
                "level": level,
                "comparison": comparison,
                "left": left["id"],
                "right": right["id"],
            }
            full = (
                left["request_hash"] and left["request_hash"] == right["request_hash"]
            )
            first = full or (
                level == "turn"
                and left["initial_hash"]
                and left["initial_hash"] == right["initial_hash"]
            )
            if not first:
                continue
            if level == "request":
                out.update(
                    left_reused=left.get("reused"),
                    right_reused=right.get("reused"),
                    right_incremental=right.get("incremental"),
                    left_cached=left.get("cached_tokens"),
                    right_cached=right.get("cached_tokens"),
                )
            elif "ui_complete" in left and "ui_complete" in right:
                out["both_ui_complete"] = left["ui_complete"] and right["ui_complete"]
            out.update(full_match=bool(full))
            # Case 18 compares two strategies for the same logical generation.
            # Include the additional preparation call in time and token cost.
            prewarm = case == 18 and comparison == "NP" and level == "turn"
            for k in [
                "useful_ms",
                "paid_useful_ms",
                "first_text_ms",
                "first_args_ms",
                "sent_ms",
                "send_ms",
                "network_to_decode_ms",
                "decode_to_provider_ms",
                "provider_to_ui_ms",
                "ui_queue_ms",
                "provider_ms",
                "created_ms",
                "first_item_ms",
                "first_reasoning_item_ms",
                "first_reasoning_ms",
                "first_content_ms",
                "first_tool_ms",
                "provider_text_ms",
                "provider_args_ms",
                "terminal_ms",
                *INTERVALS,
                "args_done_ms",
                "args_span_ms",
                "text_span_ms",
                "burst_ms",
                "first_event_ms",
                "effective_silence_ms",
                "max_read_gap_ms",
                "output_gap_p90_ms",
                "elapsed_ms",
                "paid_elapsed_ms",
                "card_visible_ms",
                "paid_card_visible_ms",
                "sentence_visible_ms",
                "paid_sentence_visible_ms",
                "ink_ms",
                "ink_group_ms",
                "last_mark_ms",
                "card_complete_ms",
                "compiler_end_ms",
                "cpu_ms",
                "body_bytes",
                "payload_bytes",
                "frame_bytes",
                "encoded_bytes",
                *TOKENS,
            ]:
                # A generated prefix may differ at stage two, even when stage one
                # is identical. Later endpoints cannot be compared as matched.
                if (
                    not full
                    and not prewarm
                    and k
                    not in (
                        "useful_ms",
                        "paid_useful_ms",
                        "provider_ms",
                        "first_text_ms",
                    )
                ):
                    continue
                if num(left.get(k)) and num(right.get(k)):
                    out[k] = round(right[k] - left[k], 6)
            yield out


def contrasts(pairs):
    # A positive difference means the second arm took longer.
    for meta, group in grouped(pairs, ["sample", "level", "comparison"]):
        if meta["level"] == "turn":
            strata = {
                "all": group,
                "first": [p for p in group if p["rep"] == p.get("block")],
                "second": [p for p in group if p["rep"] != p.get("block")],
                "ui": [p for p in group if p["case"] in (5, 7, 8, 9, 10, 11, 14)],
                "valid_cards": [p for p in group if p.get("both_ui_complete")],
            }
        else:
            strata = {
                "all": group,
                "both_new": [
                    p for p in group if p["left_reused"] is p["right_reused"] is False
                ],
                "both_reused": [
                    p for p in group if p["left_reused"] is p["right_reused"] is True
                ],
                "new_vs_reused": [
                    p
                    for p in group
                    if p["left_reused"] is False and p["right_reused"] is True
                ],
                "continuation": [p for p in group if p["right_incremental"]],
                "same_cache": [
                    p
                    for p in group
                    if p["left_cached"] is not None
                    and p["left_cached"] == p["right_cached"]
                ],
                "same_positive_cache": [
                    p
                    for p in group
                    if p["left_cached"] and p["left_cached"] == p["right_cached"]
                ],
                "tool_chain": [
                    p for p in group if p["case"] == 6 and p["part"] in ("leg2", "leg3")
                ],
                "chat_followup": [
                    p for p in group if p["case"] == 3 and p["part"] == "followup"
                ],
            }
        for stratum, items in strata.items():
            for model in ("all", *MODELS.values()):
                selected = [p for p in items if model == "all" or p["model"] == model]
                if not selected:
                    continue
                fields = sorted(set().union(*(r.keys() for r in selected)))
                for field in fields:
                    if not (field.endswith(("_ms", "_tokens", "_bytes"))):
                        continue
                    values = [p[field] for p in selected if field in p]
                    blocks = [
                        statistics.median(row[field] for row in group_rows)
                        for _, group_rows in grouped(
                            [p for p in selected if field in p],
                            ["study", "case", "model"],
                        )
                    ]
                    n, p50, p90 = stats(values)
                    if n:
                        low, high = median_interval(blocks)
                        yield {
                            **meta,
                            "stratum": stratum,
                            "model": model,
                            "metric": field,
                            "n": n,
                            "negative": sum(v < 0 for v in values),
                            "p50": p50,
                            "p90": p90,
                            "blocks": len(blocks),
                            "block_median": quantile(blocks, 0.5),
                            "block_low_95": low,
                            "block_high_95": high,
                            "block_sign_p": sign_test(blocks),
                        }


def write_csv(path, items):
    items = list(items)
    fields = list(dict.fromkeys(k for x in items for k in x))
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fields)
        writer.writeheader()
        writer.writerows(items)


def http_attempts(rows):
    for turn in rows:
        for index, request in enumerate(turn["requests"], 1):
            for number, attempt in enumerate(request.get("http_attempts", ()), 1):
                yield {
                    **attempt,
                    **ids(turn),
                    "part": request["part"],
                    "request": index,
                    "attempt": number,
                }


def write_streams(folder, rows):
    for prop, file, extra in (
        ("events", "events", ["decoded_ms", "kind", "source_index"]),
        ("network_reads", "network_reads", ["read_ms", "bytes"]),
    ):
        with (folder / (file + ".csv")).open(
            "w", newline="", encoding="utf-8-sig"
        ) as f:
            writer = csv.writer(f)
            header = ["id", "part", "index", *extra, "shared_reads"]
            if prop == "network_reads":
                header.append("before_sent")
            writer.writerow(header)
            for t in rows:
                for r in t["requests"]:
                    for i, entry in enumerate(r[prop], 1):
                        line = [t["id"], r["part"], i, *entry, r["shared_reads"]]
                        if prop == "network_reads":
                            end = r.get("sent_ms")
                            line.append(entry[0] < end if end is not None else None)
                        writer.writerow(line)


def package(rows, folder, local, font=None):
    check_observations(rows)
    for t in rows:
        for r in t["requests"]:
            annotate(t, r)
    if not local.keys() <= {"replay", "timeouts"}:
        raise ValueError("Unknown local control")
    check_sse_controls(
        r for r in local.get("replay", ()) if r["transport"] in ("http_sse", "json_sse")
    )
    local = clean(local)
    turns = list(map(turn, rows))
    requests = [request(t, r) for t in rows for r in t["requests"]]
    sockets = [
        {
            **ids(t),
            "number": i + 1,
            **{k: v for k, v in s.items() if not isinstance(v, (list, dict))},
        }
        for t in rows
        for i, s in enumerate(t.get("warmup", {}).get("sockets", []))
    ]
    pairs = [*comparisons("turn", turns), *comparisons("request", requests)]
    effects = list(contrasts(pairs))
    folder.mkdir(exist_ok=True, parents=True)
    write_csv(folder / "turns.csv", turns)
    write_csv(folder / "requests.csv", requests)
    write_csv(folder / "handshakes.csv", sockets)
    write_csv(folder / "http_attempts.csv", http_attempts(rows))
    write_csv(
        folder / "pool_events.csv",
        (
            {**ids(t), "request": index, "attempt": number, **event}
            for t in rows
            for index, r in enumerate(t["requests"], 1)
            for number, attempt in enumerate(r.get("http_attempts", ()), 1)
            for event in attempt.get("pool_events", ())
        ),
    )
    write_csv(
        folder / "summary.csv",
        itertools.chain(
            summaries("turn", turns),
            summaries("request", requests),
            summaries("handshake", sockets),
        ),
    )
    primary = [r for r in turns if r["sample"] == "main"]
    primary_requests = [r for r in requests if r["sample"] == "main"]
    write_csv(
        folder / "aggregate.csv",
        (
            result
            for level, sample in (("turn", primary), ("request", primary_requests))
            for result in summaries(
                level,
                [*sample, *({**r, "model": "all"} for r in sample)],
                aggregate=True,
            )
        ),
    )
    write_csv(folder / "strata.csv", split(requests))
    write_csv(folder / "pairs.csv", pairs)
    write_csv(folder / "contrasts.csv", effects)
    write_streams(folder, rows)
    for label, data in local.items():
        write_csv(
            folder / (label + ".csv"),
            [{k: v for k, v in r.items() if not isinstance(v, list)} for r in data],
        )
    data = {
        "schema": 1,
        "baseline": BASE,
        "arms": ARMS,
        "cases": CASES,
        "units": {
            "time": "ms except *_s, UTC start",
            "size": "bytes",
            "tokens": "observed usage",
            "fraction": "0 to 1",
        },
        "events": ["decoded_ms", "kind", "raw_http_chunk_or_ws_read_1based"],
        "network_reads": ["read_ms", "bytes"],
        "turns": rows,
        "local": local,
        "effects": [
            e
            for e in effects
            if e["model"] == "all"
            and e["metric"]
            in (
                "useful_ms",
                "paid_useful_ms",
                "sent_ms",
                "elapsed_ms",
                "card_visible_ms",
                "paid_card_visible_ms",
                "cpu_ms",
            )
            and e["sample"] in ("main", "validation")
            and (
                (e["stratum"] == "all" and e["level"] == "turn")
                or (
                    e["stratum"] in ("new_vs_reused", "both_reused")
                    and e["level"] == "request"
                )
            )
        ],
    }
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    (folder / "report.json").write_text(body, encoding="utf-8")
    if (HERE / "report.html").exists():
        html = (HERE / "report.html").read_text()
        styles = (HERE / "report.css").read_text()
        if font:
            styles = (font / "font.css").read_text() + "\n" + styles
            license_text = (font / "OFL.txt").read_text()
            (folder / "OFL.txt").write_text(license_text)
            styles = "/*\n" + license_text + "\n*/\n" + styles
        app = (HERE / "report.js").read_text()
        html = (
            html.replace("/* STYLES */", styles)
            .replace("/* SCRIPT */", app)
            .replace("__DATA__", body.replace("<", r"\u003c"))
        )
        (folder / "index.html").write_text(html, encoding="utf-8")
    print(
        f"{len(turns)} turns, {len(requests)} requests, {len(pairs)} matched comparisons."
    )
    print(f"Primary sample includes {sum(t['sample'] == 'main' for t in turns)} turns.")


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--main", help="Comma-separated trace labels")
    source.add_argument(
        "--from-report", type=Path, help="Rebuild offline from report.json"
    )
    parser.add_argument("--validation", default="")
    parser.add_argument("--controls", default="")
    parser.add_argument(
        "--require-matrix",
        action="store_true",
        help="Verify both models and two A-G trials for all twelve main cases.",
    )
    parser.add_argument("--output", type=Path, default=ROOT / "dist/transport-v2.12.0")
    parser.add_argument("--font", type=Path)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--timeouts", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.from_report:
        if args.controls or args.validation or args.replay or args.timeouts:
            parser.error("An offline export already includes all traces")
        rows, local = load_export(args.from_report)
    else:
        rows = traces(
            [
                ("main", args.main),
                ("validation", args.validation),
                ("controls", args.controls),
            ]
        )
        local = {}
        for key in ("replay", "timeouts"):
            path = getattr(args, key)
            if path:
                local[key] = json.loads(path.read_text())
    if args.require_matrix:
        verify_primary(rows)
    package(rows, args.output, local, args.font)


if __name__ == "__main__":
    cli()
