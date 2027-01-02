"""Tests never use the real Claude CLI (or the Claude plan): the studio looks for the ``claude``
program only where ``VIDEO_STUDIO_CLAUDE_CLI`` says, and "none" means it isn't installed. Tests of
the CLI director point it at a stand-in program (tests/test_claude_cli.py)."""
import os

os.environ["VIDEO_STUDIO_CLAUDE_CLI"] = "none"
