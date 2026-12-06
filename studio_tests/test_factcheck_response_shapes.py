"""Regression tests for strict, provider-tolerant story fact-check parsing."""
import pytest

from studio.base import script


def test_factcheck_accepts_explicit_array_of_indexed_verdicts(monkeypatch):
    items = [
        {"my": "ဇာတ်ကောင်က တံခါးဖွင့်သည်။", "en": "The character opens the door."},
        {"my": "ဇာတ်ကောင်က မြို့ကို ဖျက်ဆီးသည်။", "en": "The character destroys the city."},
    ]
    monkeypatch.setattr(
        script,
        "llm",
        lambda *_args, **_kwargs: (
            '[{"index":0,"supported":true},{"index":1,"supported":false}]'
        ),
    )

    assert script.llm_factcheck(items, "The character opens the door.") == [items[0]]


def test_factcheck_accepts_unsupported_boolean_rows(monkeypatch):
    items = [{"my": "စာကြောင်း။", "en": "A sentence."}]
    monkeypatch.setattr(
        script, "llm", lambda *_args, **_kwargs: '[{"index":0,"unsupported":true}]'
    )

    assert script.llm_factcheck(items, "Source evidence") == []


def test_factcheck_rejects_ambiguous_verdict_rows(monkeypatch):
    items = [{"my": "စာကြောင်း။", "en": "A sentence."}]
    monkeypatch.setattr(
        script, "llm", lambda *_args, **_kwargs: '[{"sentence":"A sentence."}]'
    )

    with pytest.raises(RuntimeError, match="refusing unverified narration"):
        script.llm_factcheck(items, "Source evidence")


def test_factcheck_rejects_out_of_range_indexes(monkeypatch):
    items = [{"my": "စာကြောင်း။", "en": "A sentence."}]
    monkeypatch.setattr(
        script, "llm", lambda *_args, **_kwargs: '{"unsupported":[2]}'
    )

    with pytest.raises(RuntimeError, match="outside the narration item range"):
        script.llm_factcheck(items, "Source evidence")



def test_factcheck_accepts_ordered_verdicts_without_indexes(monkeypatch):
    items = [
        {"my": "အတည်ပြုနိုင်သည်။", "en": "This is supported."},
        {"my": "မထောက်ခံနိုင်ပါ။", "en": "This is unsupported."},
    ]
    monkeypatch.setattr(
        script,
        "llm",
        lambda *_args, **_kwargs: '[{"verdict":"supported"},{"verdict":"unsupported"}]',
    )

    assert script.llm_factcheck(items, "Source evidence") == [items[0]]


def test_factcheck_accepts_numeric_string_indexes(monkeypatch):
    items = [
        {"my": "ပထမစာကြောင်း။", "en": "First line."},
        {"my": "ဒုတိယစာကြောင်း။", "en": "Second line."},
    ]
    monkeypatch.setattr(
        script,
        "llm",
        lambda *_args, **_kwargs: '[{"index":"1","verdict":"unsupported"}]',
    )

    assert script.llm_factcheck(items, "Source evidence") == [items[0]]



def test_factcheck_retries_narration_array_with_verdict_only_prompt(monkeypatch):
    items = [
        {"my": "ပထမစာကြောင်း။", "en": "First line."},
        {"my": "ဒုတိယစာကြောင်း။", "en": "Second line."},
    ]
    replies = iter([
        '[{"my":"ပထမစာကြောင်း။","en":"First line."}]',
        '{"unsupported":[1]}',
    ])
    prompts = []

    def fake_llm(prompt, *_args, **_kwargs):
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr(script, "llm", fake_llm)

    assert script.llm_factcheck(items, "Source evidence") == [items[0]]
    assert len(prompts) == 2
    assert "Do NOT write or repeat narration" in prompts[1]
