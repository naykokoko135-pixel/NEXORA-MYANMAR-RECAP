"""Regression tests for deterministic script de-duplication before QC."""
from studio.pipeline import _remove_exact_duplicate_script_sentences


def test_removes_exact_duplicate_burmese_lines_across_sections():
    sections = [
        {"title": "Intro", "kind": "intro", "items": [
            {"my": "သူသည် အိမ်သို့ ပြန်လာသည်။", "en": "He returns home."},
            {"my": "မိုးတွေ ရွာနေသည်။", "en": "It is raining."},
        ]},
        {"title": "Story", "kind": "story", "items": [
            {"my": "သူသည် အိမ်သို့ ပြန်လာသည်။", "en": "He returns home again."},
            {"my": "ရန်သူများ ရောက်လာကြသည်။", "en": "Enemies arrive."},
        ]},
    ]
    cleaned, removed = _remove_exact_duplicate_script_sentences(sections)
    assert removed == 1
    assert [x["my"] for s in cleaned for x in s["items"]] == [
        "သူသည် အိမ်သို့ ပြန်လာသည်။", "မိုးတွေ ရွာနေသည်။", "ရန်သူများ ရောက်လာကြသည်။"
    ]
    assert cleaned[0]["title"] == "Intro"
    assert cleaned[1]["title"] == "Story"


def test_normalizes_whitespace_but_preserves_distinct_sentences():
    sections = [{"title": "Story", "items": [
        {"my": "သူ   ပြန်လာသည်။"},
        {"my": "သူ ပြန်လာသည်။"},
        {"my": "သူ ပြန်မလာပါ။"},
    ]}]
    cleaned, removed = _remove_exact_duplicate_script_sentences(sections)
    assert removed == 1
    assert [x["my"] for x in cleaned[0]["items"]] == ["သူ   ပြန်လာသည်။", "သူ ပြန်မလာပါ။"]


def test_does_not_mutate_original_section_or_items():
    original = [{"title": "Story", "items": [{"my": "တစ်ကြောင်း။"}, {"my": "တစ်ကြောင်း။"}]}]
    cleaned, removed = _remove_exact_duplicate_script_sentences(original)
    assert removed == 1
    assert len(original[0]["items"]) == 2
    assert len(cleaned[0]["items"]) == 1
