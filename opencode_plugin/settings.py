"""Validate paths and limits before opening the isolated CLI."""

from pathlib import Path

from .effort import valid_effort
from .errors import MESSAGES, OpenCodeError
from .protocol import explicit_model

PATH_DEFAULTS = {
    "cli_binary": "/usr/local/bin/opencode",
    "bubblewrap_binary": "/usr/bin/bwrap",
    "auth_path": "~/.local/share/astrbot-opencode/opencode/auth.json",
}


def configured_path(config, name):
    value = config.get(name, PATH_DEFAULTS[name])
    if not isinstance(value, str) or any(c in value for c in "\r\n\x00"):
        raise ValueError
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError
    return str(path)


def configured_models(config):
    """Keep the first occurrence of each exact ID, with a count of invalid entries."""
    values = config.get("model_ids", [])
    if not isinstance(values, list):
        return (), 1
    if not values or all(isinstance(value, str) and not value.strip() for value in values):
        values = [config.get("model_id", "")]
    ids = {}
    invalid = 0
    for value in values:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                continue
        try:
            ids[explicit_model(value)] = None
        except OpenCodeError:
            invalid += 1
    return tuple(ids), invalid


def settings_from(config):
    try:
        models, invalid = configured_models(config)
        if invalid and not models:
            raise OpenCodeError("model")
        model = models[0] if models else ""
        cfg = {"model": model, "requested_model": model, "requested_models": models}
        defaults = config.get("effort_defaults", {})
        if not isinstance(defaults, dict):
            raise ValueError
        for key, value in defaults.items():
            explicit_model(key)
            if not valid_effort(value):
                raise OpenCodeError("effort_option")
        cfg["effort_defaults"] = dict(defaults)
        cfg["sandbox_enabled"] = config.get("sandbox_enabled", True)
        if type(cfg["sandbox_enabled"]) is not bool:
            raise ValueError
        notice = config.get("image_unsupported_message", "")
        if not isinstance(notice, str) or len(notice) > 240 or "\x00" in notice:
            raise ValueError
        cfg["image_unsupported_message"] = notice.strip() or MESSAGES["image_unsupported"]
        cfg["protected_paths"] = [str(Path(__file__).resolve().parents[1])]
        for name, default, minimum, maximum in (
            ("timeout_seconds", 120, 1, 1800),
            ("queue_timeout_seconds", 120, 1, 3600),
            ("max_concurrency", 2, 1, 8),
            ("queue_capacity", 64, 1, 1024),
            ("context_max_bytes", 262144, 1024, 4194304),
            ("output_max_bytes", 2097152, 1024, 4194304),
            ("max_sessions", 128, 1, 4096),
        ):
            value = config.get(name, default)
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError
            value = int(value)
            if not minimum <= value <= maximum:
                raise ValueError
            cfg[name] = value
        for name in PATH_DEFAULTS:
            if name == "bubblewrap_binary" and not cfg["sandbox_enabled"]:
                continue
            cfg[name] = configured_path(config, name)
        return cfg
    except OpenCodeError:
        raise
    except (ValueError, TypeError, AttributeError, OverflowError, RuntimeError):
        raise OpenCodeError("config") from None
