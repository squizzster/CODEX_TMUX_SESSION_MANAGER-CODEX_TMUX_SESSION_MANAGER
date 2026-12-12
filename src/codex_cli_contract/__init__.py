"""Versioned Codex CLI contracts shared by Rodex routing and name safety."""

from dataclasses import replace

from .contract import (
    CodexCliClassificationReason,
    CodexCliContract,
    CodexCliInvocation,
    CodexCliOptionSpec,
    CodexCliRoute,
    CodexOptionValueArity,
)
from .v0_151_0 import (
    CODEX_CLI_0_151_0,
    CODEX_CLI_0_151_0_COMMAND_TOKENS,
    CODEX_CLI_0_151_0_OPTION_SPECS,
)

# Retain the exact baseline fixture and add confirmed native command names
# without widening the interactive option grammar.
RODEX_CODEX_CLI = replace(CODEX_CLI_0_151_0, command_tokens=CODEX_CLI_0_151_0.command_tokens | {"migrate-nfs-db"})

__all__ = [
    "CODEX_CLI_0_151_0",
    "CODEX_CLI_0_151_0_COMMAND_TOKENS",
    "CODEX_CLI_0_151_0_OPTION_SPECS",
    "RODEX_CODEX_CLI",
    "CodexCliClassificationReason",
    "CodexCliContract",
    "CodexCliInvocation",
    "CodexCliOptionSpec",
    "CodexCliRoute",
    "CodexOptionValueArity",
]
