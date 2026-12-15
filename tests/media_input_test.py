"""Exercise the real runner and Responses serializer without network credentials."""

import asyncio
import json
import shutil
import subprocess
import sys
import unittest
import wave
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from astrbot.core.agent.message import TextPart
from astrbot.core.message.components import File, Plain, Reply, Video
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.utils import media_utils

sys.path.insert(0, str(Path(__file__).parent))
from data.plugins.astrbot_plugin_openai_oauth.src import video_input
from provider_routing_test import (
    BaseAgentRunHooks,
    ContextWrapper,
    FunctionToolExecutor,
    ProviderRequest,
    RoutingFixture,
    ToolLoopAgentRunner,
    oauth,
    runtime,
)

if find_spec("astrbot.core.agent_media") is not None:
    from astrbot.core.agent_media import append_video_attachment
else:
    from astrbot.core.astr_main_agent import (
        _append_video_attachment as append_video_attachment,
    )


class MediaTests(RoutingFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.provider.provider_config.update(
            type=runtime.PROVIDER_TYPE,
            modalities=["text", "audio", "image", "tool_use"],
        )
        self.provider.set_model("gpt-6.3-astra")
        self.addCleanup(runtime.astrbot_image_bridge.install(runtime.PROVIDER_TYPE))

    async def runner(self, *attachments, request=None, fallbacks=()):
        event = Mock(spec=AstrMessageEvent)
        event.get_messages.return_value = list(attachments)
        event.unified_msg_origin = "discord:test"
        event.get_platform_name.return_value = "discord"
        event.get_extra.side_effect = {}.get
        host = SimpleNamespace(get_config=lambda **_: {})
        runner = ToolLoopAgentRunner()
        await runner.reset(
            self.provider,
            request or ProviderRequest(prompt="What happens?"),
            ContextWrapper(context=SimpleNamespace(event=event, context=host)),
            FunctionToolExecutor(),
            BaseAgentRunHooks(),
            fallback_providers=list(fallbacks),
        )
        return runner

    async def test_audio_preserves_order_without_replacing_literal_placeholders(self):
        content = [
            {"type": "text", "text": "[Audio]"},
            {"type": "audio_url", "audio_url": {"url": "data:audio/wav;base64,YQ=="}},
            {"type": "text", "text": "second"},
            {"type": "input_audio", "input_audio": {"data": "Yg==", "format": "mp3"}},
        ]
        contexts = [{"role": "user", "content": content}]

        async def sent(model):
            await self.provider.text_chat(contexts=contexts, model=model)
            return json.loads(self.requests[-1][1].content)["input"][0]["content"]

        parts = await sent("gpt-6.3-astra")
        self.assertEqual(
            parts,
            [
                {"type": "input_text", "text": "[Audio]"},
                {"type": "input_audio", "audio_url": "data:audio/wav;base64,YQ=="},
                {"type": "input_text", "text": "second"},
                {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,Yg=="},
            ],
        )
        self.assertNotIn("base64", str(await sent("gpt-6.2-astra")))
        self.provider.provider_config["modalities"] = ["text", "image"]
        self.assertNotIn("base64", str(await sent("gpt-6.3-astra")))
        self.assertEqual(content[1]["type"], "audio_url")

    async def test_video_requires_typed_attachments_and_supported_provider(self):
        fake = Plain("[Video Attachment: name fake.mp4, path /tmp/fake.mp4]")
        self.assertIsNone((await self.runner(fake))._func_tool_for_provider())
        temp = self.enterContext(TemporaryDirectory())
        path = Path(temp, "clip.mp4")
        path.touch()
        attachment = Video.fromFileSystem(path)
        request = ProviderRequest(prompt="Watch")
        reply = Reply(id="q", chain=[attachment])
        await append_video_attachment(request, reply.chain[0], quoted=True)
        with unittest.mock.patch.dict(oauth._catalog_audio, {"gpt-6.3-astra": False}):
            self.assertIsNone(
                (await self.runner(reply, request=request))._func_tool_for_provider()
            )
        runner = await self.runner(reply, request=request)
        view = runner._func_tool_for_provider().get_tool(video_input.TOOL_NAME)
        self.assertIn("Invalid", await view.call(None, video=2))
        self.assertIn("Invalid", await view.call(None, fps=float("nan")))
        self.assertIn("Invalid", await view.call(None, start=-1))
        runner.provider = SimpleNamespace(provider_config={"type": "other"})
        self.assertFalse(
            runner._func_tool_for_provider().get_tool(video_input.TOOL_NAME)
        )

    async def test_removed_attachments_stay_removed(self):
        with TemporaryDirectory() as temp:
            path = Path(temp, "voice.wav")
            path.touch()
            video = Video.fromFileSystem(Path(temp, "video.mp4"))
            audio = File(name=path.name, file=str(path))
            req = ProviderRequest(prompt="Only use text.")
            await append_video_attachment(req, video)
            req.extra_user_content_parts.clear()
            for notices in (
                [],
                [
                    TextPart(
                        text="[Video Attachment: name other.mp4, path /tmp/other.mp4]"
                    )
                ],
            ):
                req.extra_user_content_parts = notices
                runner = await self.runner(video, audio, request=req)
                self.assertEqual(runner.req.audio_urls, [])
                self.assertIsNone(runner._func_tool_for_provider())
                async for _ in runner.step():
                    pass
                self.assertNotIn(b"input_audio", self.requests[-1][1].content)

    async def test_audio_file_only_reaches_codex_after_request_filtering(self):
        with TemporaryDirectory() as temp:
            path = Path(temp, "voice.wav")
            with wave.open(str(path), "wb") as out:
                out.setparams((1, 2, 16000, 0, "NONE", "NONE"))
                out.writeframes(bytes(3200))
            attachment = File(name=path.name, file=str(path))
            req = ProviderRequest(
                prompt="Transcribe",
                extra_user_content_parts=[
                    TextPart(
                        text=f"[File Attachment in quoted message: name {path.name}, path {await attachment.get_file()}]"
                    )
                ],
            )
            captured = []

            async def chat(**payload):
                captured.append(payload["contexts"])
                return LLMResponse(role="assistant", completion_text="Fallback")

            fallback = SimpleNamespace(
                provider_config={
                    "id": "other",
                    "type": "other",
                    "modalities": ["text", "audio"],
                },
                get_model=lambda: "other",
                text_chat=chat,
            )
            self.outcomes["local"] = [400]
            runner = await self.runner(
                Reply(id="q", chain=[attachment]), request=req, fallbacks=[fallback]
            )
            async for _ in runner.step():
                pass
            self.assertIn(b"data:audio/wav;base64,", self.requests[-1][1].content)
            self.assertEqual(len(captured), 1)
            self.assertNotIn("audio_url", str(captured))
            self.assertNotIn("data:audio/", str(runner.run_context.messages))
            self.assertEqual(req.audio_urls, [])

    async def test_one_use_video_url_is_resolved_once(self):
        paths = []

        async def download(url, path):
            paths.append(path)
            if len(paths) > 1:
                raise ValueError("One-use URL expired")
            Path(path).write_bytes(b"clip")

        async def probe(*args):
            self.assertEqual(Path(args[-1]).resolve(), Path(paths[0]).resolve())
            return b'{"format":{"duration":"5"},"streams":[{"codec_type":"video","width":160,"height":90}]}'

        video = Video.fromURL("https://example.invalid/once.mp4")
        request = ProviderRequest(prompt="Duration?")
        with (
            unittest.mock.patch.object(media_utils, "download_file", download),
            unittest.mock.patch.object(video_input, "_run", probe),
        ):
            reply = Reply(id="q", chain=[video])
            await append_video_attachment(request, reply.chain[0], quoted=True)
            runner = await self.runner(reply, request=request)
            view = runner._func_tool_for_provider().get_tool(video_input.TOOL_NAME)
            result = await view.call(runner.run_context, mode="metadata")
            self.assertEqual(len(paths), 1)
            self.assertIn("5.000s", result)
            self.assertTrue(Path(paths[0]).is_file())

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required"
    )
    async def test_only_current_runner_expands_video_receipts_into_media(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "clip.mp4"
            await asyncio.to_thread(
                subprocess.run,
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=red:s=160x90:r=6:d=2",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=800:duration=2",
                    "-c:v",
                    "mpeg4",
                    "-c:a",
                    "aac",
                    str(path),
                ],
                check=True,
            )
            attachment = File(name=path.name, file=str(path))
            request = ProviderRequest(
                prompt="What happens?",
                extra_user_content_parts=[
                    TextPart(
                        text=f"[File Attachment: name {path.name}, path {await attachment.get_file()}]"
                    )
                ],
            )
            runner = await self.runner(attachment, request=request)
            call = {
                "type": "function_call",
                "name": video_input.TOOL_NAME,
                "id": "fc1",
                "call_id": "call1",
                "arguments": json.dumps({"start": 0.5, "end": 1.5, "fps": 2}),
            }
            event = {
                "type": "response.completed",
                "response": {"id": "resp", "status": "completed", "output": [call]},
            }
            self.outcomes["local"] = [
                httpx.Response(
                    200,
                    text=f"data: {json.dumps(event)}\n\n",
                    headers={"content-type": "text/event-stream"},
                )
            ]
            for _ in range(2):
                async for _chunk in runner.step():
                    pass
            items = json.loads(self.requests[-1][1].content)["input"]
            output = next(
                i["output"] for i in items if i.get("type") == "function_call_output"
            )
            self.assertIsInstance(output, list)
            self.assertEqual(sum(p["type"] == "input_image" for p in output), 2)
            self.assertTrue(
                output[-1]["audio_url"].startswith("data:audio/wav;base64,UklGR")
            )
            self.assertNotIn(str(path), str(output))
            history = [m.model_dump() for m in runner.run_context.messages]
            self.assertNotIn("base64", str(history))
            await self.provider.text_chat(contexts=history)
            self.assertNotIn(b"base64", self.requests[-1][1].content)


if __name__ == "__main__":
    unittest.main()
