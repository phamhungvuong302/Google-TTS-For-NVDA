"""Pure-Python text segmentation and PCM processing helpers.

This module deliberately has no NVDA imports so its behavior can be exercised by
the regular Python test suite. Runtime-specific orchestration remains in the
synth driver.
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterator, Sequence
from functools import lru_cache
from typing import Any

from .audio_math import uses_protected_engine_rate
from .language_profiles import (
    in_codepoint_ranges as _in_codepoint_ranges,
)
from .language_profiles import (
    is_closing_punctuation_codepoint as _is_closing_punctuation_codepoint,
)
from .language_profiles import (
    is_combining_mark as _is_combining_mark,
)
from .language_profiles import (
    is_letter_codepoint as _is_letter_codepoint,
)
from .language_profiles import (
    is_number_codepoint as _is_number_codepoint,
)
from .language_profiles import (
    is_wrapper_punctuation_codepoint as _is_wrapper_punctuation_codepoint,
)
from .language_profiles import (
    lookup_codepoint_range as _lookup_codepoint_range,
)
from .language_profiles import (
    punctuation_subcategory_codepoint as _punctuation_subcategory_codepoint,
)
from .language_utils import get_nvda_logger
from .unicode_data import (
    GRAPHEME_EXTEND_EXTRA_RANGES,
    NO_SPACE_SCRIPT_RANGES,
    NORMALIZATION_TABLE,
    REGIONAL_INDICATOR_RANGES,
    SCRIPT_RANGES,
    SENTENCE_TERMINAL_CODEPOINTS,
)

log = get_nvda_logger()

PAUSE_MODE_DO_NOT_SHORTEN = "0"
PAUSE_MODE_SHORTEN_END_ONLY = "1"
PAUSE_MODE_SHORTEN_ALL = "2"
SHORTENED_SILENCE_KEEP_MS = 20
SHORTENED_ALL_PAUSES_KEEP_MS = 10
MIN_PAUSE_SILENCE_THRESHOLD = 12
SILENCE_SAMPLE_THRESHOLD = 48
SEANET_RAW_SILENCE_THRESHOLD = 95
MAX_PAUSE_SILENCE_THRESHOLD = 200
TAIL_GLITCH_MAX_MS = 10
TAIL_GLITCH_MIN_SILENCE_MS = 40
TAIL_GLITCH_CEILING_CAP = 384
PCM_BYTES_PER_SAMPLE = 2
LIVE_MULTI_SEGMENT_LEAD_MS = 80
SHORT_CACHE_MAX_CHARS = 5000
SHORT_CACHE_MAX_HIDDEN_SEGMENTS = 24
SHORT_AUDIO_CACHE_OPTION_FIELDS = (
    "voiceId",
    "rate",
    "pitch",
    "postPitch",
    "volume",
    "outputGain",
    "artificialRate",
    "nvdaRate",
)

FAST_FIRST_SEGMENT_MIN_CHARS = 30
REGULAR_SEGMENT_MIN_CHARS = 110
FAST_FIRST_SEGMENT_MAX_CHARS = 64
FAST_FIRST_SEGMENT_TRIGGER_CHARS = 120
REGULAR_SEGMENT_MAX_CHARS = 200
SEAMLESS_UTTERANCE_MAX_CHARS = 900
FAST_SOFT_PHRASE_SEGMENT_MIN_CHARS = 30
FAST_SOFT_PHRASE_SEGMENT_MAX_CHARS = 120
FAST_SOFT_PHRASE_SEGMENT_LOOKAHEAD = 40
SOFT_PHRASE_SEGMENT_MIN_CHARS = 100
SOFT_PHRASE_SEGMENT_MAX_CHARS = 200
SOFT_PHRASE_SEGMENT_LOOKAHEAD = 55
URL_TOKEN_SEGMENT_MAX_CHARS = 200
FORCED_SEGMENT_MIN_CHARS = 32
FORCED_SEGMENT_FORWARD_LOOKAHEAD = 24
FORCED_SEGMENT_HARD_MAX_CHARS = 320
NO_SPACE_SCRIPT_SIGNAL_MIN_CHARS = 12
NO_SPACE_SCRIPT_SIGNAL_MIN_RATIO = 0.55
NO_SPACE_SCRIPT_COMBINING_LOOKAHEAD = 8
MIN_ORPHAN_SPACE_CHARS = 24
MIN_ORPHAN_NO_SPACE_CHARS = 16
FAST_FIRST_PUNCTUATION_FREE_TRIGGER_CHARS = 135
FAST_FIRST_PUNCTUATION_FREE_NO_SPACE_TRIGGER_CHARS = 110
FAST_FIRST_PREFERRED_SOFT_CHARS = 55
FAST_FIRST_PREFERRED_WHITESPACE_CHARS = 68

SOFT_BREAK_CHARS = (
    ",;:\uff0c\u3001\uff1b\uff1a\u2014\u2013\u2015\u2e3a\u2e3b"
    "\u0387"
    "\u055d\u05c0\u05c3"
    "\u060c\u061b"
    "\u0f0b\u0f0c\u0f0d\u0f0e"
    "\u104a\u10fb"
    "\u1361\u1363\u1364\u1365\u1366"
    "\u17d6\u17d8"
    "\ua9c7\ua9c8\ua9c9"
    "\ufe10\ufe11\ufe13\ufe14\ufe50\ufe51\ufe54\ufe55\uff64"
)
ASCII_SENTENCE_TERMINATORS = ".!?"
SENTENCE_TRAILING_CLOSERS = "'\"”’‘‛“‟)]}»«›‹」』）》〉〕〗〙〛】〞〟｣｠⦆\ufd3f\uff3d\uff5d"
_AMBIGUOUS_OPENING_QUOTES = frozenset("‘‛“‟«‹")
# UCD Sentence_Terminal deliberately excludes some locale-specific or ambiguous
# sentence endings. Keep only supported-language/common tailoring here.
TAILORED_SENTENCE_TERMINATORS = set("\u037e\u0df4\u0e5a\u0e5b\u2026\u22ef")
UNICODE_SOFT_BREAK_NAME_PARTS = (
    "COMMA",
    "SEMICOLON",
    "COLON",
    "PHRASE",
    "CLAUSE",
    "PADA LINGSA",
    "PUNCTUATION CHEIKHAN",
    "PUNCTUATION BINDU",
)
UNICODE_INITIAL_PUNCTUATION_NAME_PARTS = (
    "INVERTED QUESTION MARK",
    "INVERTED EXCLAMATION MARK",
    "INITIAL QUESTION MARK",
    "INITIAL EXCLAMATION MARK",
)
NON_BREAKING_SOFT_PUNCTUATION = set(
    "'\"`´’ʼʻʹʺ_-#@&/\\*%"
    "\u00a7\u00b7\u05be\u05f3\u05f4"
    "\u0609\u060a\u060d\u066a\u066b\u066c"
    "\u104c\u104d\u104e\u104f"
    "\u2010\u2011\u2020\u2021\u2027\u2030\u2031\u2032\u2033\u2034"
    "\u30fb\ufe5f\ufe60\ufe61\ufe63\ufe68\ufe6a\ufe6b"
    "\uff02\uff03\uff05\uff06\uff07\uff0a\uff0d\uff0f\uff20\uff3c\uff3f\uff65"
    "\U00010d6e\U0001e5ff"
)
NON_BREAKING_SOFT_PUNCTUATION_NAME_PARTS = (
    "APOSTROPHE",
    "QUOTATION MARK",
    "QUOTE",
    "HYPHEN",
    "SOLIDUS",
    "SLASH",
    "MIDDLE DOT",
    "ABBREVIATION",
    "MAQAF",
)
NO_SPACE_SCRIPT_PROFILES = (
    (
        (
            *NO_SPACE_SCRIPT_RANGES.get("Bopomofo", ()),
            *SCRIPT_RANGES.get("Han", ()),
        ),
        80,
    ),
    (
        (
            *SCRIPT_RANGES.get("Hiragana", ()),
            *SCRIPT_RANGES.get("Katakana", ()),
        ),
        80,
    ),
    (SCRIPT_RANGES.get("Thai", ()), 70),
    (SCRIPT_RANGES.get("Khmer", ()), 70),
    *((ranges, 70) for script, ranges in NO_SPACE_SCRIPT_RANGES.items() if script != "Bopomofo"),
)
_FLATTENED_NO_SPACE_RANGES: tuple[tuple[int, int, int], ...] = tuple(
    sorted(
        ((start, end, limit) for ranges, limit in NO_SPACE_SCRIPT_PROFILES for start, end in ranges),
        key=lambda item: item[0],
    )
)
_FLATTENED_NO_SPACE_STARTS: tuple[int, ...] = tuple(start for start, _end, _limit in _FLATTENED_NO_SPACE_RANGES)
_GRAPHEME_EXTEND_EXTRA_STARTS: tuple[int, ...] = tuple(start for start, _ in GRAPHEME_EXTEND_EXTRA_RANGES)
_REGIONAL_INDICATOR_STARTS: tuple[int, ...] = tuple(start for start, _ in REGIONAL_INDICATOR_RANGES)


def _find_no_space_range(codepoint: int) -> tuple[int, int, int] | None:
    entry = _lookup_codepoint_range(codepoint, _FLATTENED_NO_SPACE_STARTS, _FLATTENED_NO_SPACE_RANGES)
    return entry if isinstance(entry, tuple) else None


def _is_word_character(character: str) -> bool:
    if not character:
        return False
    cp = ord(character)
    return _is_letter_codepoint(cp) or _is_number_codepoint(cp) or _is_combining_mark(cp)


COMMON_ABBREVIATIONS: frozenset[str] = frozenset()

# Precomputed translation table for single-pass string sanitization.
# Inherits whitespace normalization directly from the Unicode
# NORMALIZATION_TABLE, mapping all non-standard Unicode whitespace variants and
# BMP Private Use Area (Co) codepoints to standard ASCII spaces while
# preserving 1:1 character index alignments.
_SPEECH_SANITIZE_TABLE: dict[int, str] = {
    cp: " " for cp, replacement in NORMALIZATION_TABLE.items() if replacement in (" ", "\n")
}
for _surrogate_codepoint in range(0xD800, 0xE000):
    _SPEECH_SANITIZE_TABLE[_surrogate_codepoint] = " "
for _pua_codepoint in range(0xE000, 0xF900):
    _SPEECH_SANITIZE_TABLE[_pua_codepoint] = " "

_URL_SCHEMES = frozenset(
    {
        "http",
        "https",
        "ftp",
        "ftps",
        "mailto",
        "tel",
        "sms",
        "urn",
        "data",
        "about",
        "blob",
        "file",
        "news",
        "cid",
        "mid",
        "geo",
        "magnet",
        "ws",
        "wss",
    }
)


def pcm_bytes_for_milliseconds(milliseconds: int, sampleRate: int, bytesPerSample: int = PCM_BYTES_PER_SAMPLE) -> int:
    frames = max(0, int(sampleRate * milliseconds / 1000))
    return frames * bytesPerSample


def align_pcm_bytes(byteCount: int, bytesPerSample: int = PCM_BYTES_PER_SAMPLE) -> int:
    return max(0, int(byteCount) - (int(byteCount) % bytesPerSample))


def interpolate_byte_offset(
    charOffset: int,
    totalCharacters: int,
    totalBytes: int,
    checkpoints: Sequence[tuple[int, int]] | None = None,
    *,
    bytesPerSample: int = PCM_BYTES_PER_SAMPLE,
) -> int:
    """Map a character offset to an aligned PCM byte offset using word checkpoints when available."""
    if totalBytes <= 0 or totalCharacters <= 0:
        return 0
    clampedChar = max(0, min(totalCharacters, int(charOffset)))
    if clampedChar <= 0:
        return 0
    if clampedChar >= totalCharacters:
        return align_pcm_bytes(totalBytes, bytesPerSample)
    if checkpoints:
        prevChar = 0
        prevByte = 0
        for rawChar, rawByte in checkpoints:
            cpChar = max(prevChar, min(totalCharacters, int(rawChar)))
            cpByte = max(prevByte, min(totalBytes, align_pcm_bytes(int(rawByte), bytesPerSample)))
            if cpChar >= clampedChar:
                spanChars = cpChar - prevChar
                if spanChars <= 0:
                    return cpByte
                ratio = (clampedChar - prevChar) / spanChars
                mappedByte = prevByte + int(ratio * (cpByte - prevByte))
                return max(0, min(totalBytes, align_pcm_bytes(mappedByte, bytesPerSample)))
            prevChar = cpChar
            prevByte = cpByte
        spanChars = totalCharacters - prevChar
        if spanChars <= 0:
            return align_pcm_bytes(prevByte, bytesPerSample)
        ratio = (clampedChar - prevChar) / spanChars
        mappedByte = prevByte + int(ratio * (totalBytes - prevByte))
        return max(0, min(totalBytes, align_pcm_bytes(mappedByte, bytesPerSample)))
    mappedByte = int((clampedChar / max(1, totalCharacters)) * totalBytes)
    return max(0, min(totalBytes, align_pcm_bytes(mappedByte, bytesPerSample)))


def pcm_has_audible_sample(
    pcm: bytes,
    *,
    noiseFloor: int = SILENCE_SAMPLE_THRESHOLD,
    bytesPerSample: int = PCM_BYTES_PER_SAMPLE,
) -> bool:
    if bytesPerSample != 2:
        raise ValueError("Only signed 16-bit PCM is supported")
    pcmLength = align_pcm_bytes(len(pcm), bytesPerSample)
    if pcmLength <= 0:
        return False
    samples = memoryview(pcm)[:pcmLength].cast("h")
    return min(samples) < -noiseFloor or max(samples) > noiseFloor


class PcmSilenceShortener:
    """Shorten final, punctuation-aligned, or all silent PCM runs using block-level processing."""

    def __init__(
        self,
        *,
        sampleRate: int,
        shortenAllPauses: bool,
        keepSilenceMs: int = SHORTENED_SILENCE_KEEP_MS,
        noiseFloor: int = SILENCE_SAMPLE_THRESHOLD,
        bytesPerSample: int = PCM_BYTES_PER_SAMPLE,
        minPauseTriggerMs: int = 0,
        trimLeadingSilence: bool = False,
        shortenLeadingSilence: bool | None = None,
        punctuationGuided: bool = False,
        tailGlitchMaxMs: int = TAIL_GLITCH_MAX_MS,
        tailGlitchMinSilenceMs: int = TAIL_GLITCH_MIN_SILENCE_MS,
        tailGlitchCeiling: int | None = None,
    ) -> None:
        if bytesPerSample != 2:
            raise ValueError("Only signed 16-bit PCM is supported")
        self._shortenAllPauses = bool(shortenAllPauses)
        self._shortenLeadingSilence = (
            bool(shortenAllPauses) if shortenLeadingSilence is None else bool(shortenLeadingSilence)
        )
        self._punctuationGuided = bool(punctuationGuided)
        self._noiseFloor = max(0, int(noiseFloor))
        self._bytesPerSample = bytesPerSample
        self._heldSilence = bytearray()
        self._heldRawLength = 0
        self._heldStartSample = 0
        self._processedSampleCursor = 0
        self._partialSample = bytearray()
        self._pendingBlock = bytearray()
        self._pendingTail = bytearray()
        self._pendingTailStartSample = 0
        self._sawAudible = False
        self._trimLeadingSilence = bool(trimLeadingSilence)
        self._hasTimepoints = False
        self._openPunctuationStart: int | None = None
        self._punctuationWindows: list[tuple[int, int, bool]] = []
        self._windowToleranceSamples = (max(0, int(sampleRate)) * 5) // 1000
        self._keepSilenceBytes = pcm_bytes_for_milliseconds(keepSilenceMs, sampleRate, bytesPerSample)
        self._minTriggerBytes = pcm_bytes_for_milliseconds(max(0, int(minPauseTriggerMs)), sampleRate, bytesPerSample)
        self._maxHoldBytes = max(
            self._keepSilenceBytes,
            pcm_bytes_for_milliseconds(60000, sampleRate, bytesPerSample),
        )
        self._blockSizeSamples = max(1, sampleRate // 200)  # 5ms blocks
        self._blockSizeBytes = self._blockSizeSamples * bytesPerSample
        self._tailGlitchMaxBytes = pcm_bytes_for_milliseconds(max(0, int(tailGlitchMaxMs)), sampleRate, bytesPerSample)
        self._tailGlitchMinSilenceBytes = pcm_bytes_for_milliseconds(
            max(0, int(tailGlitchMinSilenceMs)),
            sampleRate,
            bytesPerSample,
        )
        if tailGlitchCeiling is None:
            defaultCeiling = max(self._noiseFloor * 2, self._noiseFloor + 64)
            self._tailGlitchCeiling = max(self._noiseFloor, min(TAIL_GLITCH_CEILING_CAP, defaultCeiling))
        else:
            self._tailGlitchCeiling = max(self._noiseFloor, int(tailGlitchCeiling))

    def set_shorten_internal_pauses(self, enabled: bool) -> None:
        """Enable or disable mid-utterance pause shortening for the next segment."""
        self._shortenAllPauses = bool(enabled)

    @property
    def has_open_punctuation_window(self) -> bool:
        return self._openPunctuationStart is not None

    def note_timepoint(
        self,
        sampleOffset: int,
        *,
        isPausePunctuation: bool,
        isContinuation: bool = False,
    ) -> None:
        """Record a WASM token timepoint to distinguish punctuation pauses from stop closures."""
        sample = max(0, int(sampleOffset))
        self._hasTimepoints = True
        if isPausePunctuation:
            if self._openPunctuationStart is None:
                self._openPunctuationStart = sample
            return
        if isContinuation:
            return
        if self._openPunctuationStart is not None:
            start = self._openPunctuationStart
            self._punctuationWindows.append((start, max(start, sample), False))
            self._openPunctuationStart = None

    def note_punctuation_window(
        self,
        startSample: int,
        endSample: int,
        *,
        requireMinTrigger: bool = False,
    ) -> None:
        """Record a sample window covering pause punctuation between word timepoints."""
        start = max(0, int(startSample))
        end = max(start, int(endSample))
        self._hasTimepoints = True
        self._punctuationWindows.append((start, end, bool(requireMinTrigger)))

    def _matches_punctuation_window(self, runStart: int, runEnd: int, heldRawLength: int = 0) -> bool:
        tol = self._windowToleranceSamples
        if self._punctuationWindows:
            pruneIndex = 0
            while (
                pruneIndex < len(self._punctuationWindows) and self._punctuationWindows[pruneIndex][1] + tol < runStart
            ):
                pruneIndex += 1
            if pruneIndex:
                del self._punctuationWindows[:pruneIndex]
            midpoint = (runStart + runEnd) // 2
            for winStart, winEnd, requireMinTrigger in self._punctuationWindows:
                if winStart - tol > runEnd:
                    break
                if requireMinTrigger:
                    if (
                        heldRawLength >= self._minTriggerBytes
                        and runStart >= winStart - tol
                        and runEnd > winStart
                        and runStart < winEnd + tol
                        and winStart <= midpoint <= winEnd
                    ):
                        return True
                elif winEnd + tol >= runStart:
                    return True
        return self._openPunctuationStart is not None and self._openPunctuationStart - tol <= runEnd

    @staticmethod
    def _find_first_audible(samples: memoryview, floor: int) -> int:
        negFloor = -floor
        for index, sample in enumerate(samples):
            if sample < negFloor or sample > floor:
                return index
        return len(samples)

    @staticmethod
    def _find_last_audible(samples: memoryview, floor: int) -> int:
        negFloor = -floor
        for index in range(len(samples) - 1, -1, -1):
            sample = samples[index]
            if sample < negFloor or sample > floor:
                return index
        return -1

    def _release_held_silence(self, *, final: bool) -> bytes:
        if not self._heldSilence:
            self._heldRawLength = 0
            return b""
        if self._trimLeadingSilence and not self._sawAudible:
            self._heldSilence.clear()
            self._heldRawLength = 0
            return b""
        if final:
            shouldShorten = True
        elif not self._sawAudible:
            shouldShorten = self._shortenLeadingSilence
        elif not self._shortenAllPauses:
            shouldShorten = False
        elif self._punctuationGuided and self._hasTimepoints:
            runStart = self._heldStartSample
            runEnd = runStart + (self._heldRawLength // self._bytesPerSample)
            shouldShorten = self._matches_punctuation_window(runStart, runEnd, self._heldRawLength)
        else:
            shouldShorten = self._heldRawLength >= self._minTriggerBytes
        output = bytes(self._heldSilence[: self._keepSilenceBytes]) if shouldShorten else bytes(self._heldSilence)
        self._heldSilence.clear()
        self._heldRawLength = 0
        return output

    def _hold_silence(self, pcm: bytes, *, startSample: int = 0) -> None:
        if not pcm:
            return
        if self._heldRawLength == 0:
            self._heldStartSample = startSample
        canCapHeldSilence = (
            self._shortenAllPauses
            and not self._punctuationGuided
            and (self._sawAudible or self._shortenLeadingSilence or self._trimLeadingSilence)
        )
        limit = max(self._keepSilenceBytes, self._minTriggerBytes) if canCapHeldSilence else self._maxHoldBytes
        bytesNeeded = limit - len(self._heldSilence)
        if bytesNeeded > 0:
            self._heldSilence.extend(pcm[:bytesNeeded])
        self._heldRawLength += len(pcm)

    def _consume_silent(self, pcm: bytes, *, startSample: int = 0) -> bytes:
        if not pcm:
            return b""
        if self._pendingTail:
            if len(self._pendingTail) + len(pcm) <= self._tailGlitchMaxBytes:
                self._pendingTail.extend(pcm)
                return b""
            output = self._promote_pending_tail()
            self._hold_silence(pcm, startSample=startSample)
            return output
        self._hold_silence(pcm, startSample=startSample)
        return b""

    def _promote_pending_tail(self) -> bytes:
        if not self._pendingTail:
            return b""
        buffered = bytes(self._pendingTail)
        startSample = self._pendingTailStartSample
        self._pendingTail.clear()
        return self._process_audible_no_glitch(buffered, startSample=startSample)

    def _can_use_audible_fast_path(self, sampleCount: int) -> bool:
        if not self._shortenAllPauses:
            return True
        maxInternalSilenceBytes = max(0, (sampleCount - 2) * self._bytesPerSample)
        if maxInternalSilenceBytes <= self._keepSilenceBytes:
            return True
        if self._punctuationGuided and self._hasTimepoints:
            return False
        return maxInternalSilenceBytes < self._minTriggerBytes

    def _process_audible_no_glitch(
        self,
        pcm: bytes,
        samples: memoryview | None = None,
        *,
        startSample: int = 0,
    ) -> bytes:
        if not pcm:
            return b""
        if samples is None:
            samples = memoryview(pcm).cast("h")
        floor = self._noiseFloor
        sampleCount = len(samples)
        if self._can_use_audible_fast_path(sampleCount):
            firstAudible = self._find_first_audible(samples, floor)
            if firstAudible >= sampleCount:
                self._hold_silence(pcm, startSample=startSample)
                return b""
            if firstAudible > 0:
                self._hold_silence(pcm[: firstAudible * self._bytesPerSample], startSample=startSample)
            released = self._release_held_silence(final=False)
            self._sawAudible = True
            self._trimLeadingSilence = False
            lastAudible = self._find_last_audible(samples, floor)
            if firstAudible == 0 and lastAudible == sampleCount - 1:
                return released + pcm if released else pcm
            middle = pcm[firstAudible * self._bytesPerSample : (lastAudible + 1) * self._bytesPerSample]
            if lastAudible < sampleCount - 1:
                self._hold_silence(
                    pcm[(lastAudible + 1) * self._bytesPerSample :],
                    startSample=startSample + lastAudible + 1,
                )
            return released + middle if released else middle

        # Exact sample-by-sample fallback when both keepSilenceMs and minPauseTriggerMs
        # are smaller than a single detection block so short internal silences can still trim.
        output = bytearray()
        negFloor = -floor
        runStart = 0
        runIsSilence = negFloor <= samples[0] <= floor
        for sampleIndex in range(1, sampleCount):
            isSilence = negFloor <= samples[sampleIndex] <= floor
            if isSilence == runIsSilence:
                continue
            run = pcm[runStart * self._bytesPerSample : sampleIndex * self._bytesPerSample]
            if runIsSilence:
                self._hold_silence(run, startSample=startSample + runStart)
            else:
                output.extend(self._release_held_silence(final=False))
                self._sawAudible = True
                self._trimLeadingSilence = False
                output.extend(run)
            runStart = sampleIndex
            runIsSilence = isSilence
        run = pcm[runStart * self._bytesPerSample :]
        if runIsSilence:
            self._hold_silence(run, startSample=startSample + runStart)
        else:
            output.extend(self._release_held_silence(final=False))
            self._sawAudible = True
            self._trimLeadingSilence = False
            output.extend(run)
        return bytes(output)

    def _process_block(self, pcm: bytes) -> bytes:
        if not pcm:
            return b""
        blockStartSample = self._processedSampleCursor
        samples = memoryview(pcm).cast("h")
        self._processedSampleCursor += len(samples)
        floor = self._noiseFloor
        minSample = min(samples)
        maxSample = max(samples)
        if minSample >= -floor and maxSample <= floor:
            return self._consume_silent(pcm, startSample=blockStartSample)

        ceiling = self._tailGlitchCeiling
        lowAmplitude = minSample >= -ceiling and maxSample <= ceiling
        if self._pendingTail:
            if lowAmplitude and len(self._pendingTail) + len(pcm) <= self._tailGlitchMaxBytes:
                self._pendingTail.extend(pcm)
                return b""
            promoted = self._promote_pending_tail()
            rest = self._process_audible_no_glitch(pcm, samples=samples, startSample=blockStartSample)
            return promoted + rest if promoted else rest

        if self._tailGlitchMaxBytes > 0 and lowAmplitude:
            firstAudible = self._find_first_audible(samples, floor)
            leadingBytes = firstAudible * self._bytesPerSample
            if self._heldRawLength + leadingBytes >= self._tailGlitchMinSilenceBytes:
                tailPart = pcm[leadingBytes:]
                if len(tailPart) <= self._tailGlitchMaxBytes:
                    if leadingBytes:
                        self._hold_silence(pcm[:leadingBytes], startSample=blockStartSample)
                    self._pendingTailStartSample = blockStartSample + firstAudible
                    self._pendingTail.extend(tailPart)
                    return b""

        return self._process_audible_no_glitch(pcm, samples=samples, startSample=blockStartSample)

    def feed(self, pcm: bytes) -> bytes:
        if not pcm:
            return b""
        if self._partialSample:
            pcm = bytes(self._partialSample) + pcm
            self._partialSample.clear()
        pcmLength = align_pcm_bytes(len(pcm), self._bytesPerSample)
        if pcmLength < len(pcm):
            self._partialSample.extend(pcm[pcmLength:])
        if pcmLength <= 0:
            return b""
        pcm = pcm[:pcmLength]
        if self._pendingBlock:
            pcm = bytes(self._pendingBlock) + pcm
            self._pendingBlock.clear()
        completeLength = len(pcm) - (len(pcm) % self._blockSizeBytes)
        if completeLength < len(pcm):
            self._pendingBlock.extend(pcm[completeLength:])
        if completeLength <= 0:
            return b""
        output = bytearray()
        for blockStart in range(0, completeLength, self._blockSizeBytes):
            blockEnd = blockStart + self._blockSizeBytes
            processed = self._process_block(pcm[blockStart:blockEnd])
            if processed:
                output.extend(processed)
        return bytes(output)

    def _flush(self, *, shortenPause: bool) -> bytes:
        # A partial 16-bit sample is malformed input and cannot be sent to WavePlayer.
        self._partialSample.clear()
        output = bytearray()
        if self._pendingBlock:
            output.extend(self._process_block(bytes(self._pendingBlock)))
            self._pendingBlock.clear()
        if self._pendingTail:
            if shortenPause:
                # Discard short low-amplitude neural vocoder edge artifacts at EOF
                # so trailing silence shortening remains consistent on SeaNet/Lemonbalm voices.
                self._pendingTail.clear()
            else:
                output.extend(self._promote_pending_tail())
        output.extend(self._release_held_silence(final=shortenPause))
        self._trimLeadingSilence = False
        return bytes(output)

    def flush_boundary(self, *, shortenPause: bool, trimNextLeadingSilence: bool = False) -> bytes:
        """Flush a hidden-segment boundary without treating it as the end of all text."""
        output = self._flush(shortenPause=shortenPause)
        self._openPunctuationStart = None
        self._punctuationWindows.clear()
        self._hasTimepoints = False
        if trimNextLeadingSilence:
            self._sawAudible = False
            self._trimLeadingSilence = True
        return output

    def finish(self) -> bytes:
        return self._flush(shortenPause=True)


class PcmLeadBuffer:
    """Hold a small initial PCM lead, then pass subsequent packets through."""

    def __init__(self, *, sampleRate: int, leadMs: int = LIVE_MULTI_SEGMENT_LEAD_MS) -> None:
        self._leadBytes = pcm_bytes_for_milliseconds(leadMs, sampleRate)
        self._buffer = bytearray()
        self._started = self._leadBytes <= 0

    def _drain_buffer(self) -> bytes:
        self._started = True
        if not self._buffer:
            return b""
        output = bytes(self._buffer)
        self._buffer.clear()
        return output

    def feed(self, pcm: bytes) -> bytes:
        if not pcm:
            return b""
        if self._started:
            return pcm
        self._buffer.extend(pcm)
        if len(self._buffer) < self._leadBytes:
            return b""
        return self._drain_buffer()

    def finish(self) -> bytes:
        return self._drain_buffer()


def _coerce_finite_float(value: Any, default: float = 1.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return numeric if math.isfinite(numeric) else default


def effective_chrome_rate(options: dict[str, Any]) -> float:
    """Return the combined effective speech rate multiplier from speech options."""
    engineRate = max(0.0, _coerce_finite_float(options.get("rate"), 1.0))
    artificialRate = max(0.0, _coerce_finite_float(options.get("artificialRate"), 1.0))
    return max(0.1, engineRate * artificialRate)


def keep_silence_ms_for_rate(pauseMode: str, chromeRate: float) -> int:
    """Calculate the mode-specific kept silence duration in milliseconds for the active rate."""
    if pauseMode == PAUSE_MODE_DO_NOT_SHORTEN:
        return 0
    numericRate = _coerce_finite_float(chromeRate, 1.0)
    rate = max(0.35, numericRate)
    if rate <= 1.175:
        shortenAllMs = int(round(22 - (rate - 0.35) * 12 / 0.825))
    else:
        shortenAllMs = int(round(10 - (rate - 1.175) * 5 / 2.825))
    shortenAllMs = max(5, min(22, shortenAllMs))
    if pauseMode == PAUSE_MODE_SHORTEN_END_ONLY:
        modeDelta = SHORTENED_SILENCE_KEEP_MS - SHORTENED_ALL_PAUSES_KEEP_MS
        return max(5 + modeDelta, min(22 + modeDelta, shortenAllMs + modeDelta))
    return shortenAllMs


def min_pause_trigger_ms_for_rate(chromeRate: float) -> int:
    """Minimum silent run duration to trim mid-speech so brief stop closures stay intact."""
    numericRate = _coerce_finite_float(chromeRate, 1.0)
    return max(18, min(45, int(round(48.0 / max(1.0, numericRate)))))


def pause_silence_noise_floor(packageId: str, options: dict[str, Any]) -> int:
    """Scale silence detection threshold proportionally to post-gain output and neural noise floors."""
    rawOutputGain = options.get("outputGain")
    outputGain = _coerce_finite_float(rawOutputGain, 1.0)
    if outputGain <= 0.0:
        outputGain = 1.0
    rawThreshold = SEANET_RAW_SILENCE_THRESHOLD if uses_protected_engine_rate(packageId) else SILENCE_SAMPLE_THRESHOLD
    scaled = int(round(rawThreshold * outputGain))
    return max(MIN_PAUSE_SILENCE_THRESHOLD, min(MAX_PAUSE_SILENCE_THRESHOLD, scaled))


def create_pcm_silence_shortener(
    pauseMode: str,
    sampleRate: int,
    keepSilenceMs: int | None = None,
    *,
    noiseFloor: int = SILENCE_SAMPLE_THRESHOLD,
    minPauseTriggerMs: int = 0,
    trimLeadingSilence: bool = False,
    shortenLeadingSilence: bool | None = None,
    punctuationGuided: bool = False,
    shortenInternalPauses: bool | None = None,
) -> PcmSilenceShortener | None:
    if pauseMode == PAUSE_MODE_DO_NOT_SHORTEN:
        return None
    if pauseMode == PAUSE_MODE_SHORTEN_END_ONLY:
        return PcmSilenceShortener(
            sampleRate=sampleRate,
            shortenAllPauses=False,
            keepSilenceMs=keepSilenceMs if keepSilenceMs is not None else SHORTENED_SILENCE_KEEP_MS,
            noiseFloor=noiseFloor,
            minPauseTriggerMs=minPauseTriggerMs,
            trimLeadingSilence=trimLeadingSilence,
            shortenLeadingSilence=False if shortenLeadingSilence is None else shortenLeadingSilence,
            punctuationGuided=False,
        )
    if pauseMode == PAUSE_MODE_SHORTEN_ALL:
        return PcmSilenceShortener(
            sampleRate=sampleRate,
            shortenAllPauses=True if shortenInternalPauses is None else bool(shortenInternalPauses),
            keepSilenceMs=keepSilenceMs if keepSilenceMs is not None else SHORTENED_ALL_PAUSES_KEEP_MS,
            noiseFloor=noiseFloor,
            minPauseTriggerMs=minPauseTriggerMs,
            trimLeadingSilence=trimLeadingSilence,
            shortenLeadingSilence=True if shortenLeadingSilence is None else shortenLeadingSilence,
            punctuationGuided=punctuationGuided,
        )
    raise ValueError(f"Unknown pause mode: {pauseMode!r}")


def short_audio_cache_key(
    text: str,
    options: dict[str, Any],
    hiddenSegments: Sequence[str] | None = None,
    pauseShorteningMode: str = PAUSE_MODE_DO_NOT_SHORTEN,
    *,
    shortenLeadingSilence: bool | None = None,
    maxChars: int = SHORT_CACHE_MAX_CHARS,
    maxHiddenSegments: int = SHORT_CACHE_MAX_HIDDEN_SEGMENTS,
) -> tuple[Any, ...] | None:
    if len(text) > maxChars:
        return None
    if hiddenSegments:
        if len(hiddenSegments) > maxHiddenSegments:
            return None
        # Hidden segments are alternate boundaries over the same spoken text, so do
        # not count their characters a second time against the content limit.
        if max(len(text), sum(len(segment) for segment in hiddenSegments)) > maxChars:
            return None
    key: tuple[Any, ...] = (
        text,
        tuple(hiddenSegments or ()),
        *(options.get(field) for field in SHORT_AUDIO_CACHE_OPTION_FIELDS),
        pauseShorteningMode,
    )
    if pauseShorteningMode == PAUSE_MODE_SHORTEN_END_ONLY and shortenLeadingSilence is False:
        return (*key, "keepLead")
    return key


def segment_audio_cache_key(
    text: str,
    options: dict[str, Any],
    pauseShorteningMode: str,
    *,
    hasPreviousSegment: bool,
    hasNextSegment: bool,
    trimLeadingSilence: bool = False,
    shortenLeadingSilence: bool | None = None,
    maxChars: int = SHORT_CACHE_MAX_CHARS,
) -> tuple[Any, ...] | None:
    """Build a cache key for PCM whose hidden-boundary context is complete."""
    if not text or len(text) > maxChars:
        return None
    # Tempo and post-pitch processors carry overlap state across hidden segment
    # boundaries. Their PCM cannot be reused as an independent prefix.
    artificialRate = _coerce_finite_float(options.get("artificialRate", 1))
    postPitch = _coerce_finite_float(options.get("postPitch", 1))
    if artificialRate is None or postPitch is None or abs(artificialRate - 1) >= 0.001 or abs(postPitch - 1) >= 0.001:
        return None
    key: tuple[Any, ...] = (
        "segment-v2",
        text,
        *(options.get(field) for field in SHORT_AUDIO_CACHE_OPTION_FIELDS),
        pauseShorteningMode,
        bool(hasPreviousSegment),
        bool(hasNextSegment),
        bool(trimLeadingSilence),
    )
    if not hasPreviousSegment and pauseShorteningMode == PAUSE_MODE_SHORTEN_END_ONLY and shortenLeadingSilence is False:
        return (*key, "keepLead")
    return key


def is_complete_speech_result(result: Any, *, expectedSegmentEnds: int = 0) -> bool:
    """Return whether a bridge result is structurally complete for PCM caching."""
    if expectedSegmentEnds < 0 or not isinstance(result, dict):
        return False
    try:
        segmentEnds = int(result.get("segmentEnds", 0))
    except (TypeError, ValueError):
        return False
    return (
        result.get("success") is True
        and result.get("done") is True
        and not result.get("cancelled")
        and segmentEnds == expectedSegmentEnds
    )


@lru_cache(maxsize=4096)
def _unicode_name(character: str) -> str:
    if len(character) != 1:
        return ""
    return unicodedata.name(character, "")


@lru_cache(maxsize=4096)
def _is_sentence_terminator_character(character: str) -> bool:
    if len(character) != 1:
        return False
    return ord(character) in SENTENCE_TERMINAL_CODEPOINTS or character in TAILORED_SENTENCE_TERMINATORS


def is_sentence_terminator_character(character: str) -> bool:
    """Return True if *character* is a Unicode sentence terminator.

    Public wrapper that covers both UCD Sentence_Terminal codepoints and
    the add-on's custom tailoring (e.g. ellipsis, Thai punctuation,
    Greek question mark).
    """
    return _is_sentence_terminator_character(character)


@lru_cache(maxsize=4096)
def _is_soft_break_character(character: str) -> bool:
    if len(character) != 1:
        return False
    if character in SOFT_BREAK_CHARS:
        return True
    if character in ASCII_SENTENCE_TERMINATORS:
        return False
    if _is_sentence_terminator_character(character):
        return True
    category = _punctuation_subcategory_codepoint(ord(character))
    if character in NON_BREAKING_SOFT_PUNCTUATION:
        return False
    name = _unicode_name(character)
    if any(part in name for part in UNICODE_INITIAL_PUNCTUATION_NAME_PARTS):
        return False
    if any(part in name for part in NON_BREAKING_SOFT_PUNCTUATION_NAME_PARTS):
        return False
    if category in {"Pd", "Po"}:
        return True
    return any(part in name for part in UNICODE_SOFT_BREAK_NAME_PARTS)


@lru_cache(maxsize=4096)
def _is_dash_like_character(character: str) -> bool:
    if len(character) != 1:
        return False
    return character in "\u2013\u2014\u2015" or "DASH" in _unicode_name(character)


@lru_cache(maxsize=1024)
def _is_sentence_trailing_closer(character: str) -> bool:
    if len(character) != 1:
        return False
    return character in SENTENCE_TRAILING_CLOSERS or _is_closing_punctuation_codepoint(ord(character))


def _strip_surrounding_wrappers(token: str, extraChars: str = "") -> str:
    start = 0
    end = len(token)
    while start < end and (token[start] in extraChars or _is_wrapper_punctuation_codepoint(ord(token[start]))):
        start += 1
    while end > start and (token[end - 1] in extraChars or _is_wrapper_punctuation_codepoint(ord(token[end - 1]))):
        end -= 1
    return token[start:end]


def _is_no_space_script_character(character: str) -> bool:
    if len(character) != 1:
        return False
    if character.isascii():
        return False
    codepoint = ord(character)
    if not (_is_letter_codepoint(codepoint) or _is_combining_mark(codepoint)):
        return False
    return _find_no_space_range(codepoint) is not None


def _is_grapheme_extend_codepoint(codepoint: int) -> bool:
    return _is_combining_mark(codepoint) or _in_codepoint_ranges(
        codepoint, _GRAPHEME_EXTEND_EXTRA_STARTS, GRAPHEME_EXTEND_EXTRA_RANGES
    )


def _is_cjk_or_fullwidth_punctuation(character: str) -> bool:
    if len(character) != 1:
        return False
    codepoint = ord(character)
    if 0x3000 <= codepoint <= 0x303F:
        return True
    return 0xFF00 <= codepoint <= 0xFFEF and not (_is_letter_codepoint(codepoint) or _is_number_codepoint(codepoint))


def _is_spacing_exempt_boundary(previousCharacter: str, nextCharacter: str) -> bool:
    if not previousCharacter or not nextCharacter:
        return True
    if previousCharacter.isspace() or nextCharacter.isspace():
        return True
    if _is_no_space_script_character(previousCharacter) or _is_no_space_script_character(nextCharacter):
        return True
    return _is_cjk_or_fullwidth_punctuation(previousCharacter) or _is_cjk_or_fullwidth_punctuation(nextCharacter)


class TextSegmenter:
    """Unicode-aware latency segmenter independent of NVDA speech commands."""

    def iter_indexed_text_segments(
        self,
        text: str,
        indexes: list[tuple[Any, int]],
        fastFirstSegment: bool,
    ) -> Iterator[tuple[str, list[tuple[Any, int]]]]:
        if not indexes:
            for segment in self.iter_text_segments_for_latency(text, fastFirstSegment):
                yield segment, []
            return
        segments: list[tuple[str, int, int]] = []
        searchStart = 0
        for segment in self.iter_text_segments_for_latency(text, fastFirstSegment):
            segmentStart = text.find(segment, searchStart)
            if segmentStart < 0:
                segmentStart = searchStart
            segmentEnd = segmentStart + len(segment)
            segments.append((segment, segmentStart, segmentEnd))
            searchStart = segmentEnd
        if not segments:
            return
        indexPosition = 0
        for segmentPosition, (segment, segmentStart, segmentEnd) in enumerate(segments):
            segmentIndexes: list[tuple[Any, int]] = []
            while indexPosition < len(indexes) and indexes[indexPosition][1] <= segmentEnd:
                index, charOffset = indexes[indexPosition]
                segmentIndexes.append((index, max(0, min(len(segment), charOffset - segmentStart))))
                indexPosition += 1
            if segmentPosition == len(segments) - 1:
                while indexPosition < len(indexes):
                    index, _charOffset = indexes[indexPosition]
                    segmentIndexes.append((index, len(segment)))
                    indexPosition += 1
            yield segment, segmentIndexes

    def split_text_for_latency(self, text: str) -> list[str]:
        return list(self.iter_text_segments_for_latency(text, False))

    def sanitize_speech_text(self, text: str) -> str:
        if not text:
            return text
        sanitized = text.translate(_SPEECH_SANITIZE_TABLE)
        if max(sanitized) >= "\U000f0000":
            return "".join(" " if 0xF0000 <= ord(character) <= 0x10FFFD else character for character in sanitized)
        return sanitized

    def _spoken_boundary_previous_character(self, text: str) -> str:
        index = len(text) - 1
        while index > 0 and _is_grapheme_extend_codepoint(ord(text[index])):
            index -= 1
        effectiveCharacter = text[index]
        closerIndex = index
        while closerIndex > 0 and (
            _is_sentence_trailing_closer(text[closerIndex]) or _is_grapheme_extend_codepoint(ord(text[closerIndex]))
        ):
            closerIndex -= 1
        if closerIndex != index and _is_sentence_terminator_character(text[closerIndex]):
            return text[closerIndex]
        return effectiveCharacter

    def spoken_bridge_segments(self, segments: list[str]) -> list[str]:
        spokenSegments: list[str] = []
        for segment in segments:
            if spokenSegments and spokenSegments[-1] and segment:
                rawPrevious = spokenSegments[-1][-1]
                if not _is_spacing_exempt_boundary(rawPrevious, segment[0]) and self._needs_spoken_segment_space(
                    self._spoken_boundary_previous_character(spokenSegments[-1]),
                    segment[0],
                ):
                    spokenSegments[-1] += " "
            spokenSegments.append(segment)
        return spokenSegments

    def _needs_spoken_segment_space(self, previousCharacter: str, nextCharacter: str) -> bool:
        if _is_spacing_exempt_boundary(previousCharacter, nextCharacter):
            return False
        if _is_word_character(previousCharacter) and _is_word_character(nextCharacter):
            return True
        if _is_sentence_terminator_character(previousCharacter):
            return not _is_sentence_terminator_character(nextCharacter)
        if previousCharacter in ",;" and _is_word_character(nextCharacter):
            return not (previousCharacter == "," and _is_number_codepoint(ord(nextCharacter)))
        return previousCharacter == ":" and _is_letter_codepoint(ord(nextCharacter))

    def needs_index_boundary_space(self, previousCharacter: str, nextCharacter: str) -> bool:
        return not _is_spacing_exempt_boundary(previousCharacter, nextCharacter)

    def find_sentence_splits(self, text: str) -> list[int]:
        splits: list[int] = []
        index = 0
        while index < len(text):
            terminatorStart = index
            terminator = text[index]
            if not _is_sentence_terminator_character(terminator):
                index += 1
                continue
            index += 1
            while index < len(text) and _is_sentence_terminator_character(text[index]):
                index += 1
            index = self._extend_cut_over_combining_marks(text, index, len(text))
            terminatorEnd = index
            while index < len(text) and _is_sentence_trailing_closer(text[index]):
                # In unspaced scripts (e.g. CJK), an opening quote like “ immediately
                # before the next sentence belongs to the next sentence unless followed
                # by whitespace, another closer, or end-of-text.
                if (
                    text[index] in _AMBIGUOUS_OPENING_QUOTES
                    and index + 1 < len(text)
                    and not text[index + 1].isspace()
                    and not _is_sentence_trailing_closer(text[index + 1])
                ):
                    break
                index += 1
            index = self._extend_cut_over_combining_marks(text, index, len(text))
            whitespaceStart = index
            while index < len(text) and text[index].isspace():
                index += 1
            trailingWhitespace = text[whitespaceStart:index]
            if index == len(text):
                continue
            if self._sentence_terminator_stays_with_token(text, terminatorStart, terminatorEnd, terminator):
                continue
            if terminator in ASCII_SENTENCE_TERMINATORS:
                if not trailingWhitespace:
                    continue
            else:
                splits.append(index)
                continue
            splits.append(index)
        return splits

    def _sentence_terminator_stays_with_token(
        self,
        text: str,
        terminatorStart: int,
        terminatorEnd: int,
        terminator: str,
    ) -> bool:
        before = text[terminatorStart - 1] if terminatorStart > 0 else ""
        after = text[terminatorEnd] if terminatorEnd < len(text) else ""
        if before.isdigit() and after.isdigit():
            return True
        if terminator == ".":
            return self._period_stays_with_previous_token(text, terminatorStart)
        return False

    def _period_stays_with_previous_token(self, text: str, periodIndex: int) -> bool:
        if self._period_is_numeric_separator(text, periodIndex):
            return True
        wordStart = periodIndex - 1
        while wordStart >= 0 and _is_word_character(text[wordStart]):
            wordStart -= 1
        wordBefore = text[wordStart + 1 : periodIndex].lower()
        if len(wordBefore) == 1 and wordBefore.isalpha() and wordBefore.isascii():
            return True
        if wordBefore.isalpha() and wordStart >= 0 and text[wordStart] == ".":
            tokenStart = wordStart
            while tokenStart >= 0 and not text[tokenStart].isspace():
                tokenStart -= 1
            tokenBeforePeriod = text[tokenStart + 1 : periodIndex]
            if self.looks_like_url_token(tokenBeforePeriod) or "://" in tokenBeforePeriod:
                return False
            cleanToken = _strip_surrounding_wrappers(tokenBeforePeriod, "()[]{}'\"“”«»`‘’,")
            parts = cleanToken.split(".")
            return not any(len(part) > 2 for part in parts)
        return False

    def _period_is_numeric_separator(self, text: str, periodIndex: int) -> bool:
        before = text[periodIndex - 1] if periodIndex > 0 else ""
        after = text[periodIndex + 1] if periodIndex + 1 < len(text) else ""
        return before.isdigit() and after.isdigit()

    def iter_text_segments_for_latency(self, text: str, fastFirstSegment: bool) -> Iterator[str]:
        if not text.strip():
            return
        splits = self.find_sentence_splits(text)
        chunkStart = 0
        firstYield = True
        for endIndex in splits + [len(text)]:
            candidate = text[chunkStart:endIndex].strip()
            if not candidate:
                continue
            targetLength = (
                FAST_FIRST_SEGMENT_MIN_CHARS if (firstYield and fastFirstSegment) else REGULAR_SEGMENT_MIN_CHARS
            )
            if len(candidate) >= targetLength or endIndex == len(text):
                for segment in self._iter_forced_latency_segments(
                    candidate,
                    firstYield and fastFirstSegment,
                ):
                    yield segment
                    firstYield = False
                chunkStart = endIndex

    def _iter_forced_latency_segments(self, text: str, fastFirstSegment: bool) -> Iterator[str]:
        remaining = text.strip()
        if len(remaining) <= SEAMLESS_UTTERANCE_MAX_CHARS:
            yield from self._iter_soft_phrase_segments(remaining, fastFirstSegment)
            return
        firstYield = fastFirstSegment
        while remaining:
            if self.looks_like_url_token(remaining):
                maxLength = min(URL_TOKEN_SEGMENT_MAX_CHARS, FORCED_SEGMENT_HARD_MAX_CHARS)
            else:
                maxLength = FAST_FIRST_SEGMENT_MAX_CHARS if firstYield else REGULAR_SEGMENT_MAX_CHARS
            noSpaceLimit = self._no_space_script_segment_limit(remaining, maxLength)
            if noSpaceLimit is not None:
                maxLength = min(maxLength, noSpaceLimit)
            if len(remaining) <= maxLength:
                yield remaining
                return
            cut = self._find_forced_latency_cut(remaining, maxLength)
            if cut <= 0:
                cut = min(len(remaining), max(1, maxLength))
            segment = remaining[:cut].strip()
            if segment:
                yield segment
            nextRemaining = remaining[cut:].strip()
            if nextRemaining == remaining:
                yield remaining
                return
            remaining = nextRemaining
            firstYield = False

    def _iter_soft_phrase_segments(self, text: str, fastFirstSegment: bool) -> Iterator[str]:
        remaining = text.strip()
        firstSegment = fastFirstSegment
        noSpaceTrigger = self._no_space_script_segment_limit(remaining, SOFT_PHRASE_SEGMENT_MAX_CHARS)
        noSpaceSegmentation = (
            noSpaceTrigger is not None and len(remaining) > FAST_FIRST_PUNCTUATION_FREE_NO_SPACE_TRIGGER_CHARS
        )
        while (
            len(remaining) > SOFT_PHRASE_SEGMENT_MAX_CHARS
            or noSpaceSegmentation
            or (
                firstSegment
                and len(remaining) > FAST_FIRST_SEGMENT_TRIGGER_CHARS
                and not self.looks_like_url_token(remaining)
            )
        ):
            noSpaceLimit = (
                self._no_space_script_segment_limit(remaining, SOFT_PHRASE_SEGMENT_MAX_CHARS)
                if noSpaceSegmentation
                else None
            )
            if noSpaceLimit is None:
                noSpaceSegmentation = False
                if len(remaining) <= SOFT_PHRASE_SEGMENT_MAX_CHARS and not (
                    firstSegment
                    and len(remaining) > FAST_FIRST_SEGMENT_TRIGGER_CHARS
                    and not self.looks_like_url_token(remaining)
                ):
                    break
            elif len(remaining) <= FAST_FIRST_PUNCTUATION_FREE_NO_SPACE_TRIGGER_CHARS and not firstSegment:
                break
            if noSpaceLimit is not None and len(remaining) <= noSpaceLimit:
                break
            isNoSpace = (
                noSpaceLimit is not None
                or self._no_space_script_segment_limit(remaining, SOFT_PHRASE_SEGMENT_MAX_CHARS) is not None
            )
            minOrphan = MIN_ORPHAN_NO_SPACE_CHARS if isNoSpace else MIN_ORPHAN_SPACE_CHARS
            puncFreeTrigger = (
                FAST_FIRST_PUNCTUATION_FREE_NO_SPACE_TRIGGER_CHARS
                if isNoSpace
                else FAST_FIRST_PUNCTUATION_FREE_TRIGGER_CHARS
            )
            fastFirstCut = (
                firstSegment
                and len(remaining) > FAST_FIRST_SEGMENT_TRIGGER_CHARS
                and not self.looks_like_url_token(remaining)
            )
            cut: int | None = None
            if noSpaceLimit is not None:
                cut = self._find_no_space_script_cut(remaining, noSpaceLimit, minOrphanChars=minOrphan)
            if cut is None and fastFirstCut:
                cut = self._find_soft_phrase_cut(remaining, True, minOrphanChars=minOrphan)
                if cut is None:
                    if len(remaining) <= puncFreeTrigger:
                        break
                    cut = self._find_whitespace_cut(
                        remaining,
                        FAST_SOFT_PHRASE_SEGMENT_MIN_CHARS,
                        FAST_SOFT_PHRASE_SEGMENT_MAX_CHARS,
                        FAST_SOFT_PHRASE_SEGMENT_LOOKAHEAD,
                        minOrphanChars=minOrphan,
                        preferredTarget=FAST_FIRST_PREFERRED_WHITESPACE_CHARS,
                    )
                if cut is None and len(remaining) > puncFreeTrigger:
                    cut = self._find_forced_latency_cut(remaining, FAST_SOFT_PHRASE_SEGMENT_MAX_CHARS)
            elif cut is None:
                cut = self._find_soft_phrase_cut(remaining, False, minOrphanChars=minOrphan)
                if cut is None:
                    cut = self._find_whitespace_cut(
                        remaining,
                        SOFT_PHRASE_SEGMENT_MIN_CHARS,
                        SOFT_PHRASE_SEGMENT_MAX_CHARS,
                        SOFT_PHRASE_SEGMENT_LOOKAHEAD,
                        minOrphanChars=minOrphan,
                    )
                if cut is None and len(remaining) > SOFT_PHRASE_SEGMENT_MAX_CHARS:
                    cut = self._find_forced_latency_cut(remaining, SOFT_PHRASE_SEGMENT_MAX_CHARS)
            if cut is None:
                cut = min(len(remaining), FORCED_SEGMENT_HARD_MAX_CHARS)
            cut = self._extend_cut_over_combining_marks(remaining, cut, len(remaining))
            segment = remaining[:cut].strip()
            if segment:
                yield segment
            nextRemaining = remaining[cut:].strip()
            if nextRemaining == remaining:
                yield nextRemaining
                return
            remaining = nextRemaining
            firstSegment = False
        if remaining:
            yield remaining

    def _find_soft_phrase_cut(
        self,
        text: str,
        fastFirstSegment: bool = False,
        minOrphanChars: int = 0,
    ) -> int | None:
        if fastFirstSegment:
            minLength = min(len(text), FAST_SOFT_PHRASE_SEGMENT_MIN_CHARS)
            maxLength = min(len(text), FAST_SOFT_PHRASE_SEGMENT_MAX_CHARS)
            preferred = min(len(text), FAST_FIRST_PREFERRED_SOFT_CHARS)
            lookahead = FAST_SOFT_PHRASE_SEGMENT_LOOKAHEAD
            searchRanges = (
                range(preferred, minLength - 1, -1) if preferred > minLength else (),
                range(maxLength, preferred, -1),
                range(maxLength + 1, min(len(text), maxLength + lookahead) + 1),
            )
        else:
            minLength = min(len(text), SOFT_PHRASE_SEGMENT_MIN_CHARS)
            maxLength = min(len(text), SOFT_PHRASE_SEGMENT_MAX_CHARS)
            lookahead = SOFT_PHRASE_SEGMENT_LOOKAHEAD
            searchRanges = (
                range(maxLength, minLength - 1, -1),
                range(maxLength + 1, min(len(text), maxLength + lookahead) + 1),
            )
        for indexRange in searchRanges:
            for candidate in indexRange:
                if (
                    not minOrphanChars or len(text) - candidate >= minOrphanChars
                ) and self._is_contextual_soft_phrase_cut(text, candidate):
                    return candidate
        return None

    def _find_whitespace_cut(
        self,
        text: str,
        minLength: int,
        maxLength: int,
        lookahead: int,
        minOrphanChars: int = 0,
        preferredTarget: int | None = None,
    ) -> int | None:
        minLength = max(1, min(len(text), minLength))
        maxLength = min(len(text), maxLength)
        target = min(maxLength, preferredTarget) if preferredTarget is not None else maxLength
        for index in range(target, minLength - 1, -1):
            if text[index - 1].isspace() and (not minOrphanChars or len(text[index:].lstrip()) >= minOrphanChars):
                return index
        if target < maxLength:
            for index in range(target + 1, maxLength + 1):
                if text[index - 1].isspace() and (not minOrphanChars or len(text[index:].lstrip()) >= minOrphanChars):
                    return index
        lookaheadEnd = min(len(text), maxLength + lookahead)
        for index in range(maxLength, lookaheadEnd):
            if text[index].isspace() and (not minOrphanChars or len(text[index + 1 :].lstrip()) >= minOrphanChars):
                return index
        return self._find_no_space_script_cut(text, maxLength, minOrphanChars=minOrphanChars)

    def _find_forced_latency_cut(self, text: str, maxLength: int) -> int:
        if len(text) <= maxLength:
            return len(text)
        cut: int | None = None
        minLength = min(maxLength, max(FORCED_SEGMENT_MIN_CHARS, int(maxLength * 0.55)))
        lookaheadEnd = min(len(text), maxLength + FORCED_SEGMENT_FORWARD_LOOKAHEAD)
        for index in range(maxLength, minLength - 1, -1):
            if self._is_contextual_soft_phrase_cut(text, index):
                cut = index
                break
        if cut is None:
            for index in range(maxLength, minLength - 1, -1):
                if text[index - 1].isspace():
                    cut = index
                    break
        if cut is None:
            for index in range(maxLength, lookaheadEnd):
                if text[index].isspace():
                    cut = index
                    break
        if cut is None:
            cut = self._find_no_space_script_cut(text, maxLength)
        if cut is None:
            urlBreakCharacters = "/\\?&=#%._-~:"
            for index in range(maxLength, minLength - 1, -1):
                if text[index - 1] in urlBreakCharacters:
                    cut = index
                    break
            if cut is None:
                for index in range(maxLength, lookaheadEnd):
                    if text[index] in urlBreakCharacters:
                        cut = index + 1
                        break
        if cut is None and _is_word_character(text[maxLength - 1]) and _is_word_character(text[maxLength]):
            wordEnd = min(len(text), FORCED_SEGMENT_HARD_MAX_CHARS)
            for index in range(maxLength, wordEnd):
                if not _is_word_character(text[index]):
                    cut = index
                    break
        finalCut = self._extend_cut_over_combining_marks(
            text,
            cut if cut is not None else maxLength,
            min(len(text), max(maxLength, FORCED_SEGMENT_HARD_MAX_CHARS) + NO_SPACE_SCRIPT_COMBINING_LOOKAHEAD),
        )
        log.debug(
            "Forced segment cut: textLength=%d, cutIndex=%d, maxLength=%d.",
            len(text),
            finalCut,
            maxLength,
        )
        return finalCut

    def _find_no_space_script_cut(
        self,
        text: str,
        maxLength: int,
        minOrphanChars: int = 0,
    ) -> int | None:
        segmentLimit = self._no_space_script_segment_limit(text, maxLength)
        if segmentLimit is None:
            return None
        target = min(len(text), maxLength, max(FORCED_SEGMENT_MIN_CHARS, segmentLimit))
        for index in range(target, FORCED_SEGMENT_MIN_CHARS - 1, -1):
            if (not minOrphanChars or len(text) - index >= minOrphanChars) and self._is_contextual_soft_phrase_cut(
                text, index
            ):
                return index
        maxLookaheadCut = min(len(text), maxLength + NO_SPACE_SCRIPT_COMBINING_LOOKAHEAD)
        cut = self._extend_cut_over_combining_marks(text, target, maxLookaheadCut)
        if minOrphanChars and len(text) - cut < minOrphanChars:
            if len(text) <= maxLength:
                return None
            if len(text) // 2 >= FORCED_SEGMENT_MIN_CHARS:
                balancedCut = self._extend_cut_over_combining_marks(text, len(text) // 2, maxLookaheadCut)
                if len(text) - balancedCut >= minOrphanChars:
                    return balancedCut
        return cut

    def _no_space_script_segment_limit(self, text: str, maxLength: int) -> int | None:
        sample = text[: min(len(text), maxLength)]
        if not sample or sample.isascii():
            return None
        signalCharacters = 0
        noSpaceCharacters = 0
        segmentLimit: int | None = None
        for character in sample:
            codepoint = ord(character)
            if _is_letter_codepoint(codepoint) or _is_combining_mark(codepoint):
                signalCharacters += 1
                rangeEntry = _find_no_space_range(codepoint)
                if rangeEntry is not None:
                    noSpaceCharacters += 1
                    limit = rangeEntry[2]
                    segmentLimit = limit if segmentLimit is None else min(segmentLimit, limit)
        if not signalCharacters:
            return None
        if noSpaceCharacters < NO_SPACE_SCRIPT_SIGNAL_MIN_CHARS:
            return None
        if noSpaceCharacters / signalCharacters < NO_SPACE_SCRIPT_SIGNAL_MIN_RATIO:
            return None
        return segmentLimit

    def _extend_cut_over_combining_marks(self, text: str, cut: int, maxCut: int) -> int:
        textLen = len(text)
        while cut < textLen:
            cp = ord(text[cut])
            # Preserve UCD combining marks, Grapheme_Cluster_Break=Extend (e.g. ZWNJ,
            # halfwidth Kana sound marks, skin tones, tags), ZWJ sequences, and flag pairs
            if _is_grapheme_extend_codepoint(cp) or cp == 0x200D or (cut > 0 and ord(text[cut - 1]) == 0x200D):
                cut += 1
            elif (
                _in_codepoint_ranges(cp, _REGIONAL_INDICATOR_STARTS, REGIONAL_INDICATOR_RANGES)
                and cut > 0
                and _in_codepoint_ranges(ord(text[cut - 1]), _REGIONAL_INDICATOR_STARTS, REGIONAL_INDICATOR_RANGES)
            ):
                precedingFlags = 0
                probe = cut - 1
                while probe >= 0 and _in_codepoint_ranges(
                    ord(text[probe]), _REGIONAL_INDICATOR_STARTS, REGIONAL_INDICATOR_RANGES
                ):
                    precedingFlags += 1
                    probe -= 1
                if precedingFlags % 2 == 1:
                    cut += 1
                else:
                    break
            else:
                break
        return cut

    def looks_like_url_token(self, text: str) -> bool:
        if not text or any(character.isspace() for character in text):
            return False
        if "://" in text:
            return True
        if "/" in text or "\\" in text:
            cleanSlash = _strip_surrounding_wrappers(text, "()[]{}'\"“”«»`‘’.,;!?")
            if "\\" in cleanSlash:
                return True
            if cleanSlash.startswith("/") or cleanSlash.count("/") >= 2:
                parts = [p for p in cleanSlash.split("/") if p]
                if not all(p.isdigit() for p in parts):
                    return True
            if any(ch in cleanSlash for ch in ("?", "&", "=", "#")):
                return True
            firstPart = cleanSlash.split("/", 1)[0]
            return "." in firstPart and self.looks_like_url_token(firstPart)
        clean = _strip_surrounding_wrappers(text, "'\"`.,;!?")
        if "@" in clean:
            localPart, _, domainPart = clean.partition("@")
            if localPart and "." in domainPart and not domainPart.startswith(".") and not domainPart.endswith("."):
                return True
        if ":" in text:
            scheme, rest = text.split(":", 1)
            if scheme.lower() in _URL_SCHEMES and bool(rest):
                return True
        if "." in clean:
            parts = clean.split(".")
            if (
                len(parts) >= 2
                and all(bool(p) and p.isascii() and all(ch.isalnum() or ch in "-_" for ch in p) for p in parts)
                and len(parts[-1]) >= 2
                and parts[-1].isalpha()
                and (parts[-1].islower() or all(p.isupper() or p.isdigit() or "-" in p or "_" in p for p in parts))
                and any(len(p) >= 3 for p in parts)
            ):
                return True
        return False

    def _is_forced_soft_break(self, text: str, index: int) -> bool:
        character = text[index - 1]
        before = text[index - 2] if index >= 2 else ""
        after = text[index] if index < len(text) else ""
        if before.isdigit() and after.isdigit():
            return False
        if character == ":":
            if after in "/\\" and index == 2 and text[0].isalpha():
                return False
            tokenStart = index - 1
            while tokenStart > 0 and not text[tokenStart - 1].isspace():
                tokenStart -= 1
            tokenEnd = index
            while tokenEnd < len(text) and not text[tokenEnd].isspace():
                tokenEnd += 1
            token = text[tokenStart:tokenEnd]
            scheme = _strip_surrounding_wrappers(text[tokenStart : index - 1], "'\"`").lower()
            if scheme and scheme.split(":", 1)[0] in _URL_SCHEMES and after and not after.isspace():
                return False
            if after in "/\\" and scheme and scheme[0].isalpha() and text[index : index + 2] == "//":
                return False
            if self.looks_like_url_token(token):
                return False
        return not (_is_dash_like_character(character) and _is_word_character(before) and _is_word_character(after))

    def _is_contextual_soft_phrase_cut(self, text: str, index: int) -> bool:
        if index <= 0 or index > len(text):
            return False
        character = text[index - 1]
        if character in ASCII_SENTENCE_TERMINATORS:
            afterIdx = self._extend_cut_over_combining_marks(text, index, len(text))
            return (
                afterIdx < len(text)
                and text[afterIdx].isspace()
                and not self._sentence_terminator_stays_with_token(text, index - 1, afterIdx, character)
            )
        return _is_soft_break_character(character) and self._is_forced_soft_break(text, index)

    @staticmethod
    def _rstrip_space_and_variation_selectors(text: str) -> str:
        return text[: _trim_trailing_space_and_variation_index(text, len(text))]

    def should_pause_after_segment(self, segment: str) -> bool:
        stripped = self._rstrip_space_and_variation_selectors(segment)
        while stripped and _is_sentence_trailing_closer(stripped[-1]):
            stripped = self._rstrip_space_and_variation_selectors(stripped[:-1])
        return bool(stripped) and _is_sentence_terminator_character(stripped[-1])

    def ends_with_pause_punctuation(self, text: str) -> bool:
        stripped = self._rstrip_space_and_variation_selectors(text)
        while stripped:
            if stripped[-1] in _PAUSE_PARENS:
                return True
            if _is_sentence_trailing_closer(stripped[-1]):
                stripped = self._rstrip_space_and_variation_selectors(stripped[:-1])
                continue
            break
        if not stripped:
            return False
        lastChar = stripped[-1]
        return (
            _is_sentence_terminator_character(lastChar)
            or _is_soft_break_character(lastChar)
            or _is_dash_like_character(lastChar)
            or lastChar == "-"
        )


_PAUSE_PARENS = ")(（）"
_LEADING_PAUSE_OPENERS = "([{\"'\u201c\u2018\u00ab\u2039\u300c\u300e\u3010\u3014\u300a\u3008\uff08\uff3b"


def _trim_trailing_space_and_variation_index(text: str, end: int) -> int:
    while end > 0 and (text[end - 1].isspace() or text[end - 1] in "\ufe0e\ufe0f"):
        end -= 1
    return end


def _trim_leading_space_and_variation_index(text: str, start: int, end: int) -> int:
    while start < end and (text[start].isspace() or text[start] in "\ufe0e\ufe0f"):
        start += 1
    return start


def is_pause_punctuation_at(text: str, index: int) -> bool:
    """Return True if text[index] is a pause-causing punctuation mark in context."""
    if index < 0 or index >= len(text):
        return False
    ch = text[index]
    if ch in _PAUSE_PARENS:
        return True
    before = text[index - 1] if index > 0 else ""
    after = text[index + 1] if index + 1 < len(text) else ""
    if ch == "-":
        return not (_is_word_character(before) and _is_word_character(after))
    betweenDigits = before.isdigit() and after.isdigit()
    if ch in ASCII_SENTENCE_TERMINATORS:
        return not betweenDigits and not (after and _is_word_character(after))
    if ch == ":":
        return not betweenDigits and after not in "/\\"
    if _is_dash_like_character(ch) or _is_sentence_terminator_character(ch) or _is_soft_break_character(ch):
        return not betweenDigits
    return False


def text_has_internal_pause_punctuation(text: str) -> bool:
    """Return True if *text* contains pause punctuation before its trailing end-of-utterance punctuation."""
    end = _trim_trailing_space_and_variation_index(text, len(text))
    while end > 0:
        ch = text[end - 1]
        if ch in _PAUSE_PARENS or _is_sentence_trailing_closer(ch) or is_pause_punctuation_at(text, end - 1):
            end = _trim_trailing_space_and_variation_index(text, end - 1)
            continue
        break
    start = _trim_leading_space_and_variation_index(text, 0, end)
    while start < end and text[start] in _LEADING_PAUSE_OPENERS:
        start = _trim_leading_space_and_variation_index(text, start + 1, end)
    return any(is_pause_punctuation_at(text, i) for i in range(start, end))


def span_is_pause_punctuation(text: str, start: int, end: int) -> bool:
    """Return True if text[start:end] is a non-word token containing pause-causing punctuation."""
    clampedStart = max(0, min(len(text), int(start)))
    clampedEnd = max(clampedStart, min(len(text), int(end)))
    if clampedStart >= clampedEnd:
        return False
    hasPausePunct = False
    for index in range(clampedStart, clampedEnd):
        ch = text[index]
        if _is_word_character(ch):
            return False
        if not hasPausePunct and is_pause_punctuation_at(text, index):
            hasPausePunct = True
    return hasPausePunct


def mark_starts_pause_punctuation(text: str, charIndex: int) -> tuple[bool, int]:
    """Return (isPausePunctuation, spanEnd) for the token beginning at *charIndex* in *text*."""
    textLen = len(text)
    if charIndex < 0 or charIndex >= textLen:
        return False, max(0, min(textLen, charIndex))
    if _is_word_character(text[charIndex]):
        return False, charIndex
    spanEnd = charIndex
    while spanEnd < textLen and not _is_word_character(text[spanEnd]):
        spanEnd += 1
    return span_is_pause_punctuation(text, charIndex, spanEnd), spanEnd


def mark_is_non_word_continuation(text: str, charIndex: int) -> bool:
    """Return True if *charIndex* begins a non-word token that should not close an open punctuation pause."""
    if charIndex < 0 or charIndex >= len(text):
        return False
    return not _is_word_character(text[charIndex])


DEFAULT_TEXT_SEGMENTER = TextSegmenter()
