"""Tilth for Codex keeps long OpenAI Codex sessions going when the context window is full."""

__version__ = "0.2.1"


class BadSettings(ValueError):
    """tilth.toml is there and can't be read. Said in a sentence, and never guessed around."""
