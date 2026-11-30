"""ACP effort handling and conversation-scoped preferences against a scripted peer."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.core.platform.astr_message_event import current_message_event

from opencode_plugin import runtime
from opencode_plugin.effort import EffortCommand
from opencode_plugin.engine import Engine
from opencode_plugin.errors import OpenCodeError
from opencode_plugin.provider import OpenCodeCLIProvider
from opencode_plugin.settings import settings_from
from tests.test_acp import Peer

A = "opencode/first"
B = "opencode/second"
C = "opencode/text"
ORIGIN = "fixture:GroupMessage:group"
CID = "conversation"
SENDER = "sender-one"


class Preferences:
    def __init__(self):
        self.values = {}

    async def get_kv_data(self, key, default):
        return self.values.get(key, default)

    async def put_kv_data(self, key, value):
        self.values[key] = value

    async def delete_kv_data(self, key):
        self.values.pop(key, None)


class EffortPeer(Peer):
    def __init__(self):
        super().__init__()
        self.models = [A, B, C]
        self.model = A
        self.variants = {A: ["low", "high", "default"], B: ["medium", "max", "default"]}
        self.selected = {}
        self.sent_efforts = []
        self.report_wrong = False
        self.notify_wrong = False
        self.block_effort = False
        self.effort_called = asyncio.Event()
        self.models_prompted = []

    def session_options(self, sid):
        self.model, level = self.selected[sid]
        options = self.options()
        if self.model in self.variants:
            options.append(
                {
                    "id": "effort",
                    "type": "select",
                    "currentValue": level,
                    "options": [{"value": value} for value in self.variants[self.model]],
                }
            )
        return options

    def config_update(self, sid):
        self.update(
            sid, sessionUpdate="config_option_update", configOptions=self.session_options(sid)
        )

    def write(self, frame):
        msg = json.loads(frame)
        method, params = msg.get("method"), msg.get("params", {})
        sid = params.get("sessionId")
        if method == "session/set_config_option":
            config, value = params["configId"], params["value"]
            if config == "model":
                choices = self.variants.get(value, [])
                self.selected[sid] = (value, next(iter(choices), None))
                self.config_update(sid)
            elif config == "effort":
                model, previous = self.selected[sid]
                self.sent_efforts.append((sid, value))
                self.effort_called.set()
                if self.block_effort:
                    return
                if self.notify_wrong:
                    self.config_update(sid)
                self.selected[sid] = (model, previous if self.report_wrong else value)
            self.send(id=msg["id"], result={"configOptions": self.session_options(sid)})
            return
        if method == "session/prompt":
            self.models_prompted.append(self.selected[sid])
        return super().write(frame)


class EffortTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for field in (
            "_settings",
            "_engine",
            "_effort_store",
            "_available_models",
            "_validation_stopped",
            "_validation_task",
            "_startup_failure",
            "_retry_validation_after",
        ):
            self.enterContext(patch.object(runtime, field, None))
        self.store = Preferences()
        runtime.configure(
            {"model_ids": [A, B, C], "effort_defaults": {A: "high"}, "timeout_seconds": 1},
            effort_store=self.store,
        )
        self.addAsyncCleanup(runtime.stop_validation)
        with patch.object(runtime, "_fetch_available_models", AsyncMock(return_value=[A, B, C])):
            await runtime.ensure_model_validated()
        self.adapters = {
            model: OpenCodeCLIProvider({"id": "opencode_cli:" + model, "model": model}, {})
            for model in (A, B, C)
        }
        for adapter in self.adapters.values():
            self.addAsyncCleanup(adapter.terminate)
        self.engine = self.adapters[A].engine
        self.peers = []
        self.engine.owner_factory = self.open_peer

    def open_peer(self, _cfg):
        peer = EffortPeer()
        self.peers.append(peer)
        return SimpleNamespace(
            kind="fixture",
            start=AsyncMock(return_value=(peer.process, {"cwd": "/work"})),
            close=AsyncMock(),
            usage_db=None,
        )

    async def command(self, model=A, value=None, *, origin=ORIGIN, sender=SENDER, cid=CID):
        name, state = await self.adapters[model].effort(origin, sender, cid, value)
        self.assertEqual(name, model)
        return state

    async def chat(
        self, model=A, prompt="a prompt", *, origin=ORIGIN, sender=SENDER, cid=CID, contexts=None
    ):
        event = SimpleNamespace(
            get_sender_id=lambda: sender,
            unified_msg_origin=origin,
            get_extra=lambda _key: None,
            set_extra=lambda *_args: None,
            send=AsyncMock(),
        )
        token = current_message_event.set(event)
        try:
            return (
                await self.adapters[model].text_chat(
                    prompt=prompt,
                    conversation_id=cid,
                    contexts=contexts,
                )
            ).completion_text
        finally:
            current_message_event.reset(token)

    async def test_native_defaults_overrides_and_per_model_options(self):
        self.assertEqual((await self.command()).current, "high")
        self.assertEqual((await self.command(B)).options, ("medium", "max", "default"))
        self.assertEqual((await self.command(B)).current, "medium")
        self.assertIsNone(await self.command(C))
        for model, value, code in (
            (B, "high", "effort_option"),
            (C, "default", "effort_unsupported"),
            (A, "bad/value", "effort_option"),
        ):
            with self.assertRaises(OpenCodeError) as failure:
                await self.command(model, value)
            self.assertEqual(failure.exception.code, code)
        self.assertEqual((await self.command(A, "default")).current, "default")
        peer = self.peers[0]
        self.assertFalse(peer.prompts)
        peer.replies.extend([{"chunks": ["turn"]}] * 6)
        for model, origin, sender, cid in (
            (A, ORIGIN, SENDER, CID),
            (B, ORIGIN, SENDER, CID),
            (A, ORIGIN, SENDER, CID),
            (A, ORIGIN, "sender-two", CID),
            (A, ORIGIN, SENDER, "other-cid"),
            (A, "fixture:FriendMessage:private", SENDER, CID),
        ):
            await self.chat(
                model, prompt=f"turn {len(peer.prompts)}", origin=origin, sender=sender, cid=cid
            )
        self.assertEqual(
            peer.models_prompted,
            [(A, "default"), (B, "medium"), (A, "default")] + [(A, "high")] * 3,
        )
        self.assertEqual(len(self.store.values), 1)

    async def test_wrong_response_and_notification_rollback(self):
        await self.command(A, "low")
        peer = self.peers[0]
        peer.report_wrong = True
        with self.assertRaises(OpenCodeError) as failure:
            await self.command(A, "high")
        self.assertEqual(failure.exception.code, "effort_mismatch")
        peer.report_wrong = False
        peer.notify_wrong = True
        with self.assertRaises(OpenCodeError) as failure:
            await self.command(A, "high")
        self.assertEqual(failure.exception.code, "effort_mismatch")
        peer.notify_wrong = False
        self.assertEqual(list(self.store.values.values()), ["low"])

        put = self.store.put_kv_data

        async def conflicting_write(key, value):
            if value == "high":
                sid = peer.sent_efforts[-1][0]
                peer.selected[sid] = (A, "low")
                peer.config_update(sid)
                await asyncio.sleep(0.01)
            await put(key, value)

        with patch.object(self.store, "put_kv_data", side_effect=conflicting_write):
            with self.assertRaises(OpenCodeError) as failure:
                await self.command(A, "high")
        self.assertEqual(failure.exception.code, "effort_mismatch")
        self.assertEqual((await self.command()).current, "low")

    async def test_live_turn_finishes_before_change_and_new_turn_replays_history(self):
        await self.command(A, "low")
        peer = self.peers[0]
        peer.replies.extend([{"wait_for_cancel": True}, {"chunks": ["next"]}])
        first = asyncio.create_task(self.chat(prompt="first"))
        async with asyncio.timeout(2):
            while not peer.prompt_pending:
                await asyncio.sleep(0)
        sent_before = len(peer.sent_efforts)
        setting = asyncio.create_task(self.command(A, "high"))
        async with asyncio.timeout(2):
            while self.engine.queue.qsize() != 1:
                await asyncio.sleep(0)
        self.assertFalse(setting.done())
        self.assertEqual(len(peer.sent_efforts), sent_before)
        sid, rid = peer.prompt_pending.popitem()
        peer.update(
            sid,
            sessionUpdate="agent_message_chunk",
            content={"type": "text", "text": "first reply"},
        )
        peer.send(id=rid, result={"stopReason": "end_turn"})
        self.assertEqual(await first, "first reply")
        self.assertEqual((await setting).current, "high")
        history = [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "first reply"},
        ]
        self.assertEqual(await self.chat(prompt="following", contexts=history), "next")
        self.assertIn("first reply", peer.prompts[-1]["prompt"][0]["text"])
        self.assertEqual(peer.models_prompted, [(A, "low"), (A, "high")])
        self.assertNotEqual(peer.prompts[0]["sessionId"], peer.prompts[1]["sessionId"])

    async def test_timeout_cancel_restart_restore_preference(self):
        await self.command(A, "low")
        peer = self.peers[0]
        peer.block_effort = True
        peer.effort_called.clear()
        pending = asyncio.create_task(self.command(A, "high"))
        await asyncio.wait_for(peer.effort_called.wait(), 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        with self.assertRaises(OpenCodeError) as failure:
            await self.command(A, "high")
        self.assertEqual(failure.exception.code, "timeout")
        self.assertEqual(list(self.store.values.values()), ["low"])
        await self.engine.close()
        replacement = Engine(
            runtime.settings(), owner_factory=self.open_peer, effort_store=self.store
        )
        self.addAsyncCleanup(replacement.close)
        scope, pref = self.adapters[A]._conversation_keys(ORIGIN, SENDER, CID)
        state = await replacement.submit(
            [], scope, model=A, effort_key=f"effort:{pref}:{A}", effort_command=EffortCommand(None)
        )
        self.assertEqual(state.current, "low")
        self.assertFalse(self.peers[-1].prompts)

    async def test_notification_while_prompting_stops_before_later_text(self):
        await self.command(A, "high")
        peer = self.peers[0]
        peer.replies.append({"wait_for_cancel": True})
        pending = asyncio.create_task(self.chat())
        async with asyncio.timeout(2):
            while not peer.prompt_pending:
                await asyncio.sleep(0)
        sid = next(iter(peer.prompt_pending))
        peer.selected[sid] = (A, "low")
        peer.config_update(sid)
        with self.assertRaises(OpenCodeError) as err:
            await pending
        self.assertEqual(err.exception.code, "effort_mismatch")
        self.assertIn(sid, peer.cancelled)
        self.assertFalse(self.engine.process_for(A).sessions)
        self.assertEqual((await self.command()).current, "high")

    async def test_retry_restores_pinned_effort_on_both_attempts(self):
        await self.command(A, "low")
        peer = self.peers[0]
        peer.replies.extend(
            [{"error": "RetriableError: connection stalled"}, {"chunks": ["retry"]}]
        )
        self.assertEqual(await self.chat(), "retry")
        self.assertEqual(peer.models_prompted, [(A, "low"), (A, "low")])
        self.assertNotEqual(peer.prompts[0]["sessionId"], peer.prompts[1]["sessionId"])

    async def test_failed_persistence_leaves_existing_preference_and_session(self):
        await self.command(A, "low")
        peer = self.peers[0]
        peer.replies.append({"chunks": ["old"]})
        await self.chat()
        cached = dict(self.engine.process_for(A).sessions)
        with patch.object(self.store, "put_kv_data", side_effect=OSError("private path")):
            with self.assertRaises(OpenCodeError) as failure:
                await self.command(A, "high")
        self.assertEqual(failure.exception.code, "effort_storage")
        self.assertNotIn("private path", str(failure.exception))
        self.assertEqual(self.engine.process_for(A).sessions, cached)
        self.assertEqual((await self.command()).current, "low")

    async def test_cancellation_during_write_restores_previous_value(self):
        await self.command(A, "low")
        started, release = asyncio.Event(), asyncio.Event()
        put = self.store.put_kv_data

        async def blocked_write(key, value):
            if value == "high":
                started.set()
                await release.wait()
            await put(key, value)

        with patch.object(self.store, "put_kv_data", side_effect=blocked_write):
            task = asyncio.create_task(self.command(A, "high"))
            try:
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
            self.assertEqual((await self.command()).current, "low")
        self.assertEqual(list(self.store.values.values()), ["low"])

    def test_default_settings_validate_model_and_variant_ids(self):
        self.assertEqual(settings_from({"model_id": A})["effort_defaults"], {})
        self.assertEqual(
            settings_from({"model_id": A, "effort_defaults": {A: "high"}})["effort_defaults"],
            {A: "high"},
        )
        for invalid in ([], {A: "high some"}, {"auto": "high"}, {A: None}):
            with self.assertRaises(OpenCodeError):
                settings_from({"model_id": A, "effort_defaults": invalid})
