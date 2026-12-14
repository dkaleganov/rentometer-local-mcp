"""The MCP server entry point.

Startup does three things in a fixed order.

*Redaction first.* The logging handler and the exception hook are installed
before the settings are read, so a failure while reading them is already one
redacted line on stderr. stdout carries the MCP protocol and nothing else.

*Settings second.* A setting that can't be read stops the server with exit
status 2 and a message that names the variable, never its value.

*No key, no journal, no network at startup.* Building the server registers
tools from the settings alone. A client can list the tools and call the cost
tool on a machine with no API key, and nothing is created on disk until a paid
call is made.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from typing import Any, Final

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from pydantic import ValidationError

from . import __version__, downloads, journal
from .config import (
    CAP_VARIABLES,
    ConfigurationError,
    Settings,
    default_state_dir,
    load_settings,
)
from .costs import TOOL_COSTS, CreditType
from .descriptions import instructions_text
from .redaction import install_excepthook, install_logging, register_environment_secret
from .runtime import Runtime
from .tools import register_tools

log = logging.getLogger("rentometer_local_mcp")

SERVER_NAME: Final = "rentometer-local-mcp"
SERVER_TITLE: Final = "Rentometer (unofficial, local)"
WEBSITE_URL: Final = "https://github.com/dkaleganov/rentometer-local-mcp"

UNKNOWN_TOOL_TEXT: Final = (
    "That tool is not available on this server. It may be switched off by the owner's "
    "settings: call rentometer_get_costs to see which tools are on. Nothing was sent."
)

#: A fixed phrase for each kind of argument problem. Pydantic's own message is
#: never used: for some kinds it quotes the value that was rejected.
_ARGUMENT_PROBLEMS: Final[dict[str, str]] = {
    "missing": "is required",
    "extra_forbidden": "is not an argument of this tool",
    "unexpected_keyword_argument": "is not an argument of this tool",
    "literal_error": "is not one of the allowed values",
    "enum": "is not one of the allowed values",
    "string_pattern_mismatch": "is not in the expected format",
    "string_too_long": "is too long",
    "string_too_short": "is too short",
    "too_long": "has too many items",
    "too_short": "has too few items",
    "greater_than": "is below the allowed range",
    "greater_than_equal": "is below the allowed range",
    "less_than": "is above the allowed range",
    "less_than_equal": "is above the allowed range",
    "finite_number": "must be a finite number",
}


def instructions(settings: Settings, served: Collection[str]) -> str:
    """What a model should know before it calls anything, under these settings."""
    return instructions_text(
        served=served,
        caps={pool: settings.cap(pool) for pool in CreditType},
        memory_seconds=settings.cache_ttl_seconds,
    )


class LocalServer(MCPServer):
    """The SDK's server with one change, at the call boundary.

    The SDK validates arguments before a tool runs and reports a failure with
    pydantic's text, which quotes the rejected value. A value pasted into the
    wrong argument, an API key included, would come back in the error and go to
    the log. Both messages are rebuilt here from fixed phrases: the argument's
    name and the kind of problem, never the value. An unknown tool name is
    answered with fixed text for the same reason.
    """

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        declared = await self._declared(name)
        if declared is not None and any(key not in declared for key in arguments):
            # The SDK would drop an argument it doesn't know and run the tool
            # anyway. A misspelled filter would then be a paid call the caller
            # didn't mean.
            takes = (
                "Its arguments are: " + ", ".join(declared) + "."
                if declared
                else "It takes no arguments."
            )
            raise ToolError(
                f"{name} was not called: it was given an argument it doesn't have. {takes} "
                "Nothing was sent and nothing was charged."
            )
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as failure:
            # The SDK logs nothing once this is replaced, so the log line the
            # message promises is written here: the exception's type and where
            # it was raised, never its text.
            failed: BaseException = failure.__cause__ or failure
            log.error(
                "tool=%s failed unexpectedly",
                name,
                exc_info=(type(failed), failed, failed.__traceback__),
            )
            raise ToolError(
                f"{name} failed unexpectedly. Details are in the server's log, with values "
                "left out. If this was a paid call, check rentometer_get_costs before "
                "trying again."
            ) from None
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, ValidationError):
                raise ToolError(await self._argument_error(name, cause)) from None
            if cause is None and str(exc) == f"Unknown tool: {name}":
                raise ToolError(UNKNOWN_TOOL_TEXT) from None
            raise

    async def _declared(self, name: str) -> Mapping[str, Any] | None:
        """The arguments ``name`` publishes, or ``None`` for a tool that isn't served."""
        for tool in await self.list_tools():
            if tool.name == name:
                properties: Mapping[str, Any] = (tool.input_schema or {}).get("properties", {})
                return properties
        return None

    async def _argument_error(self, name: str, error: ValidationError) -> str:
        declared = await self._declared(name) or {}
        problems: list[str] = []
        for item in error.errors(include_input=False, include_url=False, include_context=False):
            location = item.get("loc") or ()
            # Only a published argument name may be repeated. Anything else
            # could be a key the caller invented.
            head = str(location[0]) if location else ""
            field = head if head in declared else "an argument"
            row = next((part for part in location[1:] if isinstance(part, int)), None)
            where = field if row is None else f"{field} (item {row}, counting from 0)"
            problem = _ARGUMENT_PROBLEMS.get(str(item.get("type")), "has the wrong type or value")
            text = f"{where} {problem}"
            if text not in problems:
                problems.append(text)
        return (
            f"{name} was not called: " + "; ".join(problems[:6]) + ". Nothing was sent and "
            "nothing was charged."
        )


def open_journal(
    settings: Settings,
    env: Mapping[str, str] | None = None,
    now: Callable[[], datetime] | None = None,
) -> journal.Journal | None:
    """The spend journal, when the owner allows spending and the platform can lock."""
    if not settings.any_paid or not journal.SUPPORTED:
        return None
    directory = settings.state_dir or default_state_dir(env)
    return journal.Journal(
        directory, settings.caps, lookup_window_seconds=settings.cache_ttl_seconds, now=now
    )


def build_server(
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    env: Mapping[str, str] | None = None,
    now: Callable[[], datetime] | None = None,
    clock: Callable[[], float] | None = None,
) -> tuple[MCPServer, Runtime, list[str]]:
    """Build the server. Every keyword exists for tests: a fake transport, a
    fixed environment, and clocks that can be moved."""
    runtime = Runtime(
        settings,
        journal=open_journal(settings, env, now),
        transport=transport,
        env=env,
        now=now,
        clock=clock or time.monotonic,
    )
    served = frozenset(entry.tool for entry in TOOL_COSTS if runtime.enabled(entry.tool))
    server = LocalServer(
        name=SERVER_NAME,
        title=SERVER_TITLE,
        version=__version__,
        instructions=instructions(settings, served),
        website_url=WEBSITE_URL,
        log_level=settings.log_level,  # type: ignore[arg-type]
    )
    registered = register_tools(server, runtime)
    return server, runtime, registered


def main() -> int:
    """Run the server on stdio. Returns the process exit status."""
    install_excepthook()
    register_environment_secret()
    install_logging("WARNING")
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        sys.stderr.write(f"rentometer-local-mcp can't start: {exc}\n")
        return 2
    install_logging(settings.log_level)
    if settings.any_paid and not journal.SUPPORTED:
        log.warning(
            "daily caps are set but this platform lacks POSIX file locking; paid tools are off"
        )
    if settings.download_dir is not None and not downloads.SUPPORTED:
        log.warning(
            "a report folder is set but this platform can't save a report safely; "
            "the save tool is off"
        )
    for pool in CreditType:
        if settings.cap(pool) == 0:
            log.info("%s tools are off: %s is 0 or unset", pool.value, CAP_VARIABLES[pool])
    server, _, registered = build_server(settings)
    log.info("version=%s tools=%d", __version__, len(registered))
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
