# SPDX-License-Identifier: AGPL-3.0-only
# Source persistence and reload adapted from astrbot_plugin_openai_oauth; see NOTICE.
"""Plugin configuration and native Provider lifecycle integration."""

import asyncio
import time
from copy import deepcopy

from astrbot.api import logger

from .engine import Engine
from .errors import OpenCodeError
from .models import ModelResolutionError, resolve_model
from .protocol import explicit_model
from .settings import settings_from
from .usage import UsageStore, format_summary

PROVIDER_TYPE = "opencode_cli"
DEFAULT_SOURCE_ID = PROVIDER_TYPE
_SUSPENDED = "_opencode_suspended_for_model_change"
_settings = None
_engine = None
_effort_store = None
_available_models = None
_usage_store = None
_startup_failure = None
_validation_task = None
_retry_validation_after = 0.0
_validation_stopped = False
_STARTUP_BACKOFF = (0.5, 2.0)
_RECOVERY_COOLDOWN = 15.0
_TRANSIENT_VALIDATION_ERRORS = {
    "transport",
    "startup_timeout",
    "timeout",
    "process_exited",
    "connection_stalled",
    "ping_timeout",
    "upstream_retryable",
}


def configure_usage(context, *, directory=None):
    """Use only our plugin data subdirectory, independent of AstrBot config writes."""
    global _usage_store
    from .metrics import set_usage_store

    try:
        if directory is None:
            from pathlib import Path

            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

            directory = Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_opencode"
        existing = getattr(context, "_astrbot_opencode_usage_store", None)
        if existing is not None and not existing._closed:
            _usage_store = existing
        else:
            _usage_store = UsageStore(directory)
            context._astrbot_opencode_usage_store = _usage_store
    except Exception:
        _usage_store = None
        logger.warning("opencode_local_usage code=initialization_failed")
    set_usage_store(_usage_store)
    return _usage_store


async def _run_usage_io(operation, *args):
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A worker thread cannot be cancelled after it starts touching SQLite.
        await task
        raise


async def open_usage(context):
    await _run_usage_io(configure_usage, context)


async def close_usage(context):
    """Detach the writer and flush its queued records before plugin unload."""
    global _usage_store
    from .metrics import set_usage_store

    store, _usage_store = _usage_store, None
    set_usage_store(None)
    if store is not None:
        if getattr(context, "_astrbot_opencode_usage_store", None) is store:
            delattr(context, "_astrbot_opencode_usage_store")
        await _run_usage_io(store.close)


def usage_session(raw):
    return _usage_store.session_label(raw) if _usage_store is not None else None


async def local_usage(group="total", key=""):
    store = _usage_store
    if store is None:
        return "插件本地统计尚未初始化或无法写入，请检查插件数据目录权限；这不是 OpenCode 账单。"
    try:
        report = await asyncio.to_thread(store.summary, group, key)
        return format_summary(report)
    except ValueError:
        return "用法：/opencode_usage [total|session|day|model] [具体值]；日期按 UTC。这是插件本地统计。"
    except Exception:
        return "无法读取插件本地统计，请检查数据目录和统计写入错误日志；这不是 OpenCode 账单。"


async def usage_dashboard(days):
    store = _usage_store
    if store is None:
        raise OpenCodeError("usage_unavailable")
    report = await asyncio.to_thread(store.dashboard, days)
    cfg = settings()
    validated = _validated_model_ids()
    return {
        **report,
        "runtime": engine_health(),
        "model": ", ".join(validated or cfg["requested_models"]),
        "validated": bool(validated) and _startup_failure is None,
        "startup_error": (
            {"code": _startup_failure, "message": str(OpenCodeError(_startup_failure))}
            if _startup_failure
            else None
        ),
        "concurrency_limit": cfg["max_concurrency"],
    }


def configure(config, *, effort_store=None):
    global \
        _settings, \
        _effort_store, \
        _available_models, \
        _startup_failure, \
        _validation_stopped, \
        _retry_validation_after
    _settings = settings_from(config)
    _effort_store = effort_store
    _settings["model"] = ""  # Only use validated models for the live engine.
    _settings["model_errors"] = {}
    _available_models = None
    _startup_failure = None
    _validation_stopped = False
    _retry_validation_after = 0.0
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        _settings["protected_paths"].append(get_astrbot_data_path())
    except ImportError:
        pass


def record_startup_failure(code):
    global _startup_failure
    if _startup_failure != code:
        _startup_failure = code
        logger.warning("opencode_provider_startup code=%s", code)


def _check_startup():
    if _validation_stopped:
        raise OpenCodeError("closed")
    if _startup_failure:
        raise OpenCodeError(_startup_failure)


async def _run_validation(backoff):
    global _validation_task, _startup_failure, _retry_validation_after
    try:
        for attempt, delay in enumerate((0.0, *backoff), 1):
            if delay:
                await asyncio.sleep(delay)
            try:
                await validate_configured_model()
            except OpenCodeError as exc:
                error = exc
            except asyncio.TimeoutError:
                error = OpenCodeError("startup_timeout")
            else:
                _startup_failure = None
                _retry_validation_after = 0.0
                return None
            code = error.code
            logger.warning("opencode_model_validation code=%s attempt=%d", code, attempt)
            if code not in _TRANSIENT_VALIDATION_ERRORS:
                break
        record_startup_failure(code)
        _retry_validation_after = time.monotonic() + _RECOVERY_COOLDOWN
        return error.with_traceback(None)
    finally:
        _validation_task = None


async def ensure_model_validated(*, startup=False):
    """Share an ACP probe across callers. Only startup uses the backoff sequence."""
    global _validation_task
    if _validation_stopped:
        raise OpenCodeError("closed")
    if _validation_task is None:
        if not startup and _startup_failure:
            if (
                _startup_failure not in _TRANSIENT_VALIDATION_ERRORS
                or time.monotonic() < _retry_validation_after
            ):
                raise OpenCodeError(_startup_failure)
        elif not startup and _available_models is not None:
            return
        _validation_task = asyncio.create_task(_run_validation(_STARTUP_BACKOFF if startup else ()))
    try:
        error = await asyncio.shield(_validation_task)
    except asyncio.CancelledError:
        if _validation_stopped and not asyncio.current_task().cancelling():
            raise OpenCodeError("closed") from None
        raise
    if isinstance(error, ModelResolutionError):
        raise ModelResolutionError(error.available_model_ids)
    if error is not None:
        raise OpenCodeError(error.code)


async def stop_validation():
    global _validation_stopped, _validation_task
    _validation_stopped = True
    task = _validation_task
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if _validation_task is task:
            _validation_task = None


async def _fetch_available_models(model=None):
    # No credentials are shared across services, including during discovery.
    cfg = settings()
    probe = Engine({**cfg, "model": model or cfg["requested_model"], "catalog_only": True})
    try:
        return await asyncio.wait_for(probe.available_models(), cfg["queue_timeout_seconds"])
    finally:
        await probe.close()


async def validate_configured_model():
    """Validate the requested subset of each service's ACP catalog independently."""
    global _available_models
    cfg = settings()
    requested = cfg["requested_models"]
    _settings["model"] = ""
    _settings["model_errors"] = {}
    _available_models = None
    services = {}
    for model in requested:
        services.setdefault(model.partition("/")[0], []).append(model)
    slots = asyncio.Semaphore(cfg["max_concurrency"])

    async def check(models):
        async with slots:
            try:
                catalog = (
                    await _fetch_available_models()
                    if len(services) == 1
                    else await _fetch_available_models(models[0])
                )
            except OpenCodeError as exc:
                return {model: exc for model in models}
            except TimeoutError:
                return {model: OpenCodeError("startup_timeout") for model in models}
        failures = {}
        for model in models:
            try:
                resolve_model(model, catalog)
            except ModelResolutionError as exc:
                failures[model] = exc
        return failures

    async with asyncio.TaskGroup() as probes:
        tasks = [probes.create_task(check(models)) for models in services.values()]
    failures = {model: error for task in tasks for model, error in task.result().items()}
    for model, error in failures.items():
        logger.warning("opencode_model_validation model=%s code=%s", model, error.code)
    _settings["model_errors"] = {model: error.code for model, error in failures.items()}
    _available_models = [model for model in requested if model not in failures]
    if requested and not _available_models:
        raise next(
            (error for error in failures.values() if error.code in _TRANSIENT_VALIDATION_ERRORS),
            failures[requested[0]],
        )
    _settings["model"] = next(iter(_available_models), "")
    for model in _available_models:
        logger.info("OpenCode model 已通过 ACP 校验，实际 modelId=%s", model)
    return _settings["model"] or None


def cached_model_check(model):
    """Inspect only the catalog and startup outcome of this loaded configuration."""
    if not model or not _settings or model not in _settings["requested_models"]:
        return False, None
    error = _settings["model_errors"].get(model)
    return bool(model in (_available_models or ()) and not error), error or _startup_failure


def resolve_model_id(requested):
    _check_startup()
    model = explicit_model(requested)
    if model not in _settings["requested_models"]:
        raise OpenCodeError("model_unavailable")
    if error := _settings["model_errors"].get(model):
        raise OpenCodeError(error)
    if _available_models is None:
        raise OpenCodeError("model_not_validated")
    return resolve_model(model, _available_models)


def _validated_model_ids():
    return [
        model for model in (_available_models or ()) if not _settings["model_errors"].get(model)
    ]


async def available_model_ids():
    await ensure_model_validated()
    return _validated_model_ids()


def settings():
    if _settings is None:
        raise OpenCodeError("closed")
    return dict(_settings)


def acquire_engine():
    global _engine
    if (
        _engine is None
        or _engine.closed
        or any(
            _engine.cfg.get(key) != value
            for key, value in settings().items()
            if key != "requested_model"
        )
    ):
        _engine = Engine(settings(), effort_store=_effort_store)
    _engine.references += 1
    return _engine


async def release_engine(engine):
    global _engine
    engine.references -= 1
    if engine.references == 0:
        await engine.close()
        if _engine is engine:
            _engine = None


async def stop_providers(context, *, detach=False):
    manager = getattr(context, "provider_manager", None)
    owned = {
        key: instance
        for key, instance in getattr(manager, "inst_map", {}).items()
        if getattr(instance, "_astrbot_opencode_plugin", False) is True
    }
    # Close shared engines before terminating adapters so pending callers see
    # a provider error and AstrBot can apply its usual fallback.
    engines = {p.engine for p in owned.values() if p.engine is not None}
    if _engine is not None:
        engines.add(_engine)
    results = await asyncio.gather(*(engine.close() for engine in engines), return_exceptions=True)
    if detach:
        for key, instance in owned.items():
            if manager.inst_map.get(key) is not instance:
                continue
            if manager.curr_provider_inst is instance:
                context._astrbot_opencode_selected_id = key
            await manager.terminate_provider(key)
    else:
        results.extend(
            await asyncio.gather(
                *(provider.terminate() for provider in owned.values()), return_exceptions=True
            )
        )
    for failure in results:
        if isinstance(failure, BaseException):
            raise failure


def engine_health():
    return (
        _engine.health()
        if _engine is not None
        else {"process_alive": False, "active": 0, "queue_depth": 0, "cached_sessions": 0}
    )


def _build_default_source_config():
    return {
        "id": DEFAULT_SOURCE_ID,
        "provider": "opencode",
        "type": PROVIDER_TYPE,
        "provider_type": "chat_completion",
        "enable": True,
        "key": "",
        "api_base": "",
        "modalities": ["text"],
    }


async def _commit_configuration(config, updates):
    """Reference ProviderRegistry._commit_configuration, without account storage."""
    missing = object()
    changes = {key: value for key, value in updates.items() if config.get(key, missing) != value}
    if not changes:
        return
    previous = {key: deepcopy(config[key]) if key in config else missing for key in changes}
    proposed = deepcopy(changes)
    config.update(changes)

    async def save():
        try:
            if (
                await config.save_config_async() is False
                and await config.save_config_async() is False
            ):
                raise OpenCodeError("registration_save_failed")
        except BaseException as exc:
            for key, value in previous.items():
                # As in the reference plugin, do not overwrite a concurrent edit.
                if config.get(key) != proposed[key]:
                    continue
                if value is missing:
                    config.pop(key, None)
                else:
                    config[key] = value
            if not isinstance(exc, Exception):
                raise
            raise OpenCodeError("registration_save_failed") from None

    # AstrBot writes the config in a worker thread. The write can still commit
    # after its awaiter is cancelled, so let its own success/rollback finish.
    saving = asyncio.create_task(save())
    try:
        await asyncio.shield(saving)
    except asyncio.CancelledError:
        await asyncio.gather(saving, return_exceptions=True)
        raise


def _owns_model(model, source_ids):
    source = model.get("provider_source_id")
    return source in source_ids or (not source and model.get("type") == PROVIDER_TYPE)


async def ensure_default_source_and_model(config, *, foreign_instances=()):
    """Publish only our source/model; never change model selection or fallbacks."""
    sources = deepcopy(config.get("provider_sources", []))
    models = deepcopy(config.get("provider", []))
    owned_sources = [s for s in sources if s.get("type") == PROVIDER_TYPE]
    source = next((s for s in owned_sources if s["id"] == DEFAULT_SOURCE_ID), None)
    source = source or next(iter(owned_sources), None)
    if source is None:
        if any(s.get("id") == DEFAULT_SOURCE_ID for s in sources):
            raise OpenCodeError("source_id_conflict")
        source = _build_default_source_config()
        sources.append(source)
        owned_sources.append(source)
    for item in owned_sources:
        item.update(key="", api_base="", provider_type="chat_completion", modalities=["text"])
        item.setdefault("enable", True)
    source_ids = {s["id"] for s in owned_sources}

    def owned(model):
        return _owns_model(model, source_ids)

    for item in models:
        if owned(item):
            item.update(key="", api_base="", modalities=["text"])
    targets = []
    cfg = settings()
    if not cfg["requested_models"]:
        logger.warning("请配置明确的 OpenCode provider/model，保存并重载插件。")
    for model_id in _available_models or ():
        native_id = f"{PROVIDER_TYPE}:{model_id}"
        exact = next((m for m in models if m.get("id") == native_id), None)
        target = (
            exact
            if exact is not None and owned(exact)
            else next(
                (
                    m
                    for m in models
                    if owned(m)
                    and m.get("model") == model_id
                    and not m.get("id", "").startswith(f"{PROVIDER_TYPE}:")
                    and m["id"] not in foreign_instances
                    and m not in targets
                ),
                None,
            )
        )
        if (target is None and exact is not None) or (
            (target["id"] if target else native_id) in foreign_instances
        ):
            cfg["model_errors"][model_id] = "model_id_conflict"
            logger.warning("opencode_native_registration model=%s code=model_id_conflict", model_id)
            continue
        if target is None:
            target = {"id": native_id, "enable": source.get("enable", True)}
            models.append(target)
        targets.append(target)
        target.update(
            model=model_id,
            provider_source_id=source["id"],
            type=PROVIDER_TYPE,
            provider_type="chat_completion",
            key="",
            api_base="",
            modalities=["text", "image"],
        )
        target.setdefault("enable", True)
        if target.get(_SUSPENDED) and source.get("enable", True):
            target.pop(_SUSPENDED)
            target["enable"] = True

    if _available_models and not targets:
        raise OpenCodeError("model_id_conflict")

    # Preserve owned IDs and user settings so default/fallback references and
    # rollback survive. Only restore models that the plugin itself disabled.
    for item in models:
        if owned(item) and item not in targets and item.get("enable", True):
            item["enable"] = False
            item[_SUSPENDED] = True
    await _commit_configuration(config, {"provider_sources": sources, "provider": models})
    return {target["id"] for target in targets}


async def initialize(context):
    """Ensure native config, then refresh instances with the OAuth plugin's lifecycle."""
    config = context.astrbot_config_mgr.default_conf
    try:
        await ensure_model_validated(startup=True)
    except OpenCodeError:
        models = deepcopy(config.get("provider", []))
        source_ids = {
            source["id"]
            for source in config.get("provider_sources", [])
            if source.get("type") == PROVIDER_TYPE
        }
        cfg = settings()
        for model in models:
            model_id = model.get("model")
            removed = model_id not in cfg["requested_models"]
            absent_from_catalog = cfg["model_errors"].get(model_id) == "model_unavailable"
            if (
                _owns_model(model, source_ids)
                and model.get("enable", True)
                and (removed or absent_from_catalog)
            ):
                model.update({"enable": False, _SUSPENDED: True})
        await _commit_configuration(config, {"provider": models})
        # Rebind surviving entries so a later request can recover from a transient fault.
        await _reload_host_models(context, stopped_only=True)
        raise
    manager = getattr(context, "provider_manager", None)
    foreign = {
        key
        for key, instance in getattr(manager, "inst_map", {}).items()
        if not getattr(instance, "_astrbot_opencode_plugin", False)
    }
    target_ids = await ensure_default_source_and_model(config, foreign_instances=foreign)
    _settings["model"] = next(iter(_validated_model_ids()), "")
    await _reload_host_models(context, target_ids)


async def _reload_host_models(context, target_ids=(), *, stopped_only=False):
    config = context.astrbot_config_mgr.default_conf
    manager = getattr(context, "provider_manager", None)
    if manager is None:
        return
    # Same on_change synchronization as the reference plugin's coordinator.
    manager.provider_sources_config = config.get("provider_sources", [])
    manager.providers_config = config.get("provider", [])
    source_ids = {
        source["id"]
        for source in config.get("provider_sources", [])
        if source.get("type") == PROVIDER_TYPE
    }
    instances = getattr(manager, "inst_map", {})
    selected = getattr(manager, "curr_provider_inst", None)
    selected_id = next((key for key, instance in instances.items() if instance is selected), None)
    saved_selection = getattr(context, "_astrbot_opencode_selected_id", None)
    if saved_selection is not None:
        del context._astrbot_opencode_selected_id
        if selected is None:
            selected_id = saved_selection
    # On cold start AstrBot loads providers after plugin.initialize(). Its MCP
    # initialization task also distinguishes a running manager with zero models.
    running = bool(instances) or getattr(manager, "_mcp_init_task", None) is not None
    try:
        for model in list(config.get("provider", [])):
            own_model = _owns_model(model, source_ids)
            should_load = model["id"] in instances or (
                running and model["id"] in target_ids and model.get("enable", True)
            )
            if stopped_only:
                instance = instances.get(model["id"])
                should_load = getattr(
                    instance, "_astrbot_opencode_plugin", False
                ) is True and getattr(instance, "_closed", False)
                if instance is None and running and model.get("enable"):
                    should_load = model.get("model") in settings()["requested_models"]
            instance = instances.get(model["id"])
            if instance is not None and not getattr(instance, "_astrbot_opencode_plugin", False):
                continue
            if not own_model or not should_load:
                continue
            from .provider import OpenCodeCLIProvider

            await manager.reload(model)
            if model.get("enable", True) and not isinstance(
                instances.get(model["id"]), OpenCodeCLIProvider
            ):
                raise OpenCodeError("config")
    finally:
        # If the prior instance was disabled, don't restore a terminated object.
        # The configured default ID stays in AstrBot's settings.
        manager.curr_provider_inst = instances.get(selected_id) if selected_id else selected
