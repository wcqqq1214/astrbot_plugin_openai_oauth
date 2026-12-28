"""Durations derived only from observed, ordered boundaries of one send."""

from __future__ import annotations

INTERVALS = {
    "dispatch_to_sent_ms": ("http_dispatch_ms", "sent_ms"),
    "sent_to_headers_ms": ("sent_ms", "headers_ms"),
    "headers_to_text_ms": ("headers_ms", "first_text_ms"),
    "text_to_provider_ms": ("first_text_ms", "provider_text_ms"),
    "sent_to_created_ms": ("sent_ms", "created_ms"),
    "created_to_item_ms": ("created_ms", "first_item_ms"),
    "created_to_item_network_ms": ("created_network_ms", "first_item_network_ms"),
    "item_to_provider_ms": ("first_item_ms", "provider_ms"),
    "provider_to_terminal_ms": ("provider_ms", "terminal_ms"),
    "terminal_tail_ms": ("terminal_ms", "elapsed_ms"),
    "terminal_network_to_exit_ms": ("terminal_network_ms", "elapsed_ms"),
    "terminal_to_drain_ms": ("terminal_ms", "drain_start_ms"),
    "drain_ms": ("drain_start_ms", "drain_end_ms"),
    "drain_to_exit_ms": ("drain_end_ms", "elapsed_ms"),
    "after_send_ms": ("sent_ms", "useful_ms"),
    "after_created_ms": ("created_ms", "useful_ms"),
    "send_to_network_ms": ("sent_ms", "useful_network_ms"),
    "network_to_provider_ms": ("useful_network_ms", "provider_ms"),
}


def add_stages(row):
    for field in INTERVALS:
        row.pop(field, None)
    if row.get("sends") != 1 or row.get("dispatches", 1) != 1:
        return
    # Old exports have item events but no item type or delta payload.
    if "first_item_ms" not in row:
        for ms, kind, _ in row.get("events", ()):
            if kind == "item":
                row["first_item_ms"] = ms
                break
    for field, (begin, end) in INTERVALS.items():
        if row.get("shared_reads") and "network" in field:
            continue
        a, b = row.get(begin), row.get(end)
        if type(a) in (int, float) and type(b) in (int, float) and 0 <= a <= b:
            row[field] = round(b - a, 3)
