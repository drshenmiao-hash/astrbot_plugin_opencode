"""Types shared by the ACP effort option, configuration and request queue."""

import re
from dataclasses import dataclass

from .errors import OpenCodeError

_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def valid_effort(value):
    return isinstance(value, str) and _VALUE.fullmatch(value) is not None


@dataclass(frozen=True)
class EffortState:
    current: str
    options: tuple[str, ...]


@dataclass(frozen=True)
class EffortCommand:
    # None means inspect. The literal "default" is a value offered by ACP.
    value: str | None


class EffortOptionError(OpenCodeError):
    def __init__(self, options):
        super().__init__("effort_option")
        self.args = (
            f"[opencode:effort_option] 该档位不在当前模型的 ACP 选项中。可用档位：{', '.join(options)}",
        )
