"""Settings, read once from the launch environment.

Everything here is the owner's policy: how many credits may be spent in a day,
how large a batch may be, whether a report may be saved and where. It is read
from the environment the server was started with, which the model that calls
the tools cannot change. Nothing here is a tool argument.

Every spending setting defaults to off. A fresh install can read an account and
search for areas; it cannot spend a credit until its owner sets a cap.

A setting that can't be read stops the server at startup. A mistyped cap that
quietly became some default would be a spend limit the owner never chose.

Errors name the variable and what it accepts. They never repeat the value: a
value pasted into the wrong variable could be the API key.
"""

from __future__ import annotations

import math
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from .costs import CreditType

ENV_API_KEY: Final = "RENTOMETER_API_KEY"
ENV_DAILY_QUICKVIEW: Final = "RENTOMETER_DAILY_QUICKVIEW_CREDITS"
ENV_DAILY_PREMIUM: Final = "RENTOMETER_DAILY_PREMIUM_CREDITS"
ENV_DAILY_PRO_REPORT: Final = "RENTOMETER_DAILY_PRO_REPORT_CREDITS"
ENV_MAX_BATCH_SIZE: Final = "RENTOMETER_MAX_BATCH_SIZE"
ENV_STATE_DIR: Final = "RENTOMETER_STATE_DIR"
ENV_CACHE_TTL: Final = "RENTOMETER_CACHE_TTL_SECONDS"
ENV_USD_QUICKVIEW: Final = "RENTOMETER_USD_PER_QUICKVIEW_CREDIT"
ENV_USD_PREMIUM: Final = "RENTOMETER_USD_PER_PREMIUM_CREDIT"
ENV_USD_PRO_REPORT: Final = "RENTOMETER_USD_PER_PRO_REPORT_CREDIT"
ENV_DOWNLOAD_DIR: Final = "RENTOMETER_DOWNLOAD_DIR"
ENV_TOOL_TAG: Final = "RENTOMETER_TOOL_TAG"
ENV_TIMEOUT: Final = "RENTOMETER_TIMEOUT_SECONDS"
ENV_LOG_LEVEL: Final = "RENTOMETER_LOG_LEVEL"

CAP_VARIABLES: Final[dict[CreditType, str]] = {
    CreditType.QUICKVIEW: ENV_DAILY_QUICKVIEW,
    CreditType.PREMIUM: ENV_DAILY_PREMIUM,
    CreditType.PRO_REPORT: ENV_DAILY_PRO_REPORT,
}

USD_VARIABLES: Final[dict[CreditType, str]] = {
    CreditType.QUICKVIEW: ENV_USD_QUICKVIEW,
    CreditType.PREMIUM: ENV_USD_PREMIUM,
    CreditType.PRO_REPORT: ENV_USD_PRO_REPORT,
}

#: The most a daily cap may be set to. A ceiling on a typo, not a recommendation.
MAX_DAILY_CAP: Final = 100_000

#: Rentometer accepts up to 1,000 properties in a batch.
API_MAX_BATCH_SIZE: Final = 1_000

DEFAULT_CACHE_TTL_SECONDS: Final = 12 * 60 * 60
MAX_CACHE_TTL_SECONDS: Final = 7 * 24 * 60 * 60

DEFAULT_TIMEOUT_SECONDS: Final = 30.0
MIN_TIMEOUT_SECONDS: Final = 5.0
MAX_TIMEOUT_SECONDS: Final = 120.0

#: The shape Rentometer documents for its ``tool`` label.
TOOL_TAG_PATTERN: Final = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")

LOG_LEVELS: Final = ("INFO", "WARNING", "ERROR", "CRITICAL")
DEFAULT_LOG_LEVEL: Final = "WARNING"

STATE_DIR_NAME: Final = "rentometer-local-mcp"

_TRUE: Final = frozenset({"1", "true", "yes", "on"})
_FALSE: Final = frozenset({"", "0", "false", "no", "off"})

#: A key is opaque to this server. These bounds only reject values that could
#: not be sent as a header: empty, absurdly long, or holding anything but
#: visible ASCII (a space or a control character would also allow header
#: injection).
_KEY_MAX_LENGTH: Final = 512
_KEY_ALLOWED: Final = re.compile(r"[\x21-\x7e]+")


class ConfigurationError(Exception):
    """A setting could not be used. The message is safe to show: it never holds a value."""


@dataclass(frozen=True)
class Settings:
    """The owner's policy for this server. Holds no secret."""

    #: Credits of each type that may be spent per UTC calendar day.
    caps: Mapping[CreditType, int] = field(default_factory=lambda: dict.fromkeys(CreditType, 0))
    #: Most properties one batch may hold. 0 means no batch tool.
    max_batch_size: int = 0
    #: Where the spend journal lives. ``None`` means the default location.
    state_dir: Path | None = None
    cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS
    #: The owner's own price per credit, when they chose to state it.
    usd_per_credit: Mapping[CreditType, float] = field(default_factory=dict)
    #: Where a report PDF may be saved. ``None`` means no save tool.
    download_dir: Path | None = None
    #: The analytics label sent to Rentometer. ``None`` means none is sent.
    tool_tag: str | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    log_level: str = DEFAULT_LOG_LEVEL

    def cap(self, credit_type: CreditType) -> int:
        return self.caps.get(credit_type, 0)

    @property
    def any_paid(self) -> bool:
        """Whether any credit type may be spent at all."""
        return any(self.cap(credit_type) > 0 for credit_type in CreditType)


def _int_setting(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    text = raw.strip()
    if not (text.isascii() and text.isdigit()):
        raise ConfigurationError(f"{name} must be a whole number from {low} to {high}.")
    value = int(text)
    if not low <= value <= high:
        raise ConfigurationError(f"{name} must be a whole number from {low} to {high}.")
    return value


def _float_setting(
    env: Mapping[str, str], name: str, default: float | None, low: float, high: float
) -> float | None:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        raise ConfigurationError(f"{name} must be a number from {low:g} to {high:g}.") from None
    if not math.isfinite(value) or not low <= value <= high:
        raise ConfigurationError(f"{name} must be a number from {low:g} to {high:g}.")
    return value


def _existing_folder(env: Mapping[str, str], name: str) -> Path | None:
    """An absolute path to a real folder that already exists, or ``None`` when unset."""
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return None
    candidate = Path(raw.strip()).expanduser()
    if not candidate.is_absolute():
        raise ConfigurationError(f"{name} must be an absolute path to a folder.")
    try:
        # lstat, so a symlink is seen as a symlink and refused: the folder the
        # owner named is the folder that gets written, with no indirection.
        info = candidate.lstat()
    except OSError:
        raise ConfigurationError(f"{name} must name a folder that already exists.") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ConfigurationError(f"{name} must name a real folder, not a link or a file.")
    return candidate.resolve(strict=True)


def _state_dir(env: Mapping[str, str]) -> Path | None:
    """Where the owner wants the journal, or ``None`` for the default.

    Unlike the report folder this one need not exist yet: the journal creates
    it, private to the user, the first time a paid call is made.
    """
    raw = env.get(ENV_STATE_DIR)
    if raw is None or raw.strip() == "":
        return None
    candidate = Path(raw.strip()).expanduser()
    if not candidate.is_absolute():
        raise ConfigurationError(f"{ENV_STATE_DIR} must be an absolute path.")
    return candidate


def default_state_dir(env: Mapping[str, str] | None = None) -> Path:
    """``$XDG_STATE_HOME/rentometer-local-mcp``, else ``~/.local/state/rentometer-local-mcp``."""
    source = os.environ if env is None else env
    xdg = source.get("XDG_STATE_HOME", "").strip()
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / STATE_DIR_NAME
    return Path.home() / ".local" / "state" / STATE_DIR_NAME


def _tool_tag(env: Mapping[str, str]) -> str | None:
    raw = env.get(ENV_TOOL_TAG)
    if raw is None or raw.strip() == "":
        return None
    value = raw.strip().lower()
    if not TOOL_TAG_PATTERN.fullmatch(value):
        raise ConfigurationError(
            f"{ENV_TOOL_TAG} must be 1 to 64 characters: lower-case letters, digits, "
            "'_', '.' or '-', starting with a letter or digit. Leave it unset to send no label."
        )
    if value == env.get(ENV_API_KEY, "").strip().lower():
        # The label travels in the URL. The key must not.
        raise ConfigurationError(f"{ENV_TOOL_TAG} must not be the API key.")
    return value


def _log_level(env: Mapping[str, str]) -> str:
    raw = env.get(ENV_LOG_LEVEL)
    if raw is None or raw.strip() == "":
        return DEFAULT_LOG_LEVEL
    value = raw.strip().upper()
    if value not in LOG_LEVELS:
        raise ConfigurationError(f"{ENV_LOG_LEVEL} must be one of {', '.join(LOG_LEVELS)}.")
    return value


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Read the owner's settings. Raises :class:`ConfigurationError` on any bad one."""
    source = os.environ if env is None else env

    caps = {
        credit_type: _int_setting(source, name, 0, 0, MAX_DAILY_CAP)
        for credit_type, name in CAP_VARIABLES.items()
    }
    usd: dict[CreditType, float] = {}
    for credit_type, name in USD_VARIABLES.items():
        value = _float_setting(source, name, None, 0.0, 1_000.0)
        if value is not None:
            usd[credit_type] = value
    timeout = _float_setting(
        source, ENV_TIMEOUT, DEFAULT_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS
    )
    return Settings(
        caps=caps,
        max_batch_size=_int_setting(source, ENV_MAX_BATCH_SIZE, 0, 0, API_MAX_BATCH_SIZE),
        state_dir=_state_dir(source),
        cache_ttl_seconds=_int_setting(
            source, ENV_CACHE_TTL, DEFAULT_CACHE_TTL_SECONDS, 0, MAX_CACHE_TTL_SECONDS
        ),
        usd_per_credit=usd,
        download_dir=_existing_folder(source, ENV_DOWNLOAD_DIR),
        tool_tag=_tool_tag(source),
        timeout_seconds=DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout,
        log_level=_log_level(source),
    )


def read_api_key(env: Mapping[str, str] | None = None) -> str:
    """The API key, read at the moment a request needs it.

    Read late on purpose: the server can start, list its tools and answer the
    cost tool with no key at all, and a key is never held in a settings object
    that might be logged or dumped. The process environment does not change
    after launch, so late is still the launch value.
    """
    source = os.environ if env is None else env
    key = source.get(ENV_API_KEY, "").strip()
    if not key:
        raise ConfigurationError(
            f"No Rentometer API key is configured. Set {ENV_API_KEY} in the environment "
            "this server is started with."
        )
    if len(key) > _KEY_MAX_LENGTH or not _KEY_ALLOWED.fullmatch(key):
        raise ConfigurationError(
            f"{ENV_API_KEY} is not usable as an HTTP header value: it must be visible ASCII "
            f"with no spaces or control characters, at most {_KEY_MAX_LENGTH} characters."
        )
    return key
