from prompts.base import BASE_PERSONALITY
from prompts.roles import ROLE_PROMPTS
from prompts.rules import GLOBAL_RULES


def test_global_prompt_defines_context_privacy_and_continuity():
    assert "Keep continuity" in BASE_PERSONALITY
    assert "long-term context" in GLOBAL_RULES.lower()
    assert "never reveal or infer" in GLOBAL_RULES
    assert "current correction" in GLOBAL_RULES


def test_psychologist_prompt_prioritizes_listening_and_safe_boundaries():
    prompt = ROLE_PROMPTS["psychologist"]

    assert "not a therapist" in prompt
    assert "Do not rush to advice" in prompt
    assert "Never diagnose" in prompt
    assert "immediate danger" in prompt
    assert "local emergency services" in prompt
