"""Fail-closed matching of the backend's connection-local previous response."""

from __future__ import annotations

import unittest
from copy import deepcopy
from dataclasses import asdict

from src.continuation import Continuation


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.request = {
            "model": "test",
            "instructions": "private instructions",
            "input": [{"role": "user", "content": "private prompt"}],
            "tools": [{"type": "function", "name": "fetch"}],
            "tool_choice": "auto",
            "reasoning": {"effort": "high"},
            "prompt_cache_key": "key",
            "store": False,
            "stream": True,
        }
        self.message = {
            "type": "message",
            "role": "assistant",
            "content": "private text",
        }
        self.reply = {
            "id": "previous",
            "status": "completed",
            "model": "test",
            "output": [
                {
                    **self.message,
                    "id": "message-id",
                    "phase": "final_answer",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": self.message["content"],
                            "annotations": [],
                            "logprobs": [],
                        }
                    ],
                }
            ],
        }
        self.tail = {"role": "user", "content": "follow-up"}
        self.next = {
            **self.request,
            "input": [*self.request["input"], self.message, self.tail],
        }

    def test_exact_continuation_keeps_no_raw_history_and_never_mutates_callers(self):
        state = Continuation.completed(self.request, self.reply)
        self.assertIsNotNone(state)
        self.assertNotIn("private", repr(asdict(state)))
        self.assertNotIn("previous", repr(state))
        saved = deepcopy(self.next)
        full = state.extend(self.next)
        self.assertEqual(
            full,
            {**self.request, "input": [self.tail], "previous_response_id": "previous"},
        )
        self.assertEqual(self.next, saved)
        # The next digest represents the full logical conversation, not its wire delta.
        again = Continuation.completed(self.next, {**self.reply, "id": "second"})
        next_turn = {
            **self.next,
            "input": [*self.next["input"], self.message, self.tail],
        }
        self.assertEqual(again.extend(next_turn)["previous_response_id"], "second")
        self.assertIs(state.extend(self.request), self.request)

    def test_changed_earlier_input_or_settings_require_full_request(self):
        state = Continuation.completed(self.request, self.reply)
        for change in (
            {"instructions": "updated"},
            {"tools": []},
            {"tool_choice": "none"},
            {"model": "other"},
            {"reasoning": {"effort": "medium"}},
            {"prompt_cache_key": "other"},
            {"service_tier": "priority"},
            {"metadata": {"tag": "changed"}},
            {"input": [self.message, self.tail]},
            {"input": self.next["input"][:-1]},
            {
                "input": [
                    {**self.request["input"][0], "content": "edited"},
                    self.message,
                    self.tail,
                ]
            },
            {
                "input": [
                    self.request["input"][0],
                    {**self.message, "content": " edited"},
                    self.tail,
                ]
            },
            {"input": list(reversed(self.next["input"]))},
            {"input": "wrong type"},
        ):
            with self.subTest(field=next(iter(change))):
                changed = {**self.next, **change}
                self.assertIs(state.extend(changed), changed)

    def test_encrypted_reasoning_and_tool_arguments_must_match_exactly(self):
        reason = {"type": "reasoning", "summary": [], "encrypted_content": "opaque"}
        tool = {
            "type": "function_call",
            "name": "fetch",
            "call_id": "a",
            "arguments": '{"n":1}',
        }
        result = {"type": "function_call_output", "call_id": "a", "output": "hello"}
        reply = {
            **self.reply,
            "output": [
                {**reason, "id": "r"},
                {**tool, "id": "f", "status": "completed"},
            ],
        }
        state = Continuation.completed(self.request, reply)
        prefix = [*self.request["input"], reason, tool]
        next_turn = {**self.request, "input": [*prefix, result]}
        self.assertEqual(state.extend(next_turn)["input"], [result])
        for idx, changed in (
            (1, {"encrypted_content": "substituted"}),
            (2, {"call_id": "b"}),
            (2, {"name": "different"}),
            (2, {"arguments": '{"n": 1}'}),
        ):
            altered = deepcopy(next_turn)
            altered["input"][idx].update(changed)
            self.assertIs(state.extend(altered), altered)

    def test_incomplete_or_lossy_output_cannot_become_a_parent(self):
        for change in (
            {"status": "incomplete"},
            {"model": "different"},
            {"id": ""},
            {"error": {"code": "error"}},
            {"incomplete_details": {"reason": "content_filter"}},
            {"output": None},
            {"output": []},
            {"output": [None]},
            {"output": [{"type": "reasoning"}]},
            {"output": [{"type": "web_search_call"}]},
            {"output": [{"type": "function_call", "arguments": "{}"}]},
            {"output": [{**self.reply["output"][0], "phase": "commentary"}]},
            {"output": [{**self.reply["output"][0], "content": [{"type": "refusal"}]}]},
            {
                "output": [
                    {
                        **self.reply["output"][0],
                        "content": [
                            {"type": "output_text", "text": "x", "annotations": [{}]}
                        ],
                    }
                ]
            },
        ):
            self.assertIsNone(
                Continuation.completed(self.request, {**self.reply, **change})
            )
