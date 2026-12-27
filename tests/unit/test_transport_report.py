"""Check pairing, clocks, invalid samples and redaction without a live account."""

from __future__ import annotations

import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = Path(__file__).resolve().parents[1] / "transport_bench"
        with patch.object(sys, "path", [str(folder), *sys.path]):
            cls.a = importlib.import_module("analyze")

    def request(self, part="drawing", **values):
        return {
            "part": part,
            "request_hash": "1" * 64,
            "utc": "2026-12-26T12:00:00.000+00:00",
            "useful_ms": 40,
            "offset_ms": 2,
            "elapsed_ms": 90,
            "success": True,
            "sends": 1,
            "fallbacks": 0,
            "retries": 0,
            "interrupted": False,
            "body_bytes": 120,
            "input_tokens": 21,
            "cached_tokens": 12,
            "output_tokens": 5,
            "reasoning_tokens": 3,
            "total_tokens": 26,
            **values,
        }

    def row(self, arm, *requests, **extra):
        return {
            "study": "demo",
            "sample": "main",
            "model": "gpt-6.3-astra",
            "arm": arm,
            "rep": 0,
            "case": 11,
            "id": arm,
            "requests": requests or (self.request(),),
            "ok": True,
            "elapsed_ms": 97,
            **extra,
        }

    def test_quantiles_and_block_sign_test(self):
        self.assertEqual(self.a.stats([1, None, 5]), (2, 3, 4.6))
        self.assertEqual(self.a.stats([]), (0, None, None))
        self.assertEqual(self.a.sign_test([0, -4, -5, -6, 0]), 0.25)
        self.assertEqual(self.a.sign_test([1, -2, 0]), 1)
        self.assertIsNone(self.a.sign_test([]))
        self.assertEqual(self.a.median_interval(range(5)), (None, None))
        self.assertEqual(self.a.median_interval(range(6)), (0, 5))
        self.assertEqual(self.a.median_interval(range(24)), (6, 17))

    def test_turn_uses_relative_offsets_and_reports_warmup_separately(self):
        t = self.row(
            "G",
            self.request("lead", useful_ms=18, offset_ms=30),
            self.request(useful_ms=24),
            warmup={"elapsed_ms": 20},
        )
        actual = self.a.turn(t)
        self.assertEqual(actual["useful_ms"], 26)
        self.assertEqual(actual["paid_useful_ms"], 46)
        self.assertEqual(actual["elapsed_ms"], 97)
        self.assertEqual(actual["paid_elapsed_ms"], 117)
        self.assertEqual(actual["total_tokens"], 52)
        self.assertEqual(actual["cached_tokens"], 24)
        self.assertEqual(actual["cache_share"], round(24 / 42, 6))
        t["requests"][1].pop("input_tokens")
        self.assertIsNone(self.a.turn(t)["input_tokens"])

    def test_partial_card_never_counts_as_completed(self):
        t = self.row(
            "A",
            ui={"status": "interrupted"},
            render={"hidden": False, "card_visible_ms": 20, "settled_ms": 92},
        )
        actual = self.a.turn(t)
        self.assertFalse(actual["ui_complete"])
        self.assertEqual(actual["card_visible_ms"], 20)
        self.assertNotIn("card_complete_ms", actual)
        t["ui"]["status"] = "complete"
        self.assertEqual(self.a.turn(t)["card_complete_ms"], 92)
        t["render"]["hidden"] = True
        self.assertNotIn("card_visible_ms", self.a.turn(t))

    def test_mismatched_prefix_drops_completion_but_keeps_equal_initial_pair(self):
        first = self.row("B", self.request(), self.request("detail"))
        second = self.row(
            "E",
            self.request(useful_ms=30),
            self.request("detail", request_hash="2" * 64),
        )

        def match():
            return list(
                self.a.comparisons("turn", list(map(self.a.turn, (first, second))))
            )

        (pair,) = match()
        self.assertFalse(pair["full_match"])
        self.assertNotIn("elapsed_ms", pair)
        self.assertNotIn("total_tokens", pair)
        self.assertEqual(pair["useful_ms"], -10)
        second["requests"][0]["request_hash"] = "3" * 64
        self.assertEqual(match(), [])

    def test_concurrent_http2_read_is_not_attributed_to_a_stream(self):
        t = self.row("C", case=10)
        r = self.request(
            protocol="HTTP/2",
            reused=True,
            network_to_decode_ms=50,
            terminal_network_ms=54,
            terminal_ms=62,
            useful_network_ms=1,
            network_bytes=15,
            network_reads=[[1, 15]],
            raw_to_decode_ms=0.25,
        )
        self.a.annotate(t, r)
        result = self.a.request(t, r)
        self.assertTrue(result["shared_reads"])
        self.assertNotIn("network_to_decode_ms", result)
        self.assertNotIn("useful_network_ms", result)
        self.assertNotIn("terminal_network_to_exit_ms", result)
        self.assertEqual(result["raw_to_decode_ms"], 0.25)
        self.assertEqual(r["network_reads"], [[1, 15]])

    def test_single_send_stages_and_partial_historical_events(self):
        r = self.request(
            sent_ms=5,
            created_ms=12,
            events=[[12, "created", 1], [32, "item", 3], [35, "item", 3]],
            provider_ms=41,
            terminal_network_ms=61,
            terminal_ms=65,
            drain_start_ms=70,
            drain_end_ms=84,
        )
        t = self.row("B", r)
        self.a.annotate(t, r)
        result = self.a.request(t, r)
        self.assertEqual(result["first_item_ms"], 32)
        self.assertEqual(result["sent_to_created_ms"], 7)
        self.assertEqual(result["created_to_item_ms"], 20)
        self.assertEqual(result["item_to_provider_ms"], 9)
        self.assertEqual(result["provider_to_terminal_ms"], 24)
        self.assertEqual(result["terminal_tail_ms"], 25)
        self.assertEqual(result["terminal_network_to_exit_ms"], 29)
        self.assertEqual(result["terminal_to_drain_ms"], 5)
        self.assertEqual(result["drain_ms"], 14)
        self.assertEqual(result["drain_to_exit_ms"], 6)
        self.assertNotIn("first_content_ms", result)
        self.assertNotIn("http_eof_ms", result)

    def test_omit_cross_attempt_missing_or_reversed_stage_boundaries(self):
        for r in (
            self.request(sends=2, retries=1, sent_ms=1, created_ms=2, first_item_ms=5),
            self.request(
                dispatches=2, retries=1, sent_ms=1, created_ms=2, first_item_ms=5
            ),
            self.request(sent_ms=10, created_ms=8, first_item_ms=5),
            self.request(sent_ms=1, first_item_ms=12),
        ):
            t = self.row("H", r)
            self.a.annotate(t, r)
            result = self.a.request(t, r)
            self.assertNotIn("sent_to_created_ms", result)
            self.assertNotIn("created_to_item_ms", result)
            self.assertNotIn("drain_ms", result)

    def test_warmup_strategy_includes_second_send_and_tokens(self):
        first = self.row("N", self.request("generate"), case=18)
        second = self.row(
            "P",
            self.request("prepare", output_tokens=0, total_tokens=21),
            self.request("generate", offset_ms=80),
            case=18,
            elapsed_ms=182,
        )
        (pair,) = self.a.comparisons("turn", [self.a.turn(t) for t in (first, second)])
        self.assertFalse(pair["full_match"])
        self.assertEqual(pair["total_tokens"], 21)
        self.assertEqual(pair["elapsed_ms"], 85)

    def test_http_attempts_export_failure_separately_without_payloads(self):
        attempts = [
            {
                "failed_phase": "proxy_tls",
                "failed_proxy_tls_ms": 23.4,
                "error": "sensitive",
            },
            {"proxy_status": 200, "proxy_connect_ms": 8.2, "tls_ms": 7, "sent_ms": 22},
        ]
        r = self.a.clean(self.request(dispatches=2, retries=1, http_attempts=attempts))
        t = self.row("H", r)
        self.assertNotIn("http_attempts", self.a.request(t, r))
        rows = list(self.a.http_attempts([t]))
        self.assertEqual([i["attempt"] for i in rows], [1, 2])
        self.assertEqual([i["request"] for i in rows], [1, 1])
        self.assertNotIn("sent_ms", rows[0])
        self.assertEqual(rows[0]["error"], "request_error")
        self.assertEqual(rows[1]["proxy_status"], 200)
        with self.assertRaises(ValueError):
            self.a.clean(
                {"http_attempts": [{"failed_phase": "https://private.invalid"}]}
            )

    def test_offline_export_rebuilds_from_redacted_rows(self):
        row = self.row("B")
        row["id"] = "demo-11-astra-B1"
        data = {"schema": 1, "baseline": self.a.BASE, "turns": [row], "local": {}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            path.write_text(json.dumps(data))
            rows, local = self.a.load_export(path)
            self.assertEqual(rows, json.loads(path.read_text())["turns"])
            self.assertEqual(local, {})
            row["id"] = "fake"
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "Invalid observation"):
                self.a.load_export(path)

    def test_unpaired_validation_keeps_the_observation_as_a_supplement(self):
        source = []
        for arm, rep in (("F", 0), ("F", 1), ("H", 0)):
            row = self.row(arm, rep=rep, case=6)
            for field in ("id", "study", "sample"):
                row.pop(field)
            source.append(json.dumps(row))
        with tempfile.TemporaryDirectory() as directory:
            lab = Path(directory)
            (lab / "chain.jsonl").write_text("\n".join(source))
            with patch.object(self.a, "LAB", lab):
                rows = self.a.traces([("validation", "chain")])
        self.assertEqual(
            [row["sample"] for row in rows], ["validation", "supplement", "validation"]
        )

    def test_matrix_requires_all_arms_and_matching_logical_inputs(self):
        parts = (
            "chat",
            "essay",
            "lookup followup",
            "lookup",
            "card_tool",
            "leg1 leg2 leg3",
            "drawing",
            "drawing",
            "drawing",
            "lead drawing",
            "drawing detail",
            "left right",
        )
        rows = [
            self.row(
                arm,
                *(self.request(part) for part in sequence.split()),
                case=case,
                model=model,
                rep=rep,
            )
            for case, sequence in enumerate(parts, 1)
            for model in self.a.MODELS.values()
            for arm in "ABCDEFG"
            for rep in (0, 1)
        ]
        with patch("builtins.print"):
            self.a.verify_primary(rows)
        with self.assertRaisesRegex(ValueError, "Expected 336"):
            self.a.verify_primary(rows[:-1])
        shortened = [
            {**row, "requests": row["requests"][:-1]} if row["case"] == 6 else row
            for row in rows
        ]
        with self.assertRaisesRegex(ValueError, "request parts"):
            self.a.verify_primary(shortened)
        rows[0]["requests"][0]["request_hash"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "Unmatched logical requests"):
            self.a.verify_primary(rows)

    def test_silence_reconstruction_requires_a_provable_maximum(self):
        t = self.row("E")
        r = self.request(last_useful_ms=70, burst_ms=30)
        self.a.annotate(t, r)
        self.assertEqual(r["effective_silence_ms"], 40)
        r = self.request(useful_ms=5, last_useful_ms=70, burst_ms=65)
        self.a.annotate(t, r)
        self.assertNotIn("effective_silence_ms", r)

    def test_proxy_setup_does_not_inflate_gaps_between_response_reads(self):
        r = self.request(
            sent_ms=900,
            network_reads=[[15, 39], [950, 1000], [1010, 220]],
        )
        result = self.a.request(self.row("B"), r)
        self.assertEqual(result["max_read_gap_ms"], 60)
        self.assertEqual(result["post_send_reads"], 2)
        self.assertEqual(result["post_send_bytes"], 1220)
        self.assertEqual(r["network_reads"][0], [15, 39])

    def test_export_checks_transport_identity_and_usage_on_rebuild(self):
        r = self.request(
            high=True,
            store_false=True,
            high_ack=True,
            model_ack="gpt-6.3-astra",
            protocol="WS",
            incremental=True,
            parent_ack=True,
            terminal="completed",
            event_count=1,
            events=[[90, "completed", 1]],
        )
        self.a.check_observations([self.row("F", r)])
        for key, invalid in (
            ("high_ack", False),
            ("model_ack", "gpt-6.2-sol"),
            ("store_false", False),
            ("protocol", "HTTP/2"),
            ("parent_ack", False),
            ("terminal", "incomplete"),
            ("event_count", 2),
            ("total_tokens", 20),
        ):
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.a.check_observations([self.row("F", {**r, key: invalid})])
        with self.assertRaisesRegex(ValueError, "continuation"):
            self.a.check_observations([self.row("E", r)])
        self.a.check_observations(
            [self.row("E", self.request(success=False), ok=False)]
        )

    def test_do_not_pool_typed_controls_across_drain_policies(self):
        old = self.request(success=False)
        new = self.request(success=False, sse_control_version=2)
        for arm in ("B", "C", "L"):
            before = self.row(arm, old, ok=False)
            after = self.row(arm, new, ok=False)
            self.a.check_observations([before])
            self.a.check_observations([after])
            with (
                self.subTest(arm=arm),
                self.assertRaisesRegex(ValueError, "SSE control"),
            ):
                self.a.check_observations([before, after])

    def test_local_replays_keep_typed_controls_on_one_policy(self):
        old = {"transport": "http_sse"}
        new = {**old, "sse_control_version": 2}
        socket = {"transport": "websocket", "sse_control_version": None}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for batch in ([old, new], [old, {**new, "transport": "json_sse"}]):
                with self.assertRaisesRegex(ValueError, "SSE control"):
                    self.a.package([], folder, {"replay": batch})
            self.a.package([], folder, {"replay": [socket, new]})

    def test_unmeasured_encoded_bytes_are_not_inferred_from_body_length(self):
        for extra, measured in (
            ({"frame_bytes": 66}, 66),
            ({"payload_bytes": 57}, 57),
            ({}, None),
        ):
            r = self.a.request(self.row("H"), self.request(**extra))
            self.assertEqual(r.get("encoded_bytes"), measured)
            self.assertEqual(r["body_bytes"], 120)

    def test_first_iteration_uses_block_start_for_nondefault_run_lengths(self):
        pairs = []
        for rep in (3, 4, 5):
            a = self.row("B", rep=rep, block=3)
            b = self.row("E", self.request(useful_ms=40 + rep), rep=rep, block=3)
            pairs.extend(self.a.comparisons("turn", [self.a.turn(a), self.a.turn(b)]))
        values = {
            x["stratum"]: x["p50"]
            for x in self.a.contrasts(pairs)
            if x["model"] == "all" and x["metric"] == "useful_ms"
        }
        self.assertEqual(values["first"], 3)
        self.assertEqual(values["second"], 4.5)

    def test_redaction_rejects_unexpected_strings_and_drops_exception_details(self):
        self.assertEqual(
            self.a.clean({"error": "secret", "frames": [["local path"]]}),
            {"error": "request_error"},
        )
        for record in (
            {"content": "secret"},
            {"utc": "bad"},
            {"events": [[0, "private", 1]]},
        ):
            with self.assertRaises(ValueError):
                self.a.clean(record)
