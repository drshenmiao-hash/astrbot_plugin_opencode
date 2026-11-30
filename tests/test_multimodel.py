"""Exercise real provider/queue/client boundaries against independent ACP peers."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from opencode_plugin import runtime
from opencode_plugin.errors import OpenCodeError
from opencode_plugin.provider import OpenCodeCLIProvider
from opencode_plugin.settings import settings_from
from tests.test_acp import Peer
from tests.test_image_input import attachment, png

A = "mock/text"
B = "mock/vision"
C = "other/chat"


class SelectingPeer(Peer):
    def __init__(self, models):
        super().__init__()
        self.models = models
        self.model = models[0]
        self.accept_selection = True

    def write(self, frame):
        import json

        request = json.loads(frame)
        if request.get("method") == "session/set_config_option" and self.accept_selection:
            self.model = request["params"]["value"]
        return super().write(frame)


class MultiModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for field in (
            "_engine",
            "_settings",
            "_available_models",
            "_startup_failure",
            "_validation_task",
            "_retry_validation_after",
            "_validation_stopped",
        ):
            self.enterContext(patch.object(runtime, field, None))
        runtime.configure({"model_ids": [A, B, C], "timeout_seconds": 1})
        self.addAsyncCleanup(runtime.stop_validation)
        self.peers = {"mock": SelectingPeer([A, B]), "other": SelectingPeer([C])}
        with patch.object(runtime, "_fetch_available_models", side_effect=self.catalog):
            await runtime.ensure_model_validated()
        self.adapters = {
            model: OpenCodeCLIProvider({"id": f"opencode_cli:{model}", "model": model}, {})
            for model in (A, B, C)
        }
        self.engine = self.adapters[A].engine
        self.engine.owner_factory = self.owner
        self.opens = []
        self.capability = AsyncMock(side_effect=lambda model: model == B)
        for adapter in self.adapters.values():
            self.addAsyncCleanup(adapter.terminate)

    async def catalog(self, anchor):
        return self.peers[anchor.partition("/")[0]].models

    def owner(self, cfg):
        service = cfg["model"].partition("/")[0]
        peer = self.peers[service]
        self.opens.append(service)
        return SimpleNamespace(
            kind="fixture",
            start=AsyncMock(return_value=(peer.process, {"cwd": "/work"})),
            close=AsyncMock(),
            usage_db=None,
            model_supports_images=self.capability,
        )

    async def chat(self, adapter, prompt, contexts=None, **kwargs):
        return await self.adapters[adapter].text_chat(
            prompt, contexts=contexts, conversation_id="same", **kwargs
        )

    async def test_model_order_rebuild_and_usage_attribution(self):
        mock, other = self.peers.values()
        mock.replies.extend([{"chunks": ["A1"]}, {"chunks": ["B"]}, {"chunks": ["A2"]}])
        other.replies.append({"chunks": ["C"]})
        history = []
        with patch("opencode_plugin.engine.record") as log:
            for model, reply in ((A, "A1"), (B, "B"), (C, "C"), (A, "A2")):
                result = await self.chat(model, "turn " + reply, history)
                self.assertEqual(result.completion_text, reply)
                history += [
                    {"role": "user", "content": "turn " + reply},
                    {"role": "assistant", "content": reply},
                ]
        self.assertEqual(self.opens, ["mock", "other"])
        self.assertEqual(mock.choices, [A, B])
        self.assertEqual(other.choices, [C])
        self.assertEqual([frame["sessionId"] for frame in mock.prompts], ["1", "2", "1"])
        self.assertIn("turn B", mock.prompts[2]["prompt"][0]["text"])
        self.assertIn("turn C", mock.prompts[2]["prompt"][0]["text"])
        rows = [entry.kwargs for entry in log.call_args_list if entry.args == ("request_finished",)]
        self.assertEqual([row["model_id"] for row in rows], [A, B, C, A])
        self.assertTrue(all("token_total" not in row for row in rows))

    async def test_pending_sequence_and_cancellation_are_shared_across_provider_instances(self):
        mock, other = self.peers.values()
        mock.replies.extend([{"wait_for_cancel": True}, {"chunks": ["B"]}])
        other.replies.append({"chunks": ["C"]})
        first = asyncio.create_task(self.chat(A, "first", request_sequence=1, session_id="before"))
        async with asyncio.timeout(2):
            while not mock.prompt_pending:
                await asyncio.sleep(0)
        last = asyncio.create_task(self.chat(C, "last", request_sequence=3, session_id="after"))
        middle = asyncio.create_task(self.chat(B, "middle", request_sequence=2))
        async with asyncio.timeout(2):
            while self.engine.queue.qsize() != 2:
                await asyncio.sleep(0)
        self.assertFalse(other.prompts)
        self.assertEqual(len(mock.prompts), 1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual((await middle).completion_text, "B")
        self.assertEqual((await last).completion_text, "C")
        self.assertEqual(mock.cancelled, ["1"])
        self.assertNotIn(A, {key[0] for key in self.engine.process_for(B).sessions})

    async def test_retry_keeps_the_conversation_slot_until_the_retried_model_finishes(self):
        peer = self.peers["mock"]
        peer.replies.extend(
            [{"wait_for_cancel": True}, {"chunks": ["A retry"]}, {"chunks": ["B after A"]}]
        )
        first = asyncio.create_task(self.chat(A, "first"))
        async with asyncio.timeout(2):
            while not peer.prompt_pending:
                await asyncio.sleep(0)
        second = asyncio.create_task(self.chat(B, "second"))
        async with asyncio.timeout(2):
            while self.engine.queue.qsize() != 1:
                await asyncio.sleep(0)
        peer.send(
            id=peer.prompt_pending.pop("1"),
            error={"code": -32603, "message": "RetriableError: connection stalled"},
        )
        self.assertEqual((await first).completion_text, "A retry")
        self.assertEqual((await second).completion_text, "B after A")
        self.assertEqual(peer.choices, [A, A, B])

    async def test_model_override_matches_selection_and_mismatch_never_prompts(self):
        peer = self.peers["mock"]
        peer.accept_selection = False
        with self.assertRaises(OpenCodeError) as result:
            await self.chat(A, "explicit B", model=B)
        self.assertEqual(result.exception.code, "model_mismatch")
        self.assertEqual(peer.choices, [B])
        self.assertFalse(peer.prompts)
        peer.accept_selection = True
        peer.replies.append({"chunks": ["selected"]})
        self.assertEqual((await self.chat(A, "explicit B", model=B)).completion_text, "selected")
        self.assertEqual(peer.choices, [B, B])
        with self.assertRaises(OpenCodeError) as result:
            await self.chat(A, "other", model="mock/unconfigured")
        self.assertEqual(result.exception.code, "model_unavailable")

    async def test_model_specific_images_and_timeout(self):
        peer = self.peers["mock"]
        picture = attachment(png())
        with self.assertRaises(OpenCodeError) as result:
            await self.chat(A, "text only", image_urls=[picture])
        self.assertEqual(result.exception.code, "image_unsupported")
        peer.replies.append({"wait_for_cancel": True})
        with self.assertRaises(OpenCodeError) as result:
            await self.chat(B, "with picture", image_urls=[picture])
        self.assertEqual(result.exception.code, "timeout")
        self.assertEqual([call.args[0] for call in self.capability.await_args_list], [A, B])
        self.assertEqual(peer.prompts[0]["prompt"][1]["type"], "image")
        self.assertEqual(peer.cancelled, ["1"])
        self.assertFalse(self.engine.process_for(B).sessions)

    def test_settings_keep_legacy_and_deduplicate_exact_models(self):
        self.assertEqual(settings_from({"model_id": A})["requested_models"], (A,))
        self.assertEqual(settings_from({"model_id": A, "model_ids": []})["requested_models"], (A,))
        cfg = settings_from(
            {"model_id": C, "model_ids": [f" {A} ", A, B, "mock/default", "auto/x"]}
        )
        self.assertEqual(cfg["requested_models"], (A, B))
        with self.assertRaises(OpenCodeError):
            settings_from({"model_id": C, "model_ids": ["default"]})
