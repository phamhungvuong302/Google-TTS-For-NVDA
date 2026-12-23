from __future__ import annotations

import json
import unicodedata
import unittest

from tests.test_support import ROOT, load_driver_module
from tests.test_support import pcm_bytes as _pcm
from tests.test_support import pcm_samples as _samples

CORPUS_PATH = ROOT / "tests" / "segmentation_corpus.json"
processing = load_driver_module("speech_processing")
_SEGMENTER = processing.DEFAULT_TEXT_SEGMENTER
SUPPORTED_SCHEMA_VERSION = 1
SUPPORTED_OPERATIONS = {"sentenceUnits", "latencySegments"}
REQUIRED_CATEGORIES = {
    "locale-punctuation",
    "abbreviation",
    "url",
    "emoji",
    "cjk",
    "thai",
    "long-sentence",
}


def _materialize_text(case: dict[str, object]) -> str:
    text = case.get("text")
    if isinstance(text, str):
        return text
    builder = case.get("textBuilder")
    if not isinstance(builder, dict):
        raise AssertionError(f"{case['id']}: text or textBuilder is required")
    pattern = str(builder.get("pattern", ""))
    repeat = int(builder.get("repeat", 1))
    separator = str(builder.get("separator", ""))
    return str(builder.get("prefix", "")) + separator.join([pattern] * repeat) + str(builder.get("suffix", ""))


def _sentence_units(segmenter: object, text: str) -> list[str]:
    starts = [0, *segmenter.find_sentence_splits(text)]
    ends = [*starts[1:], len(text)]
    return [text[start:end].strip() for start, end in zip(starts, ends, strict=False) if text[start:end].strip()]


class PcmSilenceShortenerTests(unittest.TestCase):
    processing = processing

    def _process(self, mode: str, pcm: bytes, chunks: list[int] | None = None) -> bytes:
        shortener = self.processing.create_pcm_silence_shortener(mode, 1000)
        if shortener is None:
            return pcm
        output = bytearray()
        if chunks is None:
            chunks = [len(pcm)]
        offset = 0
        for length in chunks:
            output.extend(shortener.feed(pcm[offset : offset + length]))
            offset += length
        output.extend(shortener.feed(pcm[offset:]))
        output.extend(shortener.finish())
        return bytes(output)

    def _process_segments(
        self,
        mode: str,
        segments: list[bytes],
        chunks: list[list[int]] | None = None,
    ) -> bytes:
        shortener = self.processing.create_pcm_silence_shortener(mode, 1000)
        if shortener is None:
            return b"".join(segments)
        output = bytearray()
        chunks = chunks or [[] for _segment in segments]
        for segment_index, segment in enumerate(segments):
            offset = 0
            for length in chunks[segment_index]:
                output.extend(shortener.feed(segment[offset : offset + length]))
                offset += length
            output.extend(shortener.feed(segment[offset:]))
            if segment_index < len(segments) - 1:
                output.extend(
                    shortener.flush_boundary(
                        shortenPause=mode == self.processing.PAUSE_MODE_SHORTEN_ALL,
                    )
                )
            else:
                output.extend(shortener.finish())
        return bytes(output)

    def test_three_pause_modes(self) -> None:
        pcm = _pcm(*([1000] * 4), *([0] * 100), *([1200] * 4), *([0] * 100))
        do_not_shorten = self._process(self.processing.PAUSE_MODE_DO_NOT_SHORTEN, pcm)
        end_only = _samples(self._process(self.processing.PAUSE_MODE_SHORTEN_END_ONLY, pcm))
        shorten_all = _samples(self._process(self.processing.PAUSE_MODE_SHORTEN_ALL, pcm))

        self.assertEqual(pcm, do_not_shorten)
        self.assertEqual((*([1000] * 4), *([0] * 100), *([1200] * 4), *([0] * 20)), end_only)
        self.assertEqual((*([1000] * 4), *([0] * 10), *([1200] * 4), *([0] * 10)), shorten_all)

    def test_noise_floor_is_inclusive(self) -> None:
        self.assertFalse(self.processing.pcm_has_audible_sample(_pcm(-48, 0, 48)))
        self.assertTrue(self.processing.pcm_has_audible_sample(_pcm(-49)))
        self.assertTrue(self.processing.pcm_has_audible_sample(_pcm(49)))

        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
        )
        output = shortener.feed(_pcm(*([48] * 60), 49, -49, *([0] * 60))) + shortener.finish()
        self.assertEqual((*([48] * 10), 49, -49, *([0] * 10)), _samples(output))

    def test_pcm_chunk_boundaries_do_not_change_output(self) -> None:
        pcm = _pcm(*([0] * 60), *([800] * 7), *([0] * 60), *([-900] * 7), *([0] * 60))
        whole = self._process(self.processing.PAUSE_MODE_SHORTEN_ALL, pcm)
        for split_offset in range(len(pcm) + 1):
            with self.subTest(single_split=split_offset):
                self.assertEqual(
                    whole,
                    self._process(self.processing.PAUSE_MODE_SHORTEN_ALL, pcm, chunks=[split_offset]),
                )
        for chunk_size in (1, 2, 3, 5, 17, 64):
            with self.subTest(chunk_size=chunk_size):
                chunks = [chunk_size] * (len(pcm) // chunk_size)
                self.assertEqual(
                    whole,
                    self._process(self.processing.PAUSE_MODE_SHORTEN_ALL, pcm, chunks=chunks),
                )

    def test_incomplete_detection_block_is_flushed_at_finish(self) -> None:
        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
        )
        pcm = _pcm(700, 700, 0, 0)
        self.assertEqual(b"", shortener.feed(pcm))
        self.assertEqual(pcm, shortener.finish())

    def test_incomplete_audible_block_is_flushed_at_hidden_boundary(self) -> None:
        first = _pcm(700, 800, 900, 1000)
        second = _pcm(-700, -800, -900, -1000)
        for mode in (
            self.processing.PAUSE_MODE_SHORTEN_END_ONLY,
            self.processing.PAUSE_MODE_SHORTEN_ALL,
        ):
            with self.subTest(mode=mode):
                shortener = self.processing.create_pcm_silence_shortener(mode, 1000)
                self.assertIsNotNone(shortener)
                self.assertEqual(b"", shortener.feed(first))
                self.assertEqual(
                    first,
                    shortener.flush_boundary(
                        shortenPause=mode == self.processing.PAUSE_MODE_SHORTEN_ALL,
                    ),
                )
                self.assertEqual(b"", shortener.feed(second))
                self.assertEqual(second, shortener.finish())

    def test_hidden_boundary_chunking_does_not_change_output(self) -> None:
        segments = [
            _pcm(*([0] * 7), *([700] * 4), *([0] * 43), 900),
            _pcm(1000, *([0] * 41), *([-800] * 4), *([0] * 52)),
        ]
        for mode in (
            self.processing.PAUSE_MODE_SHORTEN_END_ONLY,
            self.processing.PAUSE_MODE_SHORTEN_ALL,
        ):
            whole = self._process_segments(mode, segments)
            for segment_index, segment in enumerate(segments):
                for split_offset in range(len(segment) + 1):
                    with self.subTest(mode=mode, segment=segment_index, single_split=split_offset):
                        chunks = [[], []]
                        chunks[segment_index] = [split_offset]
                        self.assertEqual(whole, self._process_segments(mode, segments, chunks))
            for chunk_size in (1, 2, 3, 5, 17, 64):
                with self.subTest(mode=mode, chunk_size=chunk_size):
                    chunks = [[chunk_size] * (len(segment) // chunk_size) for segment in segments]
                    self.assertEqual(whole, self._process_segments(mode, segments, chunks))

    def test_end_only_preserves_hidden_boundary_and_shortens_final_end(self) -> None:
        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_END_ONLY,
            1000,
        )
        self.assertIsNotNone(shortener)
        first = shortener.feed(_pcm(*([700] * 3), *([0] * 90))) + shortener.flush_boundary(
            shortenPause=False,
        )
        second = shortener.feed(_pcm(*([900] * 2), *([0] * 80))) + shortener.finish()
        self.assertEqual((*([700] * 3), *([0] * 90)), _samples(first))
        self.assertEqual((*([900] * 2), *([0] * 20)), _samples(second))

    def test_shorten_all_shortens_hidden_boundary_and_final_end(self) -> None:
        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
        )
        self.assertIsNotNone(shortener)
        first = shortener.feed(_pcm(*([700] * 3), *([0] * 90))) + shortener.flush_boundary(
            shortenPause=True,
        )
        second = shortener.feed(_pcm(*([900] * 2), *([0] * 80))) + shortener.finish()
        self.assertEqual((*([700] * 3), *([0] * 10)), _samples(first))
        self.assertEqual((*([900] * 2), *([0] * 10)), _samples(second))

    def test_min_pause_trigger_ms_protects_brief_stop_closures(self) -> None:
        pcm = _pcm(*([900] * 5), *([0] * 15), *([850] * 5), *([0] * 40), *([800] * 5), *([0] * 40))
        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=20,
        )
        chunked_shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=20,
        )
        chunked_parts = [chunked_shortener.feed(pcm[i : i + 7]) for i in range(0, len(pcm), 7)]
        chunked_parts.append(chunked_shortener.finish())
        output = _samples(shortener.feed(pcm) + shortener.finish())
        self.assertEqual(output, _samples(b"".join(chunked_parts)))
        self.assertEqual((*([900] * 5), *([0] * 15), *([850] * 5), *([0] * 10), *([800] * 5), *([0] * 10)), output)

    def test_shorten_all_trims_leading_silence_below_min_pause_trigger_while_keeping_mid_stop_closures(self) -> None:
        pcm = _pcm(*([0] * 30), *([900] * 5), *([0] * 25), *([850] * 5), *([0] * 60))
        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=41,
        )
        output = _samples(shortener.feed(pcm) + shortener.finish())
        self.assertEqual((*([0] * 10), *([900] * 5), *([0] * 25), *([850] * 5), *([0] * 10)), output)

    def test_trailing_eof_glitch_suppressed_when_shortening_and_preserved_when_not_shortening(self) -> None:
        # Simulate SeaNet end-of-utterance convolutional click (2ms of 125 + 2ms of 0) after 80ms silence.
        pcm = _pcm(*([1500] * 10), *([0] * 80), 125, -125, 0, 0)
        for mode, keep_ms in (
            (self.processing.PAUSE_MODE_SHORTEN_END_ONLY, 20),
            (self.processing.PAUSE_MODE_SHORTEN_ALL, 10),
        ):
            with self.subTest(mode=mode):
                s_whole = self.processing.create_pcm_silence_shortener(mode, 1000, keep_ms, noiseFloor=110)
                expected = _samples(s_whole.feed(pcm) + s_whole.finish())
                self.assertEqual((*([1500] * 10), *([0] * keep_ms)), expected)

                # Verify chunk-boundary invariance across arbitrary byte splits.
                for chunk_size in (1, 3, 7, 13):
                    s_chunk = self.processing.create_pcm_silence_shortener(mode, 1000, keep_ms, noiseFloor=110)
                    parts = [s_chunk.feed(pcm[i : i + chunk_size]) for i in range(0, len(pcm), chunk_size)]
                    parts.append(s_chunk.finish())
                    self.assertEqual(expected, _samples(b"".join(parts)))

        # When flush_boundary(shortenPause=False) is requested, nothing is dropped.
        s_keep = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_END_ONLY, 1000, 20, noiseFloor=110
        )
        kept = _samples(s_keep.feed(pcm) + s_keep.flush_boundary(shortenPause=False))
        self.assertEqual(_samples(pcm), kept)

        # Real speech burst above glitch ceiling (e.g. loud final consonant) is preserved.
        loud_end = _pcm(*([1500] * 10), *([0] * 80), 900, -900)
        s_loud = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_END_ONLY, 1000, 20, noiseFloor=110
        )
        self.assertEqual(_samples(loud_end), _samples(s_loud.feed(loud_end) + s_loud.finish()))

        # Low-amplitude quiet speech followed by >10ms of silence (e.g. soft final -p burst) is preserved.
        soft_mid = _pcm(*([1500] * 10), *([0] * 80), 125, -125, *([0] * 40))
        s_soft = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_END_ONLY, 1000, 20, noiseFloor=110
        )
        self.assertEqual(
            (*([1500] * 10), *([0] * 80), 125, -125, *([0] * 20)),
            _samples(s_soft.feed(soft_mid) + s_soft.finish()),
        )

    def test_flush_boundary_trim_next_leading_silence_prevents_double_gap(self) -> None:
        seg0 = _pcm(*([1200] * 5), *([0] * 90))
        seg1 = _pcm(*([0] * 45), *([1100] * 5), *([0] * 80))

        # Unpunctuated hidden boundary in mode 1 trims seg0 tail to 20ms and drops seg1's 45ms engine lead-in.
        s1 = self.processing.create_pcm_silence_shortener(self.processing.PAUSE_MODE_SHORTEN_END_ONLY, 1000, 20)
        out1 = (
            s1.feed(seg0)
            + s1.flush_boundary(shortenPause=True, trimNextLeadingSilence=True)
            + s1.feed(seg1)
            + s1.flush_boundary(shortenPause=False)
        )
        self.assertEqual((*([1200] * 5), *([0] * 20), *([1100] * 5), *([0] * 80)), _samples(out1))

        # Mode 2 keeps exactly 10ms at the hidden boundary instead of 10ms + 45ms.
        s2 = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL, 1000, 10, minPauseTriggerMs=41
        )
        out2 = (
            s2.feed(seg0)
            + s2.flush_boundary(shortenPause=True, trimNextLeadingSilence=True)
            + s2.feed(seg1)
            + s2.finish()
        )
        self.assertEqual((*([1200] * 5), *([0] * 10), *([1100] * 5), *([0] * 10)), _samples(out2))

    def test_zero_keep_and_zero_trigger_exact_fallback(self) -> None:
        pcm = _pcm(1000, 0, 0, 1000, 0, 0, 0, 1000)
        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=0,
            minPauseTriggerMs=0,
        )
        self.assertEqual((1000, 1000, 1000), _samples(shortener.feed(pcm) + shortener.finish()))

    def test_unknown_pause_mode_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.processing.create_pcm_silence_shortener("unknown", 24000)

    def test_punctuation_guided_shortener_targets_only_punctuation_pauses_and_is_chunk_invariant(self) -> None:
        # Layout at 1000 Hz (1 sample = 1 ms):
        # [0..30): 30ms lead silence -> trim to 10ms
        # [30..40): word 1
        # [40..160): 120ms non-punctuation stop closure (e.g. consonant stop closure) -> KEEP full 120ms
        # [160..170): word 2
        # [170..350): 180ms comma pause overlapping punctuation window [175..345] -> TRIM to 10ms
        # [350..360): word 3
        # [360..390): 30ms short dash/paren pause (< 45ms minPauseTriggerMs) overlapping [362..388] -> TRIM to 10ms
        # [390..400): word 4
        # [400..520): 120ms trailing silence -> TRIM to 10ms
        pcm = _pcm(
            *([0] * 30),
            *([1200] * 10),
            *([0] * 120),
            *([1300] * 10),
            *([0] * 180),
            *([1400] * 10),
            *([0] * 30),
            *([1500] * 10),
            *([0] * 120),
        )
        marks = [
            (0, False),
            (175, True),
            (345, False),
            (362, True),
            (388, False),
        ]

        def run_with_chunk_size(chunk_size: int) -> bytes:
            s = self.processing.create_pcm_silence_shortener(
                self.processing.PAUSE_MODE_SHORTEN_ALL,
                1000,
                keepSilenceMs=10,
                minPauseTriggerMs=45,
                punctuationGuided=True,
            )
            self.assertIsNotNone(s)
            for sample_off, is_punct in marks:
                s.note_timepoint(sample_off, isPausePunctuation=is_punct)
            out = bytearray()
            for off in range(0, len(pcm), chunk_size):
                out.extend(s.feed(pcm[off : off + chunk_size]))
            out.extend(s.finish())
            return bytes(out)

        expected = (
            *([0] * 10),
            *([1200] * 10),
            *([0] * 120),
            *([1300] * 10),
            *([0] * 10),
            *([1400] * 10),
            *([0] * 10),
            *([1500] * 10),
            *([0] * 10),
        )
        whole = run_with_chunk_size(len(pcm))
        self.assertEqual(expected, _samples(whole))
        for size in (1, 3, 7, 17, 64):
            with self.subTest(chunk_size=size):
                self.assertEqual(whole, run_with_chunk_size(size))

    def test_punctuation_guided_shortener_falls_back_when_no_timepoints_and_resets_across_boundary(self) -> None:
        # Without timepoints, punctuationGuided falls back to minPauseTriggerMs heuristic.
        pcm_no_tp = _pcm(*([1000] * 5), *([0] * 25), *([1100] * 5), *([0] * 80), *([1200] * 5), *([0] * 80))
        s_fb = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=45,
            punctuationGuided=True,
        )
        self.assertEqual(
            (*([1000] * 5), *([0] * 25), *([1100] * 5), *([0] * 10), *([1200] * 5), *([0] * 10)),
            _samples(s_fb.feed(pcm_no_tp) + s_fb.finish()),
        )

        # Open terminal punctuation mark at end of seg 0 must NOT leak into seg 1 after flush_boundary.
        seg0 = _pcm(*([1000] * 10), *([0] * 80))
        seg1 = _pcm(*([0] * 30), *([1100] * 10), *([0] * 100), *([1200] * 10), *([0] * 80))
        s_multi = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=45,
            punctuationGuided=True,
        )
        s_multi.note_timepoint(0, isPausePunctuation=False)
        s_multi.note_timepoint(10, isPausePunctuation=True)  # unclosed terminal '.' on seg 0
        out0 = s_multi.feed(seg0) + s_multi.flush_boundary(shortenPause=True, trimNextLeadingSilence=True)
        s_multi.set_shorten_internal_pauses(False)  # seg 1 has no internal punctuation
        out1 = s_multi.feed(seg1) + s_multi.finish()
        self.assertEqual((*([1000] * 10), *([0] * 10)), _samples(out0))
        self.assertEqual((*([1100] * 10), *([0] * 100), *([1200] * 10), *([0] * 10)), _samples(out1))

    def test_end_only_shorten_leading_silence_caps_lead_while_preserving_internal_pauses(self) -> None:
        pcm = _pcm(*([0] * 45), *([1000] * 5), *([0] * 120), *([1100] * 5), *([0] * 90))
        s = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_END_ONLY,
            1000,
            keepSilenceMs=20,
            shortenLeadingSilence=True,
        )
        self.assertEqual(
            (*([0] * 20), *([1000] * 5), *([0] * 120), *([1100] * 5), *([0] * 20)),
            _samples(s.feed(pcm) + s.finish()),
        )

    def test_pause_punctuation_context_and_internal_detection_helpers(self) -> None:
        for with_internal in (
            "Hello, world.",
            "Downloads (5)",
            "Uno - dos",
            "Eins—zwei",
            "你好，世界。",
            "مرحبا، بالعالم.",
            "Привет, мир.",
            "नमस्ते, दुनिया।",
            "Xin chào, thế giới.",
        ):
            with self.subTest(with_internal=with_internal):
                self.assertTrue(self.processing.text_has_internal_pause_punctuation(with_internal))

        for without_internal in (
            "Hello world.",
            "Hello...",
            'She said "Hello."',
            "Prix 3.14 ou 1,000 à 12:30",
            "bien-être et co-op",
            "Привет мир.",
            "こんにちは。",
            "Xin chào.",
            "https://example.com/a-b",
        ):
            with self.subTest(without_internal=without_internal):
                self.assertFalse(self.processing.text_has_internal_pause_punctuation(without_internal))

        # Pure non-word pause tokens match; abbreviations/numbers/plain spaces/quotes do not.
        t = 'Dr. Smith, 1,000 well-known — "hi." (1)'
        self.assertEqual((False, 0), self.processing.mark_starts_pause_punctuation(t, 0))  # 'Dr.'
        self.assertEqual((True, 11), self.processing.mark_starts_pause_punctuation(t, 9))  # ', '
        self.assertEqual((False, 11), self.processing.mark_starts_pause_punctuation(t, 11))  # '1,000'
        self.assertFalse(self.processing.mark_starts_pause_punctuation(t, t.index("-"))[0])  # '-' in 'well-known'
        self.assertTrue(self.processing.mark_starts_pause_punctuation(t, t.index("—") - 1)[0])  # ' — "'
        self.assertTrue(self.processing.mark_starts_pause_punctuation(t, t.index('."'))[0])  # '." ('
        self.assertEqual((True, 3), self.processing.mark_starts_pause_punctuation("你好，世界", 2))
        self.assertEqual((True, 7), self.processing.mark_starts_pause_punctuation("مرحبا، عالم", 5))
        self.assertFalse(self.processing.mark_starts_pause_punctuation("Привет мир", 6)[0])  # plain ' '


class PcmLeadBufferTests(unittest.TestCase):
    processing = processing

    def test_lead_is_released_once_and_later_pcm_passes_through(self) -> None:
        lead = self.processing.PcmLeadBuffer(sampleRate=1000, leadMs=3)
        self.assertEqual(b"", lead.feed(b"\x01\x02"))
        self.assertEqual(b"\x01\x02\x03\x04\x05\x06", lead.feed(b"\x03\x04\x05\x06"))
        self.assertEqual(b"\x07\x08", lead.feed(b"\x07\x08"))
        self.assertEqual(b"", lead.finish())

    def test_short_audio_flushes_without_loss(self) -> None:
        lead = self.processing.PcmLeadBuffer(sampleRate=1000, leadMs=10)
        self.assertEqual(b"", lead.feed(b"\x01\x02\x03\x04"))
        self.assertEqual(b"\x01\x02\x03\x04", lead.finish())
        self.assertEqual(b"\x05\x06", lead.feed(b"\x05\x06"))


class TextSegmenterTests(unittest.TestCase):
    processing = processing
    segmenter = _SEGMENTER
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))

    def test_medium_fast_first_segmentation_is_opt_in(self) -> None:
        text = (
            "This medium announcement deliberately has no punctuation and remains below the regular "
            "phrase limit while still being long enough to trigger a short first segment"
        )

        regular = list(self.segmenter.iter_text_segments_for_latency(text, False))
        fast_first = list(self.segmenter.iter_text_segments_for_latency(text, True))

        self.assertEqual([text], regular)
        self.assertGreaterEqual(len(fast_first), 2)
        self.assertLessEqual(len(fast_first[0]), self.processing.FAST_SOFT_PHRASE_SEGMENT_MAX_CHARS)
        self.assertEqual("".join(text.split()), "".join("".join(fast_first).split()))

    def test_fast_first_limit_applies_only_to_first_segment(self) -> None:
        text = " ".join(["latency"] * 100)

        segments = list(self.segmenter.iter_text_segments_for_latency(text, True))

        self.assertGreaterEqual(len(segments), 3)
        self.assertLessEqual(len(segments[0]), self.processing.FAST_SOFT_PHRASE_SEGMENT_MAX_CHARS)
        self.assertTrue(
            any(len(segment) > self.processing.FAST_SOFT_PHRASE_SEGMENT_MAX_CHARS for segment in segments[1:])
        )

    def test_fast_first_punctuation_free_intact_ceiling(self) -> None:
        """Verify sentences under the intact ceiling remain a single segment across scripts."""
        for text in (
            "This ordinary instructional sentence intentionally has no punctuation and stays intact as a single unit",
            "Une étude récente montre que les réglages audio sélectionnés donnent des résultats stables au quotidien.",
            "Недавнее тестирование показало что новая настройка звука обеспечивает стабильную работу системы сейчас.",
            "أظهرت التجارب الحديثة أن إعدادات الصوت المختارة تقدم نتائج مستقرة أثناء القراءة المتواصلة اليوم.",
            "Một nghiên cứu gần đây cho thấy rằng việc tối ưu hóa hiệu năng mang lại kết quả rất khả quan.",
        ):
            with self.subTest(text=text):
                self.assertEqual([text], list(self.segmenter.iter_text_segments_for_latency(text, True)))

    def test_trailing_orphan_protection_across_scripts(self) -> None:
        """Verify that segments never leave an orphan remainder below minimum threshold across scripts."""
        spaced_samples = (
            (
                "When we ran the new audio profile configuration across every test device all measured timing "
                "metrics on the system were recorded completely and archived in the central log database."
            ),
            (
                "Когда мы протестировали новую конфигурацию звукового профиля на всех устройствах то все "
                "полученные результаты измерений были полностью записаны и сохранены в общей базе данных."
            ),
            (
                "عندما قمنا باختبار إعدادات الصوت الجديدة على جميع الأجهزة المسجلة في المختبر تم توثيق "
                "كل القياسات الفعلية على النظام بالكامل وحفظها بشكل منظم في قاعدة البيانات الرئيسية."
            ),
            (
                "Khi chúng tôi tiến hành thử nghiệm cấu hình âm thanh mới thì toàn bộ kết quả "
                "đo đạc thực tế trên hệ thống đều được ghi nhận đầy đủ và lưu trữ vào cơ sở dữ liệu."
            ),
        )
        for long_text in spaced_samples:
            with self.subTest(long_text=long_text[:30]):
                segments = list(self.segmenter.iter_text_segments_for_latency(long_text, True))
                self.assertGreaterEqual(len(segments), 2)
                for segment in segments:
                    self.assertGreaterEqual(len(segment), self.processing.MIN_ORPHAN_SPACE_CHARS)

        cjk_long = (
            "我们在不同设备上测试新的语音配置文件时系统完整记录了所有实际测量数据并自动保存到主数据库中以便后续核对"
            "同时整个流程保持了连续播放且不会在结尾留下过短的零散片段确保每段文本都达到最小长度要求并继续处理后续朗读内容"
            "此外全部日志条目都会按顺序归档并用于核验每段输出的字符边界与语音衔接效果"
        )
        cjk_segments = list(self.segmenter.iter_text_segments_for_latency(cjk_long, True))
        self.assertGreaterEqual(len(cjk_segments), 2)
        for segment in cjk_segments:
            self.assertGreaterEqual(len(segment), self.processing.MIN_ORPHAN_NO_SPACE_CHARS)

    def test_fast_first_early_soft_break_preference(self) -> None:
        """Verify that an early comma is preferred for the first segment boundary across languages."""
        for text in (
            (
                "When we tested the updated audio configuration profile, the actual timing measurements "
                "collected on the system were logged completely and stored in the main database."
            ),
            (
                "Als wir das neue Audioprofil auf dem Gerät prüften, wurden alle gemessenen Werte "
                "auf dem System vollständig erfasst und anschließend in der Hauptdatenbank gespeichert."
            ),
            (
                "Когда мы проверили новую конфигурацию звука на системе, все фактические измерения "
                "были полностью зафиксированы и затем сохранены в основной базе данных проекта."
            ),
            (
                "Khi chúng tôi tiến hành thử nghiệm cấu hình âm thanh mới, kết quả đo đạc thực tế "
                "trên hệ thống được ghi nhận đầy đủ và lưu trữ vào cơ sở dữ liệu."
            ),
        ):
            with self.subTest(text=text[:30]):
                segments = list(self.segmenter.iter_text_segments_for_latency(text, True))
                self.assertEqual(2, len(segments))
                self.assertTrue(segments[0].endswith(","))
                self.assertLessEqual(len(segments[0]), self.processing.FAST_FIRST_PREFERRED_SOFT_CHARS + 5)
                self.assertGreaterEqual(len(segments[1]), self.processing.MIN_ORPHAN_SPACE_CHARS)

    def test_extend_cut_never_splits_multi_zwj_emoji_past_max_cut(self) -> None:
        family = "👨\u200d👩\u200d👧\u200d👦"
        text = "prefix" + family + "suffix"
        cut_inside_zwj = len("prefix") + 2
        extended = self.segmenter._extend_cut_over_combining_marks(text, cut_inside_zwj, cut_inside_zwj + 1)
        self.assertEqual(len("prefix") + len(family), extended)

    def test_fast_first_under_120_chars_stays_intact(self) -> None:
        """Verify single sentences under the 120-char trigger stay intact across languages."""
        for text in (
            "When we tested the updated audio configuration profile, all measured timing results were recorded.",
            "Cuando probamos la nueva configuración de audio en el equipo, todos los resultados quedaron guardados.",
            "Когда мы проверили новую настройку звука на системе, все измеренные результаты были сохранены.",
            "Khi chúng tôi tiến hành thử nghiệm cấu hình âm thanh mới, kết quả đo đạc thực tế được ghi nhận đầy đủ.",
        ):
            with self.subTest(text=text[:30]):
                self.assertEqual([text], list(self.segmenter.iter_text_segments_for_latency(text, True)))

    def test_sanitize_speech_text_normalizes_unicode_whitespace_and_pua(self) -> None:
        """Verify fast-path whitespace normalization preserves 1:1 character length."""
        raw = "Hello\u00a0world\u3000test\u202ffast\u2003space\ue000pua\U000f0001supp"
        sanitized = self.segmenter.sanitize_speech_text(raw)
        self.assertEqual(len(raw), len(sanitized))
        self.assertEqual("Hello world test fast space pua supp", sanitized)

    def test_cjk_punctuation_free_intact_ceiling(self) -> None:
        """Verify CJK text under the intact ceiling stays whole without orphan tail."""
        cjk_text = (
            "这是一段专门用于测试无标点符号文本在自适应分段算法下保持完整朗读而不产生孤立片段的中文句子内容并且测试语句长度"
            * 2
        )
        cjk_85 = cjk_text[:85]
        segments = list(self.segmenter.iter_text_segments_for_latency(cjk_85, True))
        self.assertEqual([cjk_85], segments)

    def test_corpus_schema(self) -> None:
        self.assertEqual(SUPPORTED_SCHEMA_VERSION, self.corpus.get("schemaVersion"))
        self.assertIsInstance(self.corpus.get("source"), dict)
        cases = self.corpus.get("cases")
        self.assertIsInstance(cases, list)
        self.assertTrue(cases)
        seen_ids: set[str] = set()
        for case in cases:
            self.assertIsInstance(case, dict)
            case_id = case.get("id")
            self.assertIsInstance(case_id, str)
            self.assertTrue(case_id)
            self.assertNotIn(case_id, seen_ids, f"Duplicate corpus case ID: {case_id}")
            seen_ids.add(case_id)
            self.assertIn(case.get("category"), REQUIRED_CATEGORIES, case_id)
            operation = case.get("operation")
            self.assertIn(operation, SUPPORTED_OPERATIONS, case_id)
            self.assertNotEqual("text" in case, "textBuilder" in case, case_id)
            _materialize_text(case)
            if operation == "sentenceUnits":
                expected = case.get("expected")
                self.assertIsInstance(expected, list, case_id)
                self.assertTrue(all(isinstance(segment, str) and segment for segment in expected), case_id)
            else:
                self.assertIsInstance(case.get("assert"), dict, case_id)

    def test_corpus_cases(self) -> None:
        for case in self.corpus["cases"]:
            with self.subTest(case=case["id"]):
                text = _materialize_text(case)
                operation = case["operation"]
                if operation == "sentenceUnits":
                    self.assertEqual(case["expected"], _sentence_units(self.segmenter, text))
                elif operation == "latencySegments":
                    segments = list(
                        self.segmenter.iter_text_segments_for_latency(text, bool(case.get("fastFirstSegment", False)))
                    )
                    self._assert_latency_segments(case, text, segments)
                else:
                    self.fail(f"Unknown corpus operation: {operation}")

    def _assert_latency_segments(self, case: dict[str, object], text: str, segments: list[str]) -> None:
        assertions = case["assert"]
        self.assertGreaterEqual(len(segments), assertions.get("minSegmentCount", 1))
        if "maxSegmentLength" in assertions:
            self.assertLessEqual(max(map(len, segments)), assertions["maxSegmentLength"])
        if "firstMaxLength" in assertions:
            self.assertLessEqual(len(segments[0]), assertions["firstMaxLength"])
        if assertions.get("preservesNonWhitespace"):

            def compact(value):
                return "".join(value.split())

            self.assertEqual(compact(text), compact("".join(segments)))
        forbidden_starts = tuple(assertions.get("forbidSegmentStartCharacters", []))
        forbidden_ends = tuple(assertions.get("forbidSegmentEndCharacters", []))
        for segment in segments:
            self.assertTrue(segment)
            if forbidden_starts:
                self.assertNotIn(segment[0], forbidden_starts)
            if forbidden_ends:
                self.assertNotIn(segment[-1], forbidden_ends)
            if assertions.get("noLeadingCombiningMark"):
                self.assertFalse(unicodedata.category(segment[0]).startswith("M"))

    def test_corpus_covers_requested_categories(self) -> None:
        categories = {case["category"] for case in self.corpus["cases"]}
        self.assertTrue(categories >= REQUIRED_CATEGORIES)

    def test_no_space_script_segment_limit_ascii_fast_path(self) -> None:
        """Verify ASCII strings return None immediately via fast path, while CJK/Thai return correct limits."""
        # Pure ASCII text returns None without scanning
        self.assertIsNone(self.segmenter._no_space_script_segment_limit("Hello world pure ascii text", 100))
        self.assertIsNone(self.segmenter._no_space_script_segment_limit("1234567890 !@#$%^&*()_+", 100))
        self.assertIsNone(self.segmenter._no_space_script_segment_limit("https://example.com/path?q=1", 100))

        # CJK text returns 80 chars limit
        cjk_text = "这是用于测试没有空格的长文本分段" * 5
        self.assertEqual(80, self.segmenter._no_space_script_segment_limit(cjk_text, 240))

        # Thai text returns 70 chars limit
        thai_text = "ข้อความภาษาไทยสำหรับทดสอบการแบ่งข้อความยาว" * 3
        self.assertEqual(70, self.segmenter._no_space_script_segment_limit(thai_text, 240))

    def test_is_no_space_script_character_ascii_fast_path(self) -> None:
        """Verify _is_no_space_script_character fast path for ASCII and accurate recognition for scripts."""
        is_no_space = self.processing._is_no_space_script_character
        # ASCII characters return False immediately
        for ch in ("a", "Z", "0", "9", " ", ".", "-", "\n"):
            self.assertFalse(is_no_space(ch))

        # CJK / Thai / Khmer / SE Asian UCD 18.0.0 letters return True
        for ch in ("中", "文", "ก", "ข", "\u1b83", "\u3105", "\ua000", "\U00011700", "\U00011f04", "\U0001e6c0"):
            self.assertTrue(is_no_space(ch))

        # UCD 18.0.0 extended non-letter ranges (Bopomofo tones, Sundanese Supp., Yi Radicals, Myanmar Ext-C)
        for cp in (0x02EA, 0x1CC0, 0xA490, 0x116D0):
            self.assertIsNotNone(self.processing._find_no_space_range(cp))
        self.assertTrue(self.processing._is_word_character("\U000116d0"))

        # Unassigned slots inside Unicode blocks are not matched
        for unassigned in ("\u0e83", "\u1cc8", "\ua4c7", "\U000116e4"):
            self.assertIsNone(self.processing._find_no_space_range(ord(unassigned)))
            self.assertFalse(is_no_space(unassigned))

        # Halfwidth Katakana sound marks stay attached when extending cuts
        self.assertEqual(2, self.segmenter._extend_cut_over_combining_marks("\uff76\uff9e", 1, 2))
        self.assertEqual(2, self.segmenter._extend_cut_over_combining_marks("\uff8a\uff9f", 1, 2))

        # UCD 18.0.0 Pe closer, Pd hyphen, Po abbreviation/biblical mark
        self.assertTrue(self.processing._is_sentence_trailing_closer("\u2e63"))
        self.assertEqual([8], self.segmenter.find_sentence_splits("Hello.\u2e63 Next sentence."))
        self.assertFalse(self.processing._is_soft_break_character("\U00010d6e"))
        self.assertFalse(self.processing._is_soft_break_character("\U0001e5ff"))
        self.assertTrue(self.processing._is_soft_break_character("\U00010ed0"))


class ShortAudioCacheKeyTests(unittest.TestCase):
    processing = processing

    @classmethod
    def setUpClass(cls) -> None:
        cls.expected_option_fields = (
            "voiceId",
            "rate",
            "pitch",
            "postPitch",
            "volume",
            "outputGain",
            "artificialRate",
            "nvdaRate",
        )
        cls.options = {
            "voiceId": "vi-vn-x-multi:gft",
            "rate": 1.0,
            "pitch": 0.0,
            "postPitch": 1.0,
            "volume": 1.0,
            "outputGain": 1.70,
            "artificialRate": 1.0,
            "nvdaRate": 50,
        }

    def test_cache_key_covers_audio_and_segmentation_inputs(self) -> None:
        self.assertEqual(self.expected_option_fields, self.processing.SHORT_AUDIO_CACHE_OPTION_FIELDS)
        baseline = self.processing.short_audio_cache_key("hello", self.options)
        pause_mode_keys = {
            self.processing.short_audio_cache_key(
                "hello",
                self.options,
                pauseShorteningMode=pause_mode,
            )
            for pause_mode in (
                self.processing.PAUSE_MODE_DO_NOT_SHORTEN,
                self.processing.PAUSE_MODE_SHORTEN_END_ONLY,
                self.processing.PAUSE_MODE_SHORTEN_ALL,
            )
        }
        changed_hidden_segments = self.processing.short_audio_cache_key("hello", self.options, ["hel", "lo"])
        changed_pitch_options = dict(self.options, postPitch=1.1)
        changed_pitch = self.processing.short_audio_cache_key("hello", changed_pitch_options)

        self.assertIsNotNone(baseline)
        self.assertEqual(3, len(pause_mode_keys))
        self.assertNotEqual(baseline, changed_hidden_segments)
        self.assertNotEqual(baseline, changed_pitch)
        for option_name in self.options:
            with self.subTest(option=option_name):
                changed_options = dict(self.options)
                changed_options[option_name] = f"changed-{option_name}"
                self.assertNotEqual(
                    baseline,
                    self.processing.short_audio_cache_key("hello", changed_options),
                )

    def test_cache_key_rejects_oversized_text_or_hidden_segments(self) -> None:
        self.assertIsNone(self.processing.short_audio_cache_key("x" * 5001, self.options))
        self.assertIsNone(self.processing.short_audio_cache_key("x", self.options, ["x"] * 25))
        self.assertIsNotNone(self.processing.short_audio_cache_key("x" * 4999, self.options, ["x" * 4999]))
        self.assertIsNone(self.processing.short_audio_cache_key("x", self.options, ["x" * 5001]))

    def test_segment_cache_key_covers_boundary_context(self) -> None:
        baseline = self.processing.segment_audio_cache_key(
            "hello",
            self.options,
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            hasPreviousSegment=False,
            hasNextSegment=True,
        )
        changed_previous = self.processing.segment_audio_cache_key(
            "hello",
            self.options,
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            hasPreviousSegment=True,
            hasNextSegment=True,
        )
        changed_next = self.processing.segment_audio_cache_key(
            "hello",
            self.options,
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            hasPreviousSegment=False,
            hasNextSegment=False,
        )

        changed_trim = self.processing.segment_audio_cache_key(
            "hello",
            self.options,
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            hasPreviousSegment=False,
            hasNextSegment=True,
            trimLeadingSilence=True,
        )

        self.assertIsNotNone(baseline)
        self.assertNotEqual(baseline, changed_previous)
        self.assertNotEqual(baseline, changed_next)
        self.assertNotEqual(baseline, changed_trim)
        self.assertIsNone(
            self.processing.segment_audio_cache_key(
                "hello",
                dict(self.options, artificialRate=1.2),
                self.processing.PAUSE_MODE_SHORTEN_ALL,
                hasPreviousSegment=False,
                hasNextSegment=True,
            )
        )
        self.assertIsNone(
            self.processing.segment_audio_cache_key(
                "hello",
                dict(self.options, postPitch=1.1),
                self.processing.PAUSE_MODE_SHORTEN_ALL,
                hasPreviousSegment=False,
                hasNextSegment=True,
            )
        )
        self.assertIsNone(
            self.processing.segment_audio_cache_key(
                "",
                self.options,
                self.processing.PAUSE_MODE_SHORTEN_ALL,
                hasPreviousSegment=False,
                hasNextSegment=False,
            )
        )

    def test_complete_speech_result_requires_all_boundaries(self) -> None:
        complete = {"success": True, "done": True, "cancelled": False, "segmentEnds": 2}

        self.assertTrue(self.processing.is_complete_speech_result(complete, expectedSegmentEnds=2))
        self.assertFalse(self.processing.is_complete_speech_result(complete, expectedSegmentEnds=1))
        self.assertFalse(
            self.processing.is_complete_speech_result(
                dict(complete, cancelled=True),
                expectedSegmentEnds=2,
            )
        )
        self.assertFalse(
            self.processing.is_complete_speech_result(
                dict(complete, done=False),
                expectedSegmentEnds=2,
            )
        )
        self.assertFalse(
            self.processing.is_complete_speech_result(
                dict(complete, segmentEnds="invalid"),
                expectedSegmentEnds=2,
            )
        )
        self.assertTrue(
            self.processing.is_complete_speech_result(
                {"success": True, "done": True},
                expectedSegmentEnds=0,
            )
        )


class SingleLetterAbbreviationGuardTests(unittest.TestCase):
    """Verify the isascii() guard prevents non-Latin single-letter words from blocking splits."""

    processing = processing
    segmenter = _SEGMENTER

    def test_kannada_single_letter_before_period_splits(self) -> None:
        splits = self.segmenter.find_sentence_splits("\u0caf. \u0caf.")
        self.assertEqual(1, len(splits))

    def test_oriya_single_letter_before_period_splits(self) -> None:
        splits = self.segmenter.find_sentence_splits("\u0b5f. \u0b5f.")
        self.assertEqual(1, len(splits))

    def test_latin_single_letter_still_stays_with_period(self) -> None:
        splits = self.segmenter.find_sentence_splits("U.S.A. is big.")
        self.assertEqual(0, len(splits))


class UnicodeSentenceTerminatorTests(unittest.TestCase):
    """Ensure the public is_sentence_terminator_character covers every script."""

    processing = processing

    def test_ascii_sentence_terminals(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        for char in (".", "!", "?"):
            with self.subTest(char=char):
                self.assertTrue(is_term(char))
        for char in (",", ";", ":", "-", "("):
            with self.subTest(char=char):
                self.assertFalse(is_term(char))

    def test_cjk_fullwidth_terminals(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        # Chinese/Japanese fullwidth period, exclamation, question
        self.assertTrue(is_term(chr(0x3002)))  # 。
        self.assertTrue(is_term(chr(0xFF01)))  # ！
        self.assertTrue(is_term(chr(0xFF1F)))  # ？

    def test_arabic_sentence_terminals(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        self.assertTrue(is_term(chr(0x061E)))  # ؞
        self.assertTrue(is_term(chr(0x061F)))  # ؟
        self.assertTrue(is_term(chr(0x06D4)))  # ۔

    def test_devanagari_danda(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        self.assertTrue(is_term(chr(0x0964)))  # ।
        self.assertTrue(is_term(chr(0x0965)))  # ॥

    def test_thai_angular_punctuation(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        self.assertTrue(is_term(chr(0x0E5A)))  # ๚
        self.assertTrue(is_term(chr(0x0E5B)))  # ๛

    def test_meetei_mayek_section_marker(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        self.assertTrue(is_term(chr(0xAAF0)))  # ꫰
        self.assertTrue(is_term(chr(0xAAF1)))  # ꫱

    def test_tailored_ellipsis_is_sentence_terminal(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        self.assertTrue(is_term(chr(0x2026)))  # …

    def test_greek_question_mark(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        self.assertTrue(is_term(chr(0x037E)))  # ;

    def test_non_terminal_punctuation_is_not_sentence_terminal(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        non_terminals = (
            chr(0x060C),  # Arabic comma
            chr(0x0964 - 1),  # Just before danda
            chr(0xFF0C),  # Fullwidth comma
            chr(0x3001),  # Ideographic comma
            chr(0x0E2B),  # Thai character (not punctuation)
            chr(0x2014),  # Em dash
            chr(0x2013),  # En dash
        )
        for char in non_terminals:
            with self.subTest(char=f"U+{ord(char):04X}"):
                self.assertFalse(is_term(char))

    def test_empty_and_multichar_strings_do_not_raise_type_error(self) -> None:
        is_term = self.processing.is_sentence_terminator_character
        self.assertFalse(is_term(""))
        self.assertFalse(is_term(".."))
        self.assertFalse(is_term("abc"))
        self.assertFalse(self.processing._is_soft_break_character(""))
        self.assertFalse(self.processing._is_soft_break_character(".."))
        self.assertEqual("", self.processing._unicode_name(""))
        self.assertEqual("", self.processing._unicode_name("abc"))


class CommonAbbreviationsIntegrityTests(unittest.TestCase):
    """Verify that no hardcoded abbreviation dictionary is retained in the synth driver."""

    processing = processing

    def test_no_hardcoded_abbreviations_retained(self) -> None:
        abbrevs = self.processing.COMMON_ABBREVIATIONS
        self.assertEqual(len(abbrevs), 0)

    def test_single_letter_initials_still_bound(self) -> None:
        segmenter = self.processing.DEFAULT_TEXT_SEGMENTER
        self.assertTrue(segmenter._period_stays_with_previous_token("A. B.", 1))
        self.assertTrue(segmenter._period_stays_with_previous_token("U.S.A.", 1))

    def test_multi_letter_abbreviations_not_suppressed(self) -> None:
        segmenter = self.processing.DEFAULT_TEXT_SEGMENTER
        self.assertFalse(segmenter._period_stays_with_previous_token("Dr. Smith", 2))
        self.assertFalse(segmenter._period_stays_with_previous_token("Mr. Jones", 2))


class ForcedLatencyCutLoggingTests(unittest.TestCase):
    """Verify debug logging when forced latency cuts are triggered."""

    processing = processing
    segmenter = _SEGMENTER

    def test_forced_cut_emits_debug_log(self) -> None:
        long_text = "word " * 30  # 150 chars
        with self.assertLogs(self.processing.log, level="DEBUG") as cm:
            cut = self.segmenter._find_forced_latency_cut(long_text, 64)
            self.assertGreater(cut, 0)
            self.assertLessEqual(cut, 64 + self.processing.FORCED_SEGMENT_FORWARD_LOOKAHEAD)
        self.assertTrue(any("Forced segment cut" in msg for msg in cm.output))


class UrlAndDomainBoundaryTests(unittest.TestCase):
    """Verify URL token recognition and sentence splitting at URL/domain boundaries."""

    processing = processing
    segmenter = _SEGMENTER

    def test_looks_like_url_token(self) -> None:
        self.assertTrue(self.segmenter.looks_like_url_token("https://example.org"))
        self.assertTrue(self.segmenter.looks_like_url_token("http://example.com/path"))
        self.assertTrue(self.segmenter.looks_like_url_token("www.example.org"))
        self.assertTrue(self.segmenter.looks_like_url_token("ftp.example.org"))
        self.assertTrue(self.segmenter.looks_like_url_token("mailto:user@example.com"))
        self.assertTrue(self.segmenter.looks_like_url_token("user@example.com"))
        self.assertFalse(self.segmenter.looks_like_url_token("hello world"))
        self.assertFalse(self.segmenter.looks_like_url_token("plain"))
        self.assertFalse(self.segmenter.looks_like_url_token("U.S.A."))
        self.assertFalse(self.segmenter.looks_like_url_token("1/2"))
        self.assertFalse(self.segmenter.looks_like_url_token("2026/11/16"))

    def test_sentence_split_after_url_and_domain(self) -> None:
        cases = [
            ("Open https://example.org. Then press Enter.", 26),
            ("Öffne www.example.org. Danach fortfahren.", 23),
            ("Откройте example.org. Затем продолжите.", 22),
            ("Visitez example.net. Revenez ensuite.", 21),
            ("Truy cập example.co.uk. Sau đó trả lời.", 24),
        ]
        for text, expected_split in cases:
            with self.subTest(text=text):
                splits = self.segmenter.find_sentence_splits(text)
                self.assertEqual(splits, [expected_split])

    def test_acronyms_do_not_split_erroneously(self) -> None:
        self.assertEqual(self.segmenter.find_sentence_splits("I visited the U.S.A. last year."), [])
        self.assertEqual(self.segmenter.find_sentence_splits("He has a B.Sc. degree in math."), [])
        self.assertEqual(self.segmenter.find_sentence_splits("For e.g. this example."), [])

    def test_sentence_trailing_closers_do_not_consume_hyphen_or_opening_low_quotes(self) -> None:
        for ch in ("-", "\u201a", "\u201e", "(", "[", "{"):
            with self.subTest(ch=ch):
                self.assertFalse(self.processing._is_sentence_trailing_closer(ch))
        for ch in ('"', "'", ")", "]", "}", "»", "›", "\u2019", "\u201d", "”", "』", "】"):
            with self.subTest(ch=ch):
                self.assertTrue(self.processing._is_sentence_trailing_closer(ch))
        self.assertEqual(self.segmenter.find_sentence_splits("Hello. „Guten Tag.“ Weiter geht es."), [7, 20])
        self.assertEqual(self.segmenter.find_sentence_splits("Hello.-World"), [])

    def test_merged_short_sentences_prefer_sentence_terminator_in_soft_phrase_cut(self) -> None:
        first_sentence = (
            "This first sentence has just over one hundred characters so it merges with the following sentence here."
        )
        second_sentence = (
            "The second sentence continues for a much longer distance without any early comma until after two "
            "hundred characters in total, then finishes."
        )
        text = f"{first_sentence} {second_sentence}"
        self.assertEqual(len(first_sentence), self.segmenter._find_soft_phrase_cut(text, False))
        segments = self.segmenter.split_text_for_latency(text)
        self.assertGreaterEqual(len(segments), 2)
        self.assertEqual(first_sentence, segments[0])

    def test_needs_index_boundary_space(self) -> None:
        self.assertTrue(self.segmenter.needs_index_boundary_space("e", "S"))
        self.assertTrue(self.segmenter.needs_index_boundary_space(".", "S"))
        self.assertTrue(self.segmenter.needs_index_boundary_space(".", '"'))
        self.assertFalse(self.segmenter.needs_index_boundary_space(" ", "S"))
        self.assertFalse(self.segmenter.needs_index_boundary_space("e", " "))
        self.assertFalse(self.segmenter.needs_index_boundary_space("好", "世"))
        self.assertFalse(self.segmenter.needs_index_boundary_space("。", "世"))

    def test_ends_with_pause_punctuation(self) -> None:
        for punctuated in (
            "Hello world.",
            "Are you sure?",
            "Watch out!",
            "First, ",
            "Item 1:",
            "Clause one;",
            "Wait —",
            "Range –",
            "Trailing-",
            "Downloads (5)",
            "Opening (",
            "Hello. \ufe0f",
            "Downloads (5) \ufe0f",
            'He said "Hello."',
            "(Finished.)",
            "こんにちは。",
            "مرحبا،",
            "ሰላም፣",
        ):
            with self.subTest(punctuated=punctuated):
                self.assertTrue(self.segmenter.ends_with_pause_punctuation(punctuated))

        for unpunctuated in (
            "",
            "   ",
            "OK button",
            "Hello world",
            "a",
            "123",
            'He said "Hello"',
            "word-part",
            "https://example.com/path",
        ):
            with self.subTest(unpunctuated=unpunctuated):
                self.assertFalse(self.segmenter.ends_with_pause_punctuation(unpunctuated))

    def test_effective_chrome_rate_and_keep_silence_ms_for_rate(self) -> None:
        effective_rate = self.processing.effective_chrome_rate
        keep_ms = self.processing.keep_silence_ms_for_rate
        end_only = self.processing.PAUSE_MODE_SHORTEN_END_ONLY
        shorten_all = self.processing.PAUSE_MODE_SHORTEN_ALL

        # When artificialRate is 1.0 (default), engine rate is preserved instead of ignored
        self.assertAlmostEqual(0.5, effective_rate({"rate": 0.5, "artificialRate": 1.0}))
        self.assertAlmostEqual(2.0, effective_rate({"rate": 2.0, "artificialRate": 1.0}))
        # When both engine rate and artificialRate (>1.0) are active, they multiply
        self.assertAlmostEqual(4.5, effective_rate({"rate": 3.0, "artificialRate": 1.5}))

        # Mode "1" (shorten end only) is consistently 10ms longer than Mode "2" (shorten all)
        for rate_val in (0.5, 1.0, 1.175, 2.0, 3.5, 6.0):
            ms_end_only = keep_ms(end_only, rate_val)
            ms_shorten_all = keep_ms(shorten_all, rate_val)
            self.assertGreaterEqual(ms_end_only, 15)
            self.assertLessEqual(ms_end_only, 32)
            self.assertGreaterEqual(ms_shorten_all, 5)
            self.assertLessEqual(ms_shorten_all, 22)
            self.assertEqual(ms_end_only - ms_shorten_all, 10)

    def test_min_pause_trigger_ms_for_rate_and_noise_floor_helpers(self) -> None:
        trigger_ms = self.processing.min_pause_trigger_ms_for_rate
        noise_floor = self.processing.pause_silence_noise_floor

        self.assertEqual(45, trigger_ms(0.5))
        self.assertEqual(45, trigger_ms(1.0))
        self.assertEqual(32, trigger_ms(1.5))
        self.assertEqual(18, trigger_ms(3.0))
        self.assertEqual(45, trigger_ms(float("nan")))

        self.assertEqual(82, noise_floor("vi-vn-x-multi", {"outputGain": 1.70}))
        self.assertEqual(162, noise_floor("vi-vn-x-multi-seanet", {"outputGain": 1.70}))
        self.assertEqual(24, noise_floor("en-us-x-multi", {"outputGain": 0.5}))
        self.assertEqual(48, noise_floor("en-us-x-multi", {"outputGain": 0.0}))
        self.assertEqual(12, noise_floor("en-us-x-multi", {"outputGain": 0.1}))
        self.assertEqual(200, noise_floor("en-us-x-multi-seanet", {"outputGain": 5.0}))

    def test_variation_selector_on_punctuation_not_split_or_orphaned(self) -> None:
        # Unicode sentence terminators & soft breaks followed by U+FE0F stay attached and never orphan marks.
        second = "And the next sentence keeps adding many descriptive words so that both sentences stay separated."
        for first in (
            "This opening sentence keeps adding descriptive words until it clearly reaches enough length right here\u203c\ufe0f",
            "This opening sentence keeps adding descriptive words until it clearly reaches enough length right here!\ufe0f",
        ):
            combined = f"{first} {second}"
            self.assertEqual([len(first) + 1], self.segmenter.find_sentence_splits(combined))
            parts = self.segmenter.split_text_for_latency(combined)
            self.assertEqual([first, second], parts)
            self.assertTrue(self.segmenter.should_pause_after_segment(first))
            self.assertTrue(self.segmenter.ends_with_pause_punctuation(first))

        long_comma = ("word " * 20) + "pause,\ufe0f " + ("more words " * 15)
        soft_parts = self.segmenter.split_text_for_latency(long_comma)
        self.assertEqual(2, len(soft_parts))
        self.assertTrue(soft_parts[0].endswith(",\ufe0f"))
        self.assertFalse(soft_parts[1].startswith("\ufe0f"))
        self.assertTrue(self.segmenter.ends_with_pause_punctuation(soft_parts[0]))

    def test_silence_shortener_hold_cap_and_segmentation_edge_guards(self) -> None:
        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_END_ONLY,
            8000,
        )
        # 70 seconds of silence (16,000 bytes/s -> 1,120,000 bytes) must be capped at 60s.
        silence_chunk = b"\x00\x00" * 8000  # 1s
        for _ in range(70):
            shortener.feed(silence_chunk)
        self.assertLessEqual(len(shortener._heldSilence), shortener._maxHoldBytes)
        self.assertEqual(960000, shortener._maxHoldBytes)

        self.assertTrue(self.segmenter._needs_spoken_segment_space(",", "b"))
        self.assertTrue(self.segmenter._needs_spoken_segment_space(";", "b"))
        self.assertTrue(self.segmenter._needs_spoken_segment_space(":", "b"))
        self.assertTrue(self.segmenter._needs_spoken_segment_space(".", "S"))
        self.assertTrue(self.segmenter._needs_spoken_segment_space("!", "2"))
        self.assertTrue(self.segmenter._needs_spoken_segment_space("?", '"'))
        self.assertFalse(self.segmenter._needs_spoken_segment_space(",", "5"))
        self.assertFalse(self.segmenter._needs_spoken_segment_space("1", ","))
        self.assertEqual(
            ["First sentence. ", "Second sentence."],
            self.segmenter.spoken_bridge_segments(["First sentence.", "Second sentence."]),
        )
        self.assertEqual(
            ['He said "Hello." ', "Second."],
            self.segmenter.spoken_bridge_segments(['He said "Hello."', "Second."]),
        )
        self.assertEqual(
            ["Right here!\ufe0f ", "And next."],
            self.segmenter.spoken_bridge_segments(["Right here!\ufe0f", "And next."]),
        )
        self.assertEqual(
            ["こんにちは。", "世界"],
            self.segmenter.spoken_bridge_segments(["こんにちは。", "世界"]),
        )
        self.assertEqual(
            ["https://example.com/", "path"],
            self.segmenter.spoken_bridge_segments(["https://example.com/", "path"]),
        )
        self.assertEqual(4, self.segmenter._find_whitespace_cut("abc def", 0, 10, 0))
        self.assertIsNone(self.segmenter._find_whitespace_cut("abcd ", 0, 3, 0))

        uri_text = "Contact " + ("mailto:user@example.com " * 5) + "immediately."
        uri_segments = list(self.segmenter.iter_text_segments_for_latency(uri_text, True))
        self.assertTrue(all(not seg.endswith("mailto:") for seg in uri_segments))

        self.assertEqual([4], self.segmenter.find_sentence_splits("第一句。“第二句”"))
        self.assertFalse(self.processing._is_dash_like_character("\u05be"))
        self.assertTrue(self.segmenter.ends_with_pause_punctuation("（测试。）"))
        self.assertEqual(1.0, self.processing.effective_chrome_rate({"rate": float("nan")}))
        self.assertEqual(
            1.0,
            self.processing.effective_chrome_rate({"rate": 1.0, "artificialRate": float("inf")}),
        )


class InterpolateByteOffsetTests(unittest.TestCase):
    processing = processing

    def test_falls_back_to_linear_proportion_and_aligns_pcm_samples_without_checkpoints(self) -> None:
        self.assertEqual(0, self.processing.interpolate_byte_offset(0, 10, 100))
        self.assertEqual(50, self.processing.interpolate_byte_offset(5, 10, 100))
        # Odd byte projections must be floored down to an even 16-bit PCM sample boundary.
        self.assertEqual(32, self.processing.interpolate_byte_offset(1, 3, 100))

    def test_clamps_bounds_and_handles_empty_totals(self) -> None:
        self.assertEqual(0, self.processing.interpolate_byte_offset(5, 0, 100))
        self.assertEqual(0, self.processing.interpolate_byte_offset(5, 10, 0))
        self.assertEqual(0, self.processing.interpolate_byte_offset(-4, 10, 101))
        self.assertEqual(100, self.processing.interpolate_byte_offset(99, 10, 101))

    def test_uses_checkpoints_for_exact_hits_piecewise_interpolation_and_tail_span(self) -> None:
        checkpoints = [(0, 40), (4, 120), (10, 360)]
        self.assertEqual(0, self.processing.interpolate_byte_offset(0, 20, 1000, checkpoints))
        self.assertEqual(60, self.processing.interpolate_byte_offset(1, 20, 1000, checkpoints))
        self.assertEqual(120, self.processing.interpolate_byte_offset(4, 20, 1000, checkpoints))
        self.assertEqual(240, self.processing.interpolate_byte_offset(7, 20, 1000, checkpoints))
        self.assertEqual(680, self.processing.interpolate_byte_offset(15, 20, 1000, checkpoints))

    def test_normalizes_out_of_order_and_duplicate_checkpoints_safely(self) -> None:
        checkpoints = [(6, 201), (4, 100), (6, 260), (25, 1500)]
        self.assertEqual(200, self.processing.interpolate_byte_offset(6, 20, 1001, checkpoints))
        self.assertEqual(1000, self.processing.interpolate_byte_offset(20, 20, 1001, checkpoints))

    def test_shorten_all_pauses_preserves_full_leading_silence_when_shorten_leading_disabled(self) -> None:
        """PcmSilenceShortener._hold_silence must not truncate leading silence when shortenLeadingSilence=False."""
        shortener = self.processing.PcmSilenceShortener(
            sampleRate=24000,
            keepSilenceMs=10,
            minPauseTriggerMs=20,
            shortenAllPauses=True,
            punctuationGuided=False,
            trimLeadingSilence=False,
            shortenLeadingSilence=False,
        )
        leading_silence = _pcm(*([0] * (24 * 120)))
        audible = _pcm(*([4000] * (24 * 40)))
        out1 = shortener.feed(leading_silence)
        out2 = shortener.feed(audible)
        out3 = shortener.finish()
        combined = out1 + out2 + out3
        # Full 120ms leading silence + 40ms audible must be preserved intact.
        self.assertEqual(len(leading_silence) + len(audible), len(combined))

    def test_punctuation_guided_word_span_continuation_and_tolerance(self) -> None:
        """Verify word-only punctuation windows, closer continuations, and +-5ms jitter tolerance."""
        # At 1000 Hz (1 sample = 1 ms):
        # [0..10) word1, [10..110) 100ms non-punct closure, [110..120) word2 part A,
        # [120..145) 25ms intra-word stop (<45ms), [145..155) word2 part B,
        # [155..355) 200ms comma pause, [355..365) word3, [365..465) trailing silence.
        pcm = _pcm(
            *([1200] * 10),
            *([0] * 100),
            *([1300] * 10),
            *([0] * 25),
            *([1300] * 10),
            *([0] * 200),
            *([1400] * 10),
            *([0] * 100),
        )
        shortener = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=45,
            punctuationGuided=True,
        )
        shortener.note_timepoint(0, isPausePunctuation=False)
        shortener.note_timepoint(110, isPausePunctuation=False)
        shortener.note_punctuation_window(110, 355, requireMinTrigger=True)
        out = _samples(shortener.feed(pcm) + shortener.finish())
        expected = (
            *([1200] * 10),
            *([0] * 100),  # preceding non-punctuation closure preserved
            *([1300] * 10),
            *([0] * 25),  # short intra-word stop (<45ms) preserved
            *([1300] * 10),
            *([0] * 10),  # 200ms comma pause shortened to 10ms
            *([1400] * 10),
            *([0] * 10),  # trailing silence shortened to 10ms
        )
        self.assertEqual(expected, out)

        # Whitespace/closer continuation mark must not close an open punctuation pause.
        pcm_cont = _pcm(*([1200] * 10), *([0] * 150), *([1400] * 10), *([0] * 80))
        s_cont = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=45,
            punctuationGuided=True,
        )
        s_cont.note_timepoint(0, isPausePunctuation=False)
        s_cont.note_timepoint(10, isPausePunctuation=True)
        s_cont.note_timepoint(12, isPausePunctuation=False, isContinuation=True)  # trailing space/quote
        s_cont.note_timepoint(160, isPausePunctuation=False)
        self.assertEqual(
            (*([1200] * 10), *([0] * 10), *([1400] * 10), *([0] * 10)),
            _samples(s_cont.feed(pcm_cont) + s_cont.finish()),
        )

        # +-5ms jitter tolerance boundary: +4ms past window end still shortens, +6ms is preserved.
        pcm_tol = _pcm(*([1200] * 124), *([0] * 80), *([1400] * 10))
        s_inside = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=45,
            punctuationGuided=True,
        )
        s_inside.note_punctuation_window(100, 120, requireMinTrigger=False)
        self.assertEqual(
            (*([1200] * 124), *([0] * 10), *([1400] * 10)),
            _samples(s_inside.feed(pcm_tol) + s_inside.finish()),
        )

        pcm_outside = _pcm(*([1200] * 126), *([0] * 80), *([1400] * 10))
        s_outside = self.processing.create_pcm_silence_shortener(
            self.processing.PAUSE_MODE_SHORTEN_ALL,
            1000,
            keepSilenceMs=10,
            minPauseTriggerMs=45,
            punctuationGuided=True,
        )
        s_outside.note_punctuation_window(100, 120, requireMinTrigger=False)
        self.assertEqual(
            (*([1200] * 126), *([0] * 80), *([1400] * 10)),
            _samples(s_outside.feed(pcm_outside) + s_outside.finish()),
        )

    def test_quoted_paren_ending_and_leading_paren_internal_punctuation(self) -> None:
        seg = self.processing.DEFAULT_TEXT_SEGMENTER
        self.assertTrue(seg.ends_with_pause_punctuation('He said "Downloads (5)"'))
        self.assertTrue(seg.ends_with_pause_punctuation("Downloads (5)"))
        self.assertFalse(self.processing.text_has_internal_pause_punctuation("(hello)"))
        self.assertFalse(self.processing.text_has_internal_pause_punctuation('"(hello)"'))
        self.assertTrue(self.processing.text_has_internal_pause_punctuation("(a, b)"))
        self.assertTrue(self.processing.text_has_internal_pause_punctuation("Downloads (5)"))

    def test_cache_keys_distinguish_mode1_keep_lead_from_shorten_lead(self) -> None:
        opts = {"voiceId": "en1", "rate": 1.0, "artificialRate": 1.0, "pitch": 1.0, "postPitch": 1.0, "volume": 1.0}
        mode1 = self.processing.PAUSE_MODE_SHORTEN_END_ONLY
        default_key = self.processing.short_audio_cache_key("Hello", opts, None, mode1)
        keep_lead_key = self.processing.short_audio_cache_key("Hello", opts, None, mode1, shortenLeadingSilence=False)
        self.assertNotEqual(default_key, keep_lead_key)

        seg_default = self.processing.segment_audio_cache_key(
            "Hello", opts, mode1, hasPreviousSegment=False, hasNextSegment=True
        )
        seg_keep_lead = self.processing.segment_audio_cache_key(
            "Hello", opts, mode1, hasPreviousSegment=False, hasNextSegment=True, shortenLeadingSilence=False
        )
        self.assertNotEqual(seg_default, seg_keep_lead)


if __name__ == "__main__":
    unittest.main()
