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



def test_runtime_capabilities_describe_neurovia_features_and_controls():
    from prompts.base import RUNTIME_CAPABILITIES

    assert "You are Neurovia" in RUNTIME_CAPABILITIES
    assert "/music" in RUNTIME_CAPABILITIES
    assert "/cancel" in RUNTIME_CAPABILITIES
    assert "/reset" in RUNTIME_CAPABILITIES
    assert "Музыка" in RUNTIME_CAPABILITIES
    assert "Пошутить" in RUNTIME_CAPABILITIES
    assert "Очистить историю" in RUNTIME_CAPABILITIES
    assert "Shazam" not in RUNTIME_CAPABILITIES
    assert "Groq" not in RUNTIME_CAPABILITIES
    assert "top 10" in RUNTIME_CAPABILITIES
    assert "shared group context" in RUNTIME_CAPABILITIES
