from studio.pipeline import _analysis_story_scenes
from studio.base import script


def test_pipeline_uses_normalized_video_recap_frames():
    frames = [
        {"time": float(i * 60), "description": f"Observed scene {i}", "actions": ["moves"]}
        for i in range(18)
    ]
    selected = _analysis_story_scenes({"frames": frames})
    assert selected == frames
    _, sections = script.plan({
        "title": "Test animation",
        "category": "Cartoon",
        "video_frames": selected,
        "recap_style": "comedy",
    }, "youtube")
    assert len(sections) > 1
    assert all("Observed scene" in facts for _, facts, _ in sections)


def test_pipeline_accepts_raw_gemini_scenes_when_frames_absent():
    scenes = [
        {"start": float(i * 30), "end": float((i + 1) * 30), "description": f"Scene {i}"}
        for i in range(7)
    ]
    assert _analysis_story_scenes({"scenes": scenes}) == scenes


def test_pipeline_does_not_replace_missing_timestamps_with_summary_text():
    assert _analysis_story_scenes({
        "frames": [],
        "scenes": [],
        "story_notes": "A long prose summary must not become fake timestamped scenes.",
    }) == []
