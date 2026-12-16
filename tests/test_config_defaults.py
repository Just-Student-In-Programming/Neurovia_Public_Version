"""Regression tests for conservative token-budget defaults."""

import os

import config


def test_compact_context_and_response_defaults_respect_environment_overrides():
    assert config.MAX_HISTORY_CONTEXT_MESSAGES == int(
        os.getenv("MAX_HISTORY_CONTEXT_MESSAGES", "6")
    )
    assert config.MAX_HISTORY_CONTEXT_CHARS == int(
        os.getenv("MAX_HISTORY_CONTEXT_CHARS", "2400")
    )
    assert config.MAX_AI_RESPONSE_TOKENS == int(
        os.getenv("MAX_AI_RESPONSE_TOKENS", "1200")
    )
