"""Check the actual OpenCode ACP variant reaches the model API payload."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from opencode_plugin.effort import EffortCommand
from opencode_plugin.engine import Engine
from opencode_plugin.errors import OpenCodeError
from opencode_plugin.settings import settings_from
from tests.test_effort import Preferences

CLI = os.getenv("OPENCODE_TEST_BIN")
REASONING = "openrouter/openai/gpt-5"
TEXT = "openrouter/openai/gpt-4o"


@unittest.skipUnless(CLI, "Set OPENCODE_TEST_BIN to official OpenCode 1.19.6")
class OfficialEffortTests(unittest.IsolatedAsyncioTestCase):
    async def test_sandboxed_effort(self):
        await self.exercise(sandbox=True)

    async def test_direct_effort(self):
        await self.exercise(sandbox=False)

    async def exercise(self, *, sandbox):
        from aiohttp import web

        payloads = []

        async def reply(request):
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-only")
            payload = await request.json()
            payloads.append(payload)
            events = [
                {"delta": {"role": "assistant", "content": "confirmed"}, "finish_reason": None},
                {"delta": {}, "finish_reason": "stop"},
            ]
            body = (
                "".join(
                    "data: "
                    + json.dumps(
                        {
                            "id": "fixture",
                            "created": 1,
                            "object": "chat.completion.chunk",
                            "model": payload["model"],
                            "choices": [{"index": 0, **event}],
                        }
                    )
                    + "\n\n"
                    for event in events
                )
                + "data: [DONE]\n\n"
            )
            return web.Response(text=body, content_type="text/event-stream")

        app = web.Application()
        app.router.add_post("/v1/chat/completions", reply)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/v1"
        spawn = asyncio.create_subprocess_exec

        async def upstream(*args, **kwargs):
            env = kwargs["env"]
            config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(config["enabled_providers"], ["openrouter"])
            config["provider"] = {"openrouter": {"options": {"baseURL": url}}}
            kwargs["env"] = {**env, "OPENCODE_CONFIG_CONTENT": json.dumps(config)}
            return await spawn(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            path.write_text(json.dumps({"openrouter": {"type": "api", "key": "fixture-only"}}))
            path.chmod(0o600)
            cfg = settings_from(
                {
                    "model_ids": [REASONING, TEXT],
                    "cli_binary": CLI,
                    "auth_path": str(path),
                    "sandbox_enabled": sandbox,
                    "effort_defaults": {REASONING: "medium"},
                    "timeout_seconds": 18,
                }
            )
            engine = Engine(cfg, effort_store=Preferences())

            async def control(model, scope, value=None):
                return await engine.submit(
                    [],
                    scope,
                    model=model,
                    effort_key=f"{scope}:{model}",
                    effort_command=EffortCommand(value),
                )

            async def chat(model, scope, prompt, history=()):
                messages = [*history, {"role": "user", "content": prompt}]
                result = await engine.submit(
                    messages, scope, model=model, effort_key=f"{scope}:{model}"
                )
                self.assertEqual(result, "confirmed")
                return [*messages, {"role": "assistant", "content": result}]

            def effort(index=-1):
                return (payloads[index].get("reasoning") or {}).get("effort")

            try:
                with patch("opencode_plugin.launcher.asyncio.create_subprocess_exec", upstream):
                    defaults = await control(REASONING, "one")
                    self.assertEqual(defaults.current, "medium")
                    self.assertIn("default", defaults.options)
                    self.assertIn("high", defaults.options)
                    self.assertIsNone(await control(TEXT, "one"))
                    with self.assertRaises(OpenCodeError) as unsupported:
                        await control(TEXT, "one", "high")
                    self.assertEqual(unsupported.exception.code, "effort_unsupported")
                    self.assertFalse(payloads)

                    history = await chat(REASONING, "one", "before")
                    self.assertEqual(effort(), "medium")
                    self.assertEqual((await control(REASONING, "one", "high")).current, "high")
                    history = await chat(TEXT, "one", "other model", history)
                    self.assertEqual(payloads[-1]["model"], "openai/gpt-4o")
                    self.assertIsNone(effort())
                    history = await chat(REASONING, "one", "back to first", history)
                    self.assertEqual(payloads[-1]["model"], "openai/gpt-5")
                    self.assertEqual(effort(), "high")
                    self.assertIn("other model", payloads[-1]["messages"][-1]["content"])

                    await control(REASONING, "two", "low")
                    await chat(REASONING, "two", "second conversation")
                    self.assertEqual(effort(), "low")
                    self.assertEqual((await control(REASONING, "one")).current, "high")

                    owner = engine.process_for(REASONING).owner
                    owner.process.kill()
                    await asyncio.wait_for(owner.process.wait(), 8)
                    await chat(REASONING, "one", "after recovery", history)
                    self.assertEqual(effort(), "high")
                    self.assertIn("back to first", payloads[-1]["messages"][-1]["content"])

                    self.assertEqual(
                        (await control(REASONING, "one", "default")).current, "default"
                    )
                    await chat(REASONING, "one", "use model default")
                    self.assertIsNone(effort())
            finally:
                await engine.close()
