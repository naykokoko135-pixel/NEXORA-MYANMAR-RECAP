from studio.video_recap import _analysis_chunk_ranges


def test_feature_length_video_is_split_into_bounded_analysis_segments():
    duration = 28 * 60 + 13
    chunks = _analysis_chunk_ranges(duration, chunk_seconds=240, min_tail_seconds=120)

    assert len(chunks) == 7
    assert chunks[0][0] == 0
    assert all(length <= 300 for _, length in chunks)
    assert sum(length for _, length in chunks) == duration
    for (start, length), (next_start, _) in zip(chunks, chunks[1:]):
        assert round(start + length, 3) == next_start


def test_short_final_tail_is_merged_without_losing_source_coverage():
    duration = 28 * 60 + 13
    chunks = _analysis_chunk_ranges(duration, chunk_seconds=240, min_tail_seconds=120)

    assert chunks[-1][1] == 253
    assert chunks[-1][0] == 24 * 60


def test_short_video_stays_as_one_analysis_segment():
    assert _analysis_chunk_ranges(180, chunk_seconds=240) == [(0.0, 180.0)]
