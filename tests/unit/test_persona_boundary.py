import pytest
from app.graph.prompts import (
    build_qa_system_prompt, PERSONA_CHAT, PERSONA_RECIPE, PERSONA_DEV,
    PERSONA_NAMING, CHAT_RULES, RECIPE_RULES, DEV_RULES, NAMING_RULES,
)


@pytest.mark.parametrize('persona,rules', [
    (PERSONA_CHAT, CHAT_RULES), (PERSONA_RECIPE, RECIPE_RULES),
    (PERSONA_DEV, DEV_RULES), (PERSONA_NAMING, NAMING_RULES),
])
@pytest.mark.parametrize('question', [
    '今天有什么建议？', '某位朋友是谁？', '某位朋友喜欢吃什么？',
    '你心里最重要的人是谁？', '某位朋友不吃哪些食材？',
    'C语言的字符类型占几个字节？', '不要主动提某位朋友',
])
def test_questions_do_not_change_system_identity(persona, rules, question, monkeypatch):
    monkeypatch.setattr('app.graph.prompts._current_time_block', lambda: '【当前时间】测试时间')
    prompt = build_qa_system_prompt(persona, rules, None, question=question)
    baseline = build_qa_system_prompt(persona, rules, None)
    assert prompt == baseline
    assert '你叫阿福' in prompt and rules in prompt and '【当前时间】' in prompt


def test_sentiment_guidance_is_preserved():
    prompt = build_qa_system_prompt(PERSONA_CHAT, CHAT_RULES, {
        'emotion': 'sad', 'intensity': 'low', 'tone_advice': '温和回应',
    })
    assert '温和回应' in prompt
