"""Documentation drift guard: README CLI table and skill/SKILL.md vs argparse.

README.md is the human reference, so its CLI Reference table must match the
parser exactly (every subcommand, every long flag). skill/SKILL.md is the
agent-facing summary and intentionally omits some flags (e.g. renew's
--force stays out of agent instructions), so it is only checked for
mentions that exist: every ``mobpool <cmd>`` and ``--flag`` it names must be
real, which catches renamed commands and typos without forcing full parity.
"""

from __future__ import annotations

import argparse
import re
import unittest
from pathlib import Path

from mobpool.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]
README_PATH = ROOT / "README.md"
SKILL_PATH = ROOT / "skill" / "SKILL.md"


def parser_surface() -> dict[str, set[str]]:
    """Map each subcommand to its long-option strings (excluding --help)."""
    parser = build_parser()
    subparsers: dict[str, argparse.ArgumentParser] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action.choices
            break
    assert subparsers is not None
    surface: dict[str, set[str]] = {}
    for name, subparser in subparsers.items():
        flags = {
            option
            for sub_action in subparser._actions
            for option in sub_action.option_strings
            if option.startswith("--") and option != "--help"
        }
        surface[name] = flags
    return surface


def readme_surface() -> tuple[dict[str, set[str]], int]:
    """Parse the CLI Reference table: ``| `mobpool <cmd>...` | flags | ...``."""
    documented: dict[str, set[str]] = {}
    rows = 0
    for line in README_PATH.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\|\s*`mobpool ([a-z]+)", line)
        if not match:
            continue
        cells = re.split(r"(?<!\\)\|", line)
        flags = set(re.findall(r"--[a-z-]+", cells[2])) if len(cells) > 2 else set()
        documented[match.group(1)] = flags
        rows += 1
    return documented, rows


class TestDocsDrift(unittest.TestCase):
    def test_readme_cli_table_matches_parser(self) -> None:
        documented, rows = readme_surface()
        self.assertEqual(rows, len(documented), "duplicate rows in README CLI table")
        self.assertEqual(documented, parser_surface())

    def test_skill_commands_and_flags_exist_in_parser(self) -> None:
        surface = parser_surface()
        problems: list[str] = []
        mentions = 0
        lines = SKILL_PATH.read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, start=1):
            found = list(re.finditer(r"mobpool ([a-z]+)", line))
            for index, mention in enumerate(found):
                mentions += 1
                command = mention.group(1)
                end = found[index + 1].start() if index + 1 < len(found) else len(line)
                flags = re.findall(r"--[a-z-]+", line[mention.end() : end])
                if command not in surface:
                    problems.append(
                        f"SKILL.md:{lineno}: unknown mobpool command {command!r}"
                    )
                    continue
                unknown = sorted(set(flags) - surface[command])
                if unknown:
                    problems.append(
                        f"SKILL.md:{lineno}: {command} flags not in parser: {unknown}"
                    )
        self.assertGreater(mentions, 0, "no mobpool mentions found in SKILL.md")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
