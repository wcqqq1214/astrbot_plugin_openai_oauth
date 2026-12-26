"""Use Intelligent UI's checked compiler and renderer in an isolated test host."""

from __future__ import annotations

import asyncio
import json
import subprocess
from copy import copy
from pathlib import Path
from types import SimpleNamespace

from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import ProviderRequest
from astrbot.core.agent.tool import ToolSet
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.register import llm_tools
from astrbot.core.star.context import Context as HostContext
from astrbot_plugin_intelligent_ui import main as ui
from astrbot_plugin_intelligent_ui import prompts
from astrbot_plugin_intelligent_ui.schema import Answer
from astrbot_plugin_intelligent_ui.streaming import (
    ArgumentDecoder,
    Progress,
    stream_card,
)
from metrics import clock
from renderer import Renderer
from run import PinnedUI
from scenarios import Work

UI_ROOT = Path(ui.__file__).parent
SINGLE_CALL = "91fbcf6be1869d76580f49b2569027b7b50562bd"
FIXED_PREFIX = """<Timeline id="t" label="转动" duration={5}/>
<Let a={2*pi*t} dx={30*cos(a)} dy={30*sin(a)}/>
<Scene label="偏心销与滑架" height={220}>
<Circle p={[155,110,50]} hollow/>
<Line p={[155,110,155+dx,110+dy]}/>
<Rect p={[150+dx,65,10,90]} hollow color="orange"/>
<Dot p={[155+dx,110+dy]} color="orange"/>
"""


def single_guide():
    # Read the archived, one-stage drawing contract without changing either checkout.
    module = {}
    code = subprocess.check_output(
        ["git", "show", f"{SINGLE_CALL}:prompts.py"], cwd=UI_ROOT
    )
    exec(compile(code, "prompts.py", "exec"), module)  # noqa: S102 - fixed local test fixture
    return module["stream_guide"]([])


class MeasuredProgress(Progress):
    def publish(self, *args, **kwargs):
        super().publish(*args, **kwargs)
        if self.header:
            self.emit(self.snapshot(self.header, len(self._steps)))


class Cards:
    def __init__(self, args):
        self.renderer = (
            Renderer(args.ui_port, PinnedUI().read("views/answer/index.html"))
            if args.ui_port
            else None
        )
        self.prompts = json.loads(Path(__file__).with_name("fixtures.json").read_text())
        self.single = single_guide()

    async def lead(self, provider, tools):
        # Build the same WebChat contract and tool schema as the plugin's prepare hook.
        async def permission(ctx):
            return None

        # Mirror Intelligent UI's isolated WebChat test fixture. No real tool runs.
        tool = copy(tools.get_tool(ui.TOOL))
        tool.handler_module_path = ui.__name__
        tool.check_permission = permission
        tools = ToolSet(tools=[tool])

        class Host(HostContext):
            def __init__(self):
                pass

            async def get_using_provider_async(self, **kwargs):
                return provider

            def get_config(self, umo):
                return {"platform_settings": {"rate_limit": {"time": 60, "count": 30}}}

        message = AstrBotMessage()
        message.type = "FriendMessage"
        message.message = []
        message.sender = MessageMember("fixture")
        message.message_str = self.prompt
        message.message_id = "synthetic"
        meta = PlatformMetadata(
            "webchat", "Test", "webchat", support_ui_interaction=True
        )
        event = AstrMessageEvent(self.prompt, message, meta, "bench")
        event.set_extra("enable_streaming", True)
        req = ProviderRequest(
            prompt=self.prompt, func_tool=tools, model=provider.get_model()
        )
        plugin = ui.IntelligentUI(Host())
        try:
            await plugin.prepare(event, req)
            if not event.get_extra(ui.TURN).draft:
                raise ValueError("Expected the parallel opening contract")
            return Work(
                "lead",
                self.prompt,
                req.system_prompt,
                tools=req.func_tool,
                consumer=self,
            )
        finally:
            await plugin.terminate()

    async def plan(self, case, rep, provider):
        self.case = case
        self.id = {
            5: ("daily", "air"),
            7: ("simple", "daily"),
            8: ("lift", "curve"),
            9: ("roll", "motion"),
            10: ("daily", "air"),
            11: ("orbit", "lift"),
            14: ("orbit", "orbit"),
        }[case][rep % 2]
        self.prompt = self.prompts.get(
            self.id,
            "做一个交互计算卡片。我每天往返通勤共 40 分钟，可以调节每周到办公室的天数（1 到 5 天，默认 3 天），直观看到每周通勤总时长和与五天相比省下的时间。",
        )
        self.columns = prompts.input_columns(self.prompt)
        tools = ToolSet(tools=[llm_tools.get_func(ui.TOOL)])
        if case == 5:
            guide = prompts.GUIDE + prompts.column_guide(self.columns)
            return [
                Work(
                    "card_tool",
                    self.prompt,
                    guide,
                    tools=tools,
                    choice="required",
                    consumer=self,
                )
            ]
        if case == 14:
            return [self.detail(FIXED_PREFIX)]
        guide = self.single if case in (8, 9) else prompts.stream_guide(self.columns)
        doc = Work("drawing", self.prompt, guide, choice="none", consumer=self)
        if case == 10:
            return [await self.lead(provider, tools), doc]
        return [doc]

    def detail(self, prefix):
        return Work(
            "detail",
            "Continue from the next element and finish the answer.",
            prompts.stream_guide(self.columns, detail=True),
            contexts=[
                {"role": "user", "content": self.prompt},
                {"role": "assistant", "content": prefix},
            ],
            choice="none",
            consumer=self,
        )

    async def prepare(self, row):
        if self.renderer:
            await self.renderer.prepare(row)

    async def begin(self, row, zero):
        self.zero = zero
        self.row = row
        row["fixture"] = self.id
        self.info = row["ui"] = {"publications": 0}
        self.progress = MeasuredProgress(("reader", "synthetic"), [], parallel=True)
        self.progress.header = None
        self.progress.emit = self.publish
        self.tool_decoder = ArgumentDecoder(self.columns)
        self.queue = asyncio.Queue()
        self.gate = asyncio.Event()
        self.next_request = asyncio.get_running_loop().create_future()
        self.writer = None
        self.title = "交互图解"
        if self.renderer:
            self.renderer.emit("start")
        if self.case != 5:
            if self.case != 10:
                self.gate.set()
            if self.case == 14:
                self.queue.put_nowait(
                    (
                        None,
                        SimpleNamespace(
                            role="assistant",
                            is_chunk=True,
                            completion_text=FIXED_PREFIX,
                        ),
                    )
                )
            self.writer = asyncio.create_task(self.render())

    def stamp(self, field):
        return self.info.setdefault(field, round((clock() - self.zero) * 1000, 3))

    def publish(self, data):
        self.stamp("card_ready_ms")
        self.info["publications"] += 1
        self.info["status"] = data.get("progress", {}).get("status", "complete")
        if self.renderer:
            self.renderer.emit("view", data)

    def args(self, t, token, fragment):
        if self.case != 5 or not self.tool_decoder:
            return None
        if fragment.strip() and "args_ingest_ms" not in t.row:
            now = t.first("args_ingest_ms")
            t.row["provider_to_ui_ms"] = round(now - t.row["provider_args_ms"], 3)
        try:
            preview = self.tool_decoder.feed(fragment)
        except (ValueError, TypeError, RecursionError):
            self.tool_decoder = None
            return None
        if preview:
            self.publish(
                {
                    **preview,
                    "progress": {"status": "live", "early": True},
                    "saved": False,
                }
            )
            return True
        return None

    def text(self, t, chunk):
        part = t.row["part"]
        if part in ("lead", "card_tool"):
            if self.renderer:
                self.renderer.emit("text", chunk.completion_text)
        else:
            if chunk.completion_text.strip() and "text_ingest_ms" not in t.row:
                now = t.first("text_ingest_ms")
                t.row["provider_to_ui_ms"] = round(now - t.row["provider_text_ms"], 3)
            self.queue.put_nowait((t, chunk))

    async def chunks(self):
        while (pair := await self.queue.get()) is not None:
            trace, chunk = pair
            if trace and chunk.completion_text.strip():
                trace.first("parser_feed_ms")
            yield chunk

    async def render(self):
        async def start(data):
            self.progress.header = data
            self.publish(data)

        async def detail(prefix):
            self.next_request.set_result(self.detail(prefix))
            return self.chunks()

        try:
            await self.gate.wait()
            await stream_card(
                self.title,
                self.progress,
                self.chunks(),
                self.columns,
                start,
                detail=detail if self.case in (7, 10, 11) else None,
            )
        except (ValueError, TypeError, KeyError, RecursionError, IndexError) as exc:
            self.info["compiler_error"] = type(exc).__name__
        finally:
            if not self.next_request.done():
                self.next_request.set_result(None)
            self.stamp("compiler_end_ms")

    async def follow(self, plan, results, shared, step):
        if step == 1 and self.case in (5, 10):
            answer = results[0][1]
            if answer.tools_call_name != [ui.TOOL]:
                self.info["no_tool"] = True
                return None
            args = answer.tools_call_args[0]
            if self.case == 10 and not self.gate.is_set():
                self.info["invalid_lead"] = True
                return None
            if self.case == 5:
                try:
                    data = Answer.model_validate(
                        {
                            k: args[k]
                            for k in ("title", "summary", "controls", "blocks")
                        },
                        context={"columns": self.columns},
                    ).compile()
                    self.info["requested_extra_steps"] = bool(args.get("plan"))
                    self.publish(data)
                except (ValueError, TypeError, KeyError, RecursionError) as exc:
                    self.info["compiler_error"] = type(exc).__name__
                return None
        self.queue.put_nowait(None)
        if step == 1:
            return await self.next_request
        return None

    def complete_lead(self, answer):
        self.stamp("lead_done_ms")
        if answer.tools_call_name != [ui.TOOL]:
            return
        args = answer.tools_call_args[0]
        title = args.get("title")
        if not isinstance(title, str) or not 0 < len(title) <= 100:
            return
        self.title = title
        try:
            data = self.progress.preview(
                title,
                args.get("adjust"),
                args.get("traces"),
                self.columns,
                args.get("outline"),
                self.prompt,
                readings=args.get("readings"),
            )
            if data:
                self.progress.show(data)
                self.publish(data)
        except (ValueError, TypeError, KeyError):
            self.info["preview_error"] = True
        self.gate.set()

    async def finish(self):
        if self.writer:
            if not self.gate.is_set() or not self.row["requests"][-1]["success"]:
                self.writer.cancel()
            self.queue.put_nowait(None)
            await asyncio.gather(self.writer, return_exceptions=True)
            if not self.writer.cancelled() and self.writer.exception():
                self.info["compiler_error"] = type(self.writer.exception()).__name__
        if self.renderer:
            self.row["render"] = await self.renderer.finish()

    async def close(self):
        if self.renderer:
            await self.renderer.close()
