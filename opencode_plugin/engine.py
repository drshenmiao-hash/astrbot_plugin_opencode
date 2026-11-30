"""Shared bounded queue, persistent ACP runtime, and authoritative history reconciliation."""

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from .acp import ACPClient
from .effort import EffortCommand, valid_effort
from .errors import ImageLimitError, OpenCodeError, OpenCodeStreamError, retry_stream_errors
from .images import prompt_images
from .launcher import ProcessOwner
from .logic import history_state, reconcile_history
from .metrics import record
from .protocol import encode
from .queueing import RequestQueue
from .token_usage import TOKEN_FIELDS, TurnTokens, previous_user, turn_tokens
from .transcript import render_messages


@dataclass
class Job:
    messages: list
    scope: str | None
    request_id: str
    future: asyncio.Future
    enqueued: float
    deadline: float
    input_bytes: int
    started: asyncio.Event = field(default_factory=asyncio.Event)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    sent_bytes: int = 0
    wire_bytes: int = 0
    reused: bool = False
    reset_reason: str = "new_conversation"
    output_bytes: int = 0
    queue_ms: int | None = None
    process_reused: bool = False
    accounted: bool = False
    sequence: int | None = None
    stats_session: str | None = None
    model_id: str | None = None
    tokens: TurnTokens | None = None
    images: dict | None = None
    on_chunk: Callable[[str], None] | None = None
    sent_image_blocks: int = 0
    sent_image_base64_bytes: int = 0
    historical_images_not_attached: int = 0
    error_metadata: dict = field(default_factory=dict)
    prepare: Callable | None = None
    retry_budget: int | None = 1
    effort_key: str | None = None
    effort_command: EffortCommand | None = None

    @property
    def cache_key(self):
        return (self.model_id, self.scope) if self.scope else None


@dataclass
class ProviderProcess:
    """All state backed by a single service's process, credentials and database."""

    model: str
    owner: ProcessOwner | None = None
    client: ACPClient | None = None
    sessions: dict = field(default_factory=dict)
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    active: int = 0
    session_slots: int = 0


class Engine:
    def __init__(self, cfg, *, owner_factory=ProcessOwner, effort_store=None):
        self.cfg = cfg
        self.owner_factory = owner_factory
        self.effort_store = effort_store
        self.references = 0
        self.queue = RequestQueue(cfg["queue_capacity"])
        self.workers = []
        self.processes = {cfg["model"].partition("/")[0]: ProviderProcess(cfg["model"])}
        self.closed = False
        self._close_task = None
        self._start_lock = asyncio.Lock()
        self._jobs = {}
        self.last_failure = None

    def process_for(self, model):
        service = model.partition("/")[0]
        if service not in self.processes:
            self.processes[service] = ProviderProcess(model)
        return self.processes[service]

    @property
    def active(self):
        return sum(process.active for process in self.processes.values())

    async def _start_workers(self):
        async with self._start_lock:
            if self.closed:
                raise OpenCodeError("closed")
            if not self.workers:
                self.workers = [
                    asyncio.create_task(self._worker(), name=f"opencode-worker-{i}")
                    for i in range(self.cfg["max_concurrency"])
                ]

    async def submit(
        self,
        messages,
        scope,
        *,
        on_queued=None,
        sequence=None,
        stats_session=None,
        result_stats=None,
        images=None,
        on_chunk=None,
        model=None,
        prepare=None,
        retry_budget=1,
        effort_key=None,
        effort_command=None,
    ):
        await self._start_workers()
        now = time.monotonic()
        size = len(encode(messages))
        if size > self.cfg["context_max_bytes"]:
            raise OpenCodeError("context_limit")
        job = Job(
            messages,
            scope,
            uuid.uuid4().hex,
            asyncio.get_running_loop().create_future(),
            now,
            now + self.cfg["queue_timeout_seconds"],
            size,
        )
        job.model_id = model or self.cfg["model"]
        job.prepare = prepare
        job.retry_budget = retry_budget
        job.effort_key = effort_key
        job.effort_command = effort_command
        job.sequence = sequence if type(sequence) is int else None
        job.stats_session = stats_session
        job.images = images
        job.on_chunk = on_chunk
        self._jobs[job.request_id] = job

        async def queue_notice():
            if on_queued is None:
                return
            try:
                await asyncio.wait_for(job.started.wait(), 3)
            except asyncio.TimeoutError:
                try:
                    await on_queued(self.queue.qsize())
                except Exception:
                    record("queue_notice_failed", request_id=job.request_id, code="notification")

        notice = asyncio.create_task(queue_notice())
        try:
            await asyncio.wait_for(self.queue.put(job), max(0.001, job.deadline - time.monotonic()))
            record("queued", request_id=job.request_id, queue_depth=self.queue.qsize())
            await asyncio.wait_for(job.started.wait(), max(0.001, job.deadline - time.monotonic()))
            reply = await job.future
            if result_stats is not None and job.tokens is not None:
                result_stats["tokens"] = job.tokens
            return reply
        except asyncio.TimeoutError:
            job.cancel.set()
            if not job.future.done():
                job.future.cancel()
            record("queue_expired", request_id=job.request_id, code="queue_timeout")
            self.last_failure = "queue_timeout"
            self._account(job, "queue_timeout")
            raise OpenCodeError("queue_timeout") from None
        except asyncio.CancelledError:
            job.cancel.set()
            if not job.future.done():
                job.future.cancel()
            if not job.started.is_set():
                self._account(job, "cancelled")
            raise
        finally:
            notice.cancel()
            if job.cancel.is_set():
                await self.queue.discard(job)
            await asyncio.gather(notice, return_exceptions=True)
            self._jobs.pop(job.request_id, None)
            if job.future.done() and not job.future.cancelled():
                job.future.exception()  # Shutdown can also wake a blocked queue.put().

    def _cached_session(self, job, process):
        cached = process.sessions.get(job.cache_key)
        if (
            process.client is None
            or process.client.closed
            or (cached and cached["session_id"] in getattr(process.client, "invalid_sessions", ()))
        ):
            return None
        return cached

    def _reuse(self, job, process):
        cached = self._cached_session(job, process)
        plan = reconcile_history(
            cached["history"] if cached else None,
            job.messages,
            last_request_hashes=cached["request_hashes"] if cached else None,
        )
        if cached and plan["reused"]:
            return cached, plan
        return None, plan

    def _no_new_input(self, job, cached):
        # Do not send a system-only prompt or acknowledge pending system changes.
        # They are diffed against the last successfully applied state next turn.
        reply = cached["last_reply"] if cached else ""
        job.reused = cached is not None
        job.reset_reason = "cached_reply" if cached else "no_new_user_input"
        job.output_bytes = len(reply.encode())
        return reply

    async def _new_client(self, process):
        owner = self.owner_factory({**self.cfg, "model": process.model})
        client = None
        try:
            child, ready = await owner.start()
            client = ACPClient(
                child,
                frame_limit=max(self.cfg["context_max_bytes"] * 2, self.cfg["output_max_bytes"])
                + 65536,
                output_limit=self.cfg["output_max_bytes"],
                ready=ready,
            )
            await client.start()
            process.owner, process.client = owner, client
        except BaseException as exc:
            code = exc.code if isinstance(exc, OpenCodeError) else "cli_failed"
            if (
                client is not None
                and self.cfg["sandbox_enabled"]
                and isinstance(exc, OpenCodeError)
                and exc.code == "process_exited"
            ):
                try:
                    await asyncio.wait_for(asyncio.shield(client._stderr_task), 1)
                except asyncio.TimeoutError:
                    pass
                if b"bwrap" in client.stderr_sample:
                    code = "sandbox_unavailable"
            try:
                if client is not None:
                    await client.close()
            finally:
                await owner.close()
            if isinstance(exc, Exception):
                record("process_start_failed", transport=owner.kind, code=code)
                raise OpenCodeError(code) from None
            raise

    async def _reset_client(self, process, reason):
        client, owner = process.client, process.owner
        process.client, process.owner = None, None
        process.sessions.clear()
        process.session_slots = 0
        try:
            if client is not None:
                await client.close()
        finally:
            if owner is not None:
                await owner.close()
        record("runtime_reset", reset_reason=reason)

    async def available_models(self):
        """One ACP session/new catalog query; never send a model prompt."""
        process = self.process_for(self.cfg["model"])
        async with process.condition:
            if self.closed:
                raise OpenCodeError("closed")
            rotate = process.client is not None and (
                process.client.closed or process.session_slots >= self.cfg["max_sessions"]
            )
            if rotate:
                while process.active:
                    await process.condition.wait()
                if self.closed:
                    raise OpenCodeError("closed")
                await self._reset_client(process, "catalog_refresh")
            if process.client is None:
                await self._new_client(process)
            process.session_slots += 1
            return await process.client.available_models()

    def _existing_session(self, job, process):
        if job.effort_command is not None:
            return self._cached_session(job, process) if job.effort_command.value is None else None
        return self._reuse(job, process)[0]

    async def _lease(self, job, process):
        async with process.condition:
            while True:
                if self.closed or job.cancel.is_set():
                    raise OpenCodeError("closed" if self.closed else "cancelled")
                cached = self._existing_session(job, process)
                exhausted = cached is None and process.session_slots >= self.cfg["max_sessions"]
                dead = process.client is not None and process.client.closed
                if (exhausted or dead) and process.active:
                    remaining = job.deadline - time.monotonic()
                    if remaining <= 0:
                        raise OpenCodeError("queue_timeout")
                    await asyncio.wait_for(process.condition.wait(), remaining)
                    continue
                job.process_reused = process.client is not None and not process.client.closed
                if exhausted or dead:
                    await self._reset_client(
                        process, "session_limit" if exhausted else "process_exited"
                    )
                    job.process_reused = False
                if process.client is None:
                    await self._new_client(process)
                if job.images and process.owner is not None:
                    if not await process.owner.model_supports_images(job.model_id):
                        raise OpenCodeError("image_unsupported")
                cached = self._existing_session(job, process)
                if cached is None:
                    process.session_slots += 1
                process.active += 1
                return process.client

    async def _release(self, process):
        async with process.condition:
            process.active -= 1
            process.condition.notify_all()

    async def _cancel_turn(self, process, client, session_id, turn):
        try:
            async with asyncio.timeout(5):
                await client.notify("session/cancel", {"sessionId": session_id})
                try:
                    await asyncio.shield(turn)
                except OpenCodeError as exc:
                    if exc.code != "cancelled":
                        raise
            record("cancel_confirmed")
        except (OpenCodeError, asyncio.TimeoutError, OSError):
            # No acknowledgement: stop the transport/runtime rather than reusing
            # an unknown session. Other in-flight turns fail explicitly too.
            await client.close()
            if process.owner is not None:
                await process.owner.close()
            record("cancel_unconfirmed", code="cancel_unconfirmed")
        finally:
            if not turn.done():
                turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    async def _stored_effort(self, job):
        if job.effort_key is None or self.effort_store is None:
            return None
        try:
            value = await self.effort_store.get_kv_data(job.effort_key, None)
        except Exception:
            raise OpenCodeError("effort_storage") from None
        if value is not None and not valid_effort(value):
            raise OpenCodeError("effort_storage")
        return value

    async def _create_session(self, job, client):
        effort = await self._stored_effort(job) or self.cfg["effort_defaults"].get(job.model_id)
        session = await client.new_session(job.model_id)
        if effort is not None:
            await client.set_effort(session, effort)
        return session

    async def _inspect_effort(self, job, process, client):
        cached = self._existing_session(job, process)
        if cached:
            session = cached["session_id"]
        elif job.effort_command.value is None:
            session = await self._create_session(job, client)
        else:
            # Check changes on a fresh session. A failed set or lost response
            # cannot alter the existing session or its pending conversation history.
            session = await client.new_session(job.model_id)
            await client.set_effort(session, job.effort_command.value)
        return session, client.effort_status(session)

    async def _commit_effort(self, job, process, client, session):
        if self.effort_store is None or job.effort_key is None:
            raise OpenCodeError("effort_storage")
        previous = await self._stored_effort(job)
        if job.cancel.is_set() or self.closed:
            raise OpenCodeError("cancelled" if job.cancel.is_set() else "closed")
        value = job.effort_command.value
        client.effort_status(session)

        async def save():
            try:
                await self.effort_store.put_kv_data(job.effort_key, value)
            except Exception:
                raise OpenCodeError("effort_storage") from None
            try:
                if job.cancel.is_set():
                    raise OpenCodeError("cancelled")
                state = client.effort_status(session)
            except OpenCodeError:
                # Cancellation or a conflicting ACP update can arrive during the write.
                try:
                    if previous is None:
                        await self.effort_store.delete_kv_data(job.effort_key)
                    else:
                        await self.effort_store.put_kv_data(job.effort_key, previous)
                except Exception:
                    process.sessions.pop(job.cache_key, None)
                    raise OpenCodeError("effort_storage") from None
                raise
            # Rebuild from AstrBot history on the next turn. Even an exact
            # repeat of a prompt must not replay an answer from the old effort.
            process.sessions.pop(job.cache_key, None)
            return state

        commit = asyncio.create_task(save())
        try:
            return await asyncio.shield(commit)
        except asyncio.CancelledError:
            await asyncio.gather(commit, return_exceptions=True)
            raise

    async def _execute(self, job, process, client):
        cached, plan = self._reuse(job, process)
        key = job.cache_key
        if key in process.sessions:
            record(
                "history_comparison",
                request_id=job.request_id,
                session=job.stats_session or job.scope,
                **{
                    key: plan[key]
                    for key in ("length_rule", "hash_rule", "tail_rule", "system_changed")
                },
                **plan["history_difference"],
            )
        if not plan["has_new_user_input"]:
            return self._no_new_input(job, cached)
        delta = plan["delta"]
        job.reused = cached is not None
        job.reset_reason = (
            ("system_updated" if plan["system_changed"] else "continuous_history")
            if cached
            else ("history_changed" if key in process.sessions else "new_conversation")
        )
        if not job.scope:
            job.reset_reason = "no_stable_session_key"
        session_id = cached["session_id"] if cached else await self._create_session(job, client)
        delta, image_blocks = prompt_images(delta, job.images or {})
        job.historical_images_not_attached = sum(
            entry.get("historical_images_not_attached", 0) for entry in delta
        )
        text = render_messages(
            delta,
            incremental=bool(cached),
            clock_fields=plan["clock_fields"],
            image_count=len(image_blocks),
        )
        db_path = process.owner.usage_db if process.owner else None
        previous = (
            None if db_path is None else await asyncio.to_thread(previous_user, db_path, session_id)
        )
        job.sent_bytes = len(text.encode())
        stats = {}
        turn = asyncio.create_task(
            client.prompt(
                session_id,
                text,
                stats=stats,
                **({"images": image_blocks} if image_blocks else {}),
                **({"on_chunk": job.on_chunk} if job.on_chunk is not None else {}),
            )
        )
        try:
            completed = await asyncio.shield(turn)
            reply = completed["text"]
            job.wire_bytes = completed["wire_bytes"]
            job.output_bytes = len(reply.encode())
            if key:
                process.sessions[key] = {
                    "session_id": session_id,
                    "history": history_state(
                        job.messages + [{"role": "assistant", "content": reply}]
                    ),
                    "request_hashes": history_state(job.messages)["request_hashes"],
                    "last_reply": reply,
                }
            return reply
        except asyncio.CancelledError:
            process.sessions.pop(key, None)
            await self._cancel_turn(process, client, session_id, turn)
            raise
        except BaseException:
            process.sessions.pop(key, None)
            if not turn.done():
                await self._cancel_turn(process, client, session_id, turn)
            raise
        finally:
            if turn.done():
                await asyncio.gather(turn, return_exceptions=True)
            job.wire_bytes = stats.get("wire_bytes", job.wire_bytes)
            job.output_bytes = stats.get("output_bytes", job.output_bytes)
            if job.wire_bytes:
                job.sent_image_blocks = len(image_blocks)
                job.sent_image_base64_bytes = sum(len(block["data"]) for block in image_blocks)
            if previous is not None and stats.get("model_id") == job.model_id:
                job.tokens = await asyncio.to_thread(
                    turn_tokens, db_path, session_id, previous, job.model_id
                )

    async def _run_turn(self, job, process, client):
        operation = asyncio.create_task(
            self._inspect_effort(job, process, client)
            if job.effort_command is not None
            else self._execute(job, process, client)
        )
        cancellation = asyncio.create_task(job.cancel.wait())
        try:
            done, _ = await asyncio.wait(
                {operation, cancellation},
                timeout=self.cfg["timeout_seconds"],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if operation not in done:
                raise OpenCodeError("cancelled" if job.cancel.is_set() else "timeout")
            result = await operation
        finally:
            if not operation.done():
                operation.cancel()
            cancellation.cancel()
            await asyncio.gather(operation, cancellation, return_exceptions=True)
        if job.effort_command is not None:
            session, state = result
            if job.effort_command.value is not None:
                return await self._commit_effort(job, process, client, session)
            return state
        return result

    async def _worker(self):
        while True:
            queued = await self.queue.get()
            job = queued
            process = self.process_for(job.model_id)
            code = "ok"
            result = error = None
            streamed = False

            can_retry = not (isinstance(job.retry_budget, int) and job.retry_budget <= 1)

            async def attempt():
                nonlocal job, can_retry
                if job.started.is_set():
                    job.deadline = time.monotonic() + self.cfg["queue_timeout_seconds"]
                client = await asyncio.wait_for(
                    self._lease(job, process), max(0.001, job.deadline - time.monotonic())
                )
                try:
                    if job.cancel.is_set() or job.future.cancelled():
                        raise OpenCodeError("cancelled")
                    job.queue_ms = round((time.monotonic() - job.enqueued) * 1000)
                    job.started.set()
                    return await self._run_turn(job, process, client)
                except OpenCodeStreamError as exc:
                    if streamed:
                        raise OpenCodeError(exc.code) from None
                    if not can_retry:
                        raise
                    can_retry = False
                    # Retain the chat's queue slot across retries and record each attempt.
                    self._account(job, exc.code)
                    job = replace(
                        queued,
                        request_id=uuid.uuid4().hex,
                        enqueued=time.monotonic(),
                        accounted=False,
                        sent_bytes=0,
                        wire_bytes=0,
                        output_bytes=0,
                        sent_image_blocks=0,
                        sent_image_base64_bytes=0,
                        historical_images_not_attached=0,
                        tokens=None,
                    )
                    raise
                finally:
                    await self._release(process)

            try:
                if job.cancel.is_set() or job.future.cancelled():
                    raise OpenCodeError("cancelled")
                if job.prepare is not None:
                    job.reset_reason = "preflight"
                    job.messages, job.images = await asyncio.wait_for(
                        job.prepare(), max(0.001, job.deadline - time.monotonic())
                    )
                    job.input_bytes = len(encode(job.messages))
                    if job.input_bytes > self.cfg["context_max_bytes"]:
                        raise OpenCodeError("context_limit")
                    if job.cancel.is_set():
                        raise OpenCodeError("cancelled")
                if job.effort_command is not None:
                    result = await attempt()
                else:
                    cached, plan = self._reuse(job, process)
                    if not plan["has_new_user_input"]:
                        job.queue_ms = round((time.monotonic() - job.enqueued) * 1000)
                        job.process_reused = bool(process.client and not process.client.closed)
                        job.started.set()
                        result = self._no_new_input(job, cached)
                    else:
                        if job.on_chunk is not None:
                            callback = job.on_chunk

                            def forward(delta):
                                nonlocal streamed
                                streamed = True
                                callback(delta)

                            job.on_chunk = forward
                        result = await retry_stream_errors(
                            attempt, request_max_retries=job.retry_budget
                        )
            except asyncio.TimeoutError:
                code = self.last_failure = "queue_timeout"
                error = OpenCodeError(code)
            except OpenCodeError as exc:
                code = self.last_failure = exc.code
                if isinstance(exc, ImageLimitError):
                    job.error_metadata = exc.metadata
                error = exc
            except asyncio.CancelledError:
                code = "closed"
                error = OpenCodeError(code)
                raise
            except Exception:
                code = self.last_failure = "cli_failed"
                error = OpenCodeError(code)
            finally:
                job.started.set()
                await self.queue.task_done(queued)
                self._account(job, code)
                queued.tokens = job.tokens
                if not job.future.done():
                    if error is not None:
                        job.future.set_exception(error.with_traceback(None))
                    else:
                        job.future.set_result(result)

    def _account(self, job, code):
        if job.accounted or job.effort_command is not None:
            return
        job.accounted = True
        record(
            "request_finished",
            request_id=job.request_id,
            session=job.stats_session or job.scope,
            model_id=job.model_id
            if job.reset_reason not in {"cached_reply", "no_new_user_input"}
            else None,
            code=code,
            input_bytes=job.input_bytes,
            sent_input_bytes=job.sent_bytes,
            wire_bytes=job.wire_bytes,
            output_bytes=job.output_bytes,
            queue_ms=job.queue_ms
            if job.queue_ms is not None
            else round((time.monotonic() - job.enqueued) * 1000),
            duration_ms=round((time.monotonic() - job.enqueued) * 1000),
            reused=job.reused,
            process_reused=job.process_reused,
            sequence=job.sequence,
            reset_reason=job.reset_reason,
            active=self.active,
            queue_depth=self.queue.qsize(),
            sent_image_blocks=job.sent_image_blocks,
            sent_image_base64_bytes=job.sent_image_base64_bytes,
            historical_images_not_attached=job.historical_images_not_attached,
            **job.error_metadata,
            **({key: getattr(job.tokens, key) for key in TOKEN_FIELDS} if job.tokens else {}),
        )

    def health(self):
        return {
            "process_alive": any(p.client and not p.client.closed for p in self.processes.values()),
            "active": self.active,
            "queue_depth": self.queue.qsize(),
            "cached_sessions": sum(len(p.sessions) for p in self.processes.values()),
            "max_concurrency": self.cfg["max_concurrency"],
            "last_failure": self.last_failure,
        }

    async def close(self):
        if self._close_task is None:
            self.closed = True
            self._close_task = asyncio.create_task(self._shutdown())
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await self._close_task
            raise

    async def _shutdown(self):
        await self.queue.close()
        jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel.set()
            job.started.set()
            if not job.future.done():
                job.future.set_exception(OpenCodeError("closed"))
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers.clear()
        for job in jobs:
            self._account(job, "closed")
        results = await asyncio.gather(
            *(self._reset_client(process, "shutdown") for process in self.processes.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
