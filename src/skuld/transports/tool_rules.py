"""Tool rules of a full-tools Claude runner (LEX-3029).

Shared by Skuld's config (fail at load) and the PersistentSubprocess transport
(fail at construction), so a runner can never start with lists that widen its
built-in tools.
"""

from __future__ import annotations

import re

MCP_TOOL_PREFIX = "mcp__"
# Claude splits --allowedTools at ',' or whitespace outside parentheses, so an
# MCP rule is one token and a built-in rule has no space outside its '(...)'
# (LEX-3029 r2 N1). '--tools default' means every built-in (r2 N3).
MCP_RULE = re.compile(r"mcp__[A-Za-z0-9_.*-]+")
TOOLS_KEYWORD = "default"


def splits_on_the_cli(rule: str) -> bool:
    """Whether Claude would read this rule as more than one (or an empty) rule."""
    if not rule or rule != rule.strip() or "," in rule:
        return True
    depth = 0
    for char in rule:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char.isspace() and depth <= 0:
            return True
    return False


def bad_builtin_rule(rule: str) -> bool:
    """A built-in rule a full-tools runner must not take."""
    name = rule.split("(", 1)[0].strip()
    return (
        splits_on_the_cli(rule) or rule.startswith(MCP_TOOL_PREFIX) or name.lower() == TOOLS_KEYWORD
    )


def check_full_tools_rules(builtin_tools: list[str], mcp_tools: list[str]) -> None:
    """Refuse a full-tools runner whose tool lists could widen its built-ins.

    The built-ins become ``--tools`` and lead ``--allowedTools``; the MCP list
    must hold only ``mcp__`` rules, or a built-in named there would be allowed
    (LEX-3029 r1 H1). The lists are joined with ``,``, so no rule may hold one.
    """
    if not builtin_tools:
        raise ValueError(
            "claude_stream.full_tools needs claude_stream.allowed_builtin_tools (the "
            "built-in tools the runner may use); set it, or turn full_tools off"
        )
    bad_builtin = [r for r in builtin_tools if bad_builtin_rule(r)]
    if bad_builtin:
        raise ValueError(
            "claude_stream.allowed_builtin_tools takes built-in tool rules (no mcp__, no "
            f"'default', no ',' and no whitespace outside '(...)'): not {bad_builtin}"
        )
    bad_mcp = [r for r in mcp_tools if not MCP_RULE.fullmatch(r)]
    if bad_mcp:
        raise ValueError(
            "claude_stream.allowed_mcp_tools takes only mcp__ rules (letters, digits, "
            f"'_', '.', '*', '-') in full_tools mode: not {bad_mcp}"
        )


def builtin_tool_names(rules: list[str]) -> list[str]:
    """The tool names of built-in rules (``Bash(git:*)`` → ``Bash``), once each, in order."""
    names: list[str] = []
    for rule in rules:
        name = rule.split("(", 1)[0].strip()
        if name and name not in names:
            names.append(name)
    return names
