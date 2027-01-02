"""Tests never use the real Claude CLI or Codex CLI (or the person's Claude or ChatGPT plan): the
studio looks for the ``claude`` program only where ``VIDEO_STUDIO_CLAUDE_CLI`` says and for the
``codex`` program only where ``VIDEO_STUDIO_CODEX_CLI`` says, and "none" means it isn't installed.
Tests of the CLI directors point them at stand-in programs (tests/test_claude_cli.py,
tests/test_codex_cli.py)."""
import os

os.environ["VIDEO_STUDIO_CLAUDE_CLI"] = "none"
os.environ["VIDEO_STUDIO_CODEX_CLI"] = "none"
