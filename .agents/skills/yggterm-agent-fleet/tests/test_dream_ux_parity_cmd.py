#!/usr/bin/env python3
"""Tests for remote UX-parity workspace command construction."""

import importlib.util
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "ygg-dream-orchestrator.py"
SPEC = importlib.util.spec_from_file_location("ygg_dream_orchestrator", SCRIPT_PATH)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MOD)


class TestUxParityCommand(unittest.TestCase):
    def test_default_uses_remote_home_expansion(self):
        cmd = MOD.build_ux_parity_enqueue_cmd(
            repo="~/gh/repo",
            cli="zcode-queue",
            route="autoclaw",
            prompt_file="~/.yggterm/config/dream/ux-parity-prompt.md",
            workspace=None,
            env={},
        )
        self.assertIn('--workspace "$HOME/gh/zcode-tui--ux-sol-2"', cmd)
        self.assertNotIn(str(Path.home()), cmd)

    def test_env_override_is_shlex_quoted(self):
        cmd = MOD.build_ux_parity_enqueue_cmd(
            repo="~/gh/repo",
            cli="zcode-queue",
            route="autoclaw",
            prompt_file="~/.yggterm/config/dream/ux-parity-prompt.md",
            workspace=None,
            env={"YGG_UX_PARITY_WORKSPACE": "/srv/work/space with spaces;id"},
        )
        self.assertIn("--workspace '/srv/work/space with spaces;id'", cmd)

    def test_explicit_workspace_overrides_env_and_is_quoted(self):
        cmd = MOD.build_ux_parity_enqueue_cmd(
            repo="~/gh/repo",
            cli="zcode-queue",
            route="autoclaw",
            prompt_file="~/.yggterm/config/dream/ux-parity-prompt.md",
            workspace="/opt/custom dir/ws",
            env={"YGG_UX_PARITY_WORKSPACE": "/ignored"},
        )
        self.assertIn("--workspace '/opt/custom dir/ws'", cmd)
        self.assertNotIn("/ignored", cmd)


if __name__ == "__main__":
    unittest.main()
