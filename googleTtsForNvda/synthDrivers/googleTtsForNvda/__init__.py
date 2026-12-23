from __future__ import annotations

import bisect
import functools
import inspect
import math
import queue
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, nullcontext, suppress
from typing import Any

import addonHandler
import config
import globalVars
import nvwave
import synthDriverHandler
import wx

try:
    import speechDictHandler
except ImportError:
    speechDictHandler = None  # type: ignore[assignment]
from autoSettingsUtils.driverSetting import DriverSetting
from autoSettingsUtils.utils import StringParameterInfo
from nvwave import WavePlayer
from speech.commands import (
    BreakCommand,
    CharacterModeCommand,
    IndexCommand,
    LangChangeCommand,
    PhonemeCommand,
    PitchCommand,
    RateCommand,
    VolumeCommand,
)
from synthDriverHandler import VoiceInfo, synthDoneSpeaking, synthIndexReached

from . import audio_math, language_detector, language_utils, standby, voice_store
from .bridge import (
    SAMPLE_RATE,
    CdpCancelled,
    CdpError,
    ChromeTtsBridge,
    edge_webview2_blocks_effective_runtime,
    ensure_config_spec,
    no_browser_runtime_message,
)
from .catalog import ENGINE_VERSION, EngineLibraryError, VoiceCatalog, engine_library_error_message
from .language_profiles import (
    LANGUAGE_WORD_RE as _LANGUAGE_WORD_RE,
)
from .language_profiles import (
    has_language_words as _has_language_words,
)
from .language_profiles import (
    language_token_signal as _language_token_signal,
)
from .language_profiles import (
    normalize_mathematical_alphanumeric as _normalize_mathematical_alphanumeric,
)
from .language_utils import get_nvda_logger, is_debug_for_synth_driver
from .speech_processing import (
    DEFAULT_TEXT_SEGMENTER as _TEXT_SEGMENTER,
)
from .speech_processing import (
    LIVE_MULTI_SEGMENT_LEAD_MS,
    SHORT_CACHE_MAX_CHARS,
    SHORT_CACHE_MAX_HIDDEN_SEGMENTS,
    PcmLeadBuffer,
    create_pcm_silence_shortener,
    effective_chrome_rate,
    interpolate_byte_offset,
    is_complete_speech_result,
    is_pause_punctuation_at,
    keep_silence_ms_for_rate,
    mark_is_non_word_continuation,
    mark_starts_pause_punctuation,
    min_pause_trigger_ms_for_rate,
    pause_silence_noise_floor,
    segment_audio_cache_key,
    short_audio_cache_key,
    text_has_internal_pause_punctuation,
)
from .speech_processing import (
    PAUSE_MODE_DO_NOT_SHORTEN as _PAUSE_MODE_DO_NOT_SHORTEN,
)
from .speech_processing import (
    PAUSE_MODE_SHORTEN_ALL as _PAUSE_MODE_SHORTEN_ALL,
)
from .speech_processing import (
    PAUSE_MODE_SHORTEN_END_ONLY as _PAUSE_MODE_SHORTEN_END_ONLY,
)
from .speech_processing import (
    pcm_has_audible_sample as _pcm_has_audible_sample,
)

log = get_nvda_logger()

addonHandler.initTranslation()


_SHORT_CACHE_MAX_ITEMS = 4096
_SHORT_CACHE_MAX_BYTES = 150 * 1024 * 1024
_SHORT_CACHE_STATS_LOG_INTERVAL = 256
_GOOGLE_TTS_LANG_CHANGE_ATTR = language_detector.GOOGLE_TTS_LANG_CHANGE_ATTR
_MISSING_GOOGLE_TTS_LANGUAGE = language_detector.MISSING_GOOGLE_TTS_LANGUAGE
_SpeechRequest = tuple[list[Any], str, int, bool, int, int, str, threading.Event]
_IndexMarker = tuple[Any, int]
_PRELOAD_RESUME_DELAY_SECONDS = 0.15
_VOICE_WARMUP_TEXT = standby._VOICE_WARMUP_TEXT
_AUTO_LANGUAGE_NOTICE_ID = "notice"
_AUTO_DETECT_MIN_SCORE = 2
_AUTO_DETECT_MIN_MARGIN = 1
_PREFETCH_MAX_CHARS = 200
_PREFETCH_MAX_QUEUED = 4
_PREFETCH_STALE_SECONDS = 15.0
_PREFETCH_CANCEL_WAIT_SECONDS = 0.5
_SPEECH_COMMANDS_MODULE: Any = sys.modules.get("speech.commands")


def _speech_command_types() -> tuple[Any, Any, Any, Any, Any]:
    commandsMod = sys.modules.get("speech.commands") or _SPEECH_COMMANDS_MODULE
    if commandsMod is None:
        with suppress(Exception):
            from speech import commands as commandsMod
    return (
        getattr(commandsMod, "EndUtteranceCommand", None),
        getattr(commandsMod, "ConfigProfileTriggerCommand", None),
        getattr(commandsMod, "BaseCallbackCommand", None),
        getattr(commandsMod, "_CancellableSpeechCommand", None),
        getattr(commandsMod, "SuppressUnicodeNormalizationCommand", None),
    )


def _is_cancellable_command_cancelled(cmd: Any) -> bool:
    """Read cancellation status without invoking NVDA's main-thread COM property getter."""
    if isinstance(getattr(type(cmd), "isCancelled", None), property):
        return bool(getattr(cmd, "_isCancelled", False))
    return bool(getattr(cmd, "isCancelled", False))


def _is_default_synth_param(cmd: Any) -> bool:
    if isinstance(cmd, language_detector.GoogleTtsProfileLangCommand):
        return not getattr(cmd, "lang", None)
    if isinstance(cmd, LangChangeCommand):
        return getattr(cmd, "lang", None) is None
    if isinstance(cmd, CharacterModeCommand):
        return not getattr(cmd, "state", False)
    if isinstance(cmd, (RateCommand, PitchCommand, VolumeCommand)):
        return SynthDriver._is_prosody_reset_command(cmd)
    isDefault = getattr(cmd, "isDefault", None)
    return bool(isDefault) if isDefault is not None else False


def _speech_manager_should_switch_voice() -> Callable[[], bool] | None:
    managerMod = sys.modules.get("speech.manager")
    if managerMod is None:
        with suppress(Exception):
            from speech import manager as managerMod
    fn = getattr(managerMod, "shouldSwitchVoice", None)
    return fn if callable(fn) else None


class ReadOnlyTextDriverSetting(DriverSetting):
    """Marker setting rendered as a read-only edit field by the global plugin."""

    readOnlyText = True


_break_rate_factor = audio_math.break_rate_factor


_PENDING_POST_STARTUP_HANDLERS: set[Callable[..., Any]] = set()
_call_compat = language_utils.call_compat
_IMPORTED_WAVE_PLAYER = WavePlayer


def _wave_player_class() -> Any:
    if WavePlayer is not _IMPORTED_WAVE_PLAYER:
        return WavePlayer
    return getattr(nvwave, "WavePlayer", WavePlayer)


def _user_friendly_runtime_error_message(error: BaseException) -> str:
    """Return a localized user-facing message for speech/browser runtime errors."""
    if isinstance(error, CdpError):
        message = str(error).strip()
        if message:
            return message
    return _("Google TTS For NVDA could not start speech in the Chromium browser runtime.")


def _show_message_box(
    message: str,
    caption: str,
    style: int,
    parent: Any = None,
) -> int:
    """Display a modal message box across NVDA 2024–2027."""
    try:
        from globalPlugins.googleTtsForNvda.uiUtils import show_message_box

        return int(show_message_box(message, caption, style, parent))
    except Exception:
        return language_utils.show_message_box(message, caption, style, parent)


def _is_debug_for_synth_driver() -> bool:
    return is_debug_for_synth_driver(
        sys.modules.get("synthDriverHandler") or synthDriverHandler,
        sys.modules.get("config") or config,
    )


class _CheckpointTracker:
    """Track charOffset -> post-shortening byteOffset checkpoints across raw PCM chunks."""

    __slots__ = ("enabled", "pending", "checkpoints")

    def __init__(self, *, enabled: bool, initial: list[tuple[int, int]] | None = None) -> None:
        self.enabled = enabled
        self.pending: list[tuple[int, int]] = []
        self.checkpoints: list[tuple[int, int]] = list(initial) if (enabled and initial) else []

    def record(self, cpChar: int, cpByte: int) -> None:
        if not self.enabled or cpChar < 0:
            return
        if self.checkpoints and self.checkpoints[-1][0] == cpChar:
            return
        self.checkpoints.append((cpChar, cpByte))

    def next_due_sample(self, sampleLimit: int) -> int | None:
        if self.pending and self.pending[0][0] <= sampleLimit:
            return self.pending[0][0]
        return None

    def advance_up_to(self, sampleLimit: int, currentBytes: int) -> None:
        while self.pending and self.pending[0][0] <= sampleLimit:
            _cpSample, cpChar = self.pending.pop(0)
            self.record(cpChar, currentBytes)

    def note_mark(self, charOffset: int, sampleOffset: int, rawSamplesReceived: int, currentBytes: int) -> None:
        if not self.enabled:
            return
        if sampleOffset <= rawSamplesReceived:
            self.record(charOffset, currentBytes)
        else:
            bisect.insort(self.pending, (sampleOffset, charOffset))


class _SyncedIndexDispatcher:
    """Dispatch PCM chunks and NVDA synthIndexReached callbacks in playback order."""

    def __init__(self, driver: SynthDriver, cancelEvent: threading.Event) -> None:
        self._driver = driver
        self._cancelEvent = cancelEvent
        self._lastFeedState: dict[str, Any] | None = None
        self._deferredUntilAudio: list[Any] = []
        self._hasFedAudio: bool = False

    def _can_notify(self) -> bool:
        return not self._cancelEvent.is_set() and not self._driver._is_shutting_down()

    def _fire_now(self, indexes: list[Any]) -> None:
        for index in indexes:
            if not self._can_notify():
                return
            synthIndexReached.notify(synth=self._driver, index=index)

    def notify_after_previous_audio(self, indexes: list[Any], *, deferIfEmpty: bool = False) -> None:
        if not indexes or not self._can_notify():
            return
        if self._lastFeedState is None:
            player = self._driver._current_player()
            if deferIfEmpty and self._driver._player_feed_supports_on_done(player):
                self._deferredUntilAudio.extend(indexes)
                return
            if not self._driver._wait_if_paused(self._cancelEvent):
                return
            self._fire_now(indexes)
            return
        state = self._lastFeedState
        notifyImmediately = False
        with state["lock"]:
            if state["done"]:
                notifyImmediately = True
            else:
                state["indexes"].extend(indexes)
        if notifyImmediately:
            if not self._driver._wait_if_paused(self._cancelEvent):
                return
            self._fire_now(indexes)

    def feed(self, pcm: bytes, dueIndexes: list[Any] | tuple[Any, ...] = ()) -> None:
        pending = list(dueIndexes)
        if not pcm:
            self.notify_after_previous_audio(pending, deferIfEmpty=not self._hasFedAudio)
            return
        self._hasFedAudio = True
        if self._deferredUntilAudio:
            pending = self._deferredUntilAudio + pending
            self._deferredUntilAudio = []
        if not self._can_notify():
            return
        player = self._driver._current_player()
        if not self._driver._player_feed_supports_on_done(player):
            self._driver._feed_audio(pcm)
            if pending:
                if not self._driver._wait_if_paused(self._cancelEvent):
                    return
                self._fire_now(pending)
            return

        state: dict[str, Any] = {
            "lock": threading.Lock(),
            "done": False,
            "indexes": pending,
        }

        def on_chunk_done() -> None:
            try:
                while True:
                    with state["lock"]:
                        if not state["indexes"]:
                            state["done"] = True
                            return
                        toNotify = list(state["indexes"])
                        state["indexes"].clear()
                    self._fire_now(toNotify)
            finally:
                self._driver._unregister_pending_feed_callback(on_chunk_done)

        self._lastFeedState = state
        queued = self._driver._feed_audio(pcm, onDone=on_chunk_done)
        if not queued:
            if self._lastFeedState is state:
                self._lastFeedState = None
            on_chunk_done()

    def flush_remaining(self, indexes: list[Any]) -> None:
        if self._deferredUntilAudio:
            allPending = self._deferredUntilAudio + list(indexes)
            self._deferredUntilAudio = []
        else:
            allPending = list(indexes)
        self.notify_after_previous_audio(allPending, deferIfEmpty=False)


class SynthDriver(synthDriverHandler.SynthDriver):
    name = "googleTtsForNvda"
    description = _("Google TTS For NVDA")
    _PAUSE_MODE_SETTING = DriverSetting(
        "pauseMode",
        _("&Pauses"),
        defaultVal=_PAUSE_MODE_DO_NOT_SHORTEN,
    )
    _AUTO_LANGUAGE_PAUSE_MODE_SETTING = DriverSetting(
        "pauseMode",
        _PAUSE_MODE_SETTING.displayNameWithAccelerator,
        availableInSettingsRing=True,
        defaultVal=_PAUSE_MODE_DO_NOT_SHORTEN,
    )
    _STANDARD_SUPPORTED_SETTINGS = (
        synthDriverHandler.SynthDriver.VoiceSetting(),
        synthDriverHandler.SynthDriver.VariantSetting(),
        synthDriverHandler.SynthDriver.RateSetting(),
        synthDriverHandler.SynthDriver.RateBoostSetting(),
        synthDriverHandler.SynthDriver.PitchSetting(),
        synthDriverHandler.SynthDriver.VolumeSetting(),
        _PAUSE_MODE_SETTING,
    )
    _pauseModes = OrderedDict(
        (
            (_PAUSE_MODE_DO_NOT_SHORTEN, StringParameterInfo(_PAUSE_MODE_DO_NOT_SHORTEN, _("Do not shorten"))),
            (
                _PAUSE_MODE_SHORTEN_END_ONLY,
                StringParameterInfo(_PAUSE_MODE_SHORTEN_END_ONLY, _("Shorten at end of text only")),
            ),
            (_PAUSE_MODE_SHORTEN_ALL, StringParameterInfo(_PAUSE_MODE_SHORTEN_ALL, _("Shorten all pauses"))),
        )
    )
    _AUTO_LANGUAGE_NOTICE_SETTING = ReadOnlyTextDriverSetting(
        _AUTO_LANGUAGE_NOTICE_ID,
        _("Automatic language profiles status"),
        availableInSettingsRing=False,
        useConfig=False,
        defaultVal=_AUTO_LANGUAGE_NOTICE_ID,
    )
    supportedCommands = {
        BreakCommand,
        CharacterModeCommand,
        IndexCommand,
        LangChangeCommand,
        language_detector.GoogleTtsProfileLangCommand,
        PhonemeCommand,
        RateCommand,
        PitchCommand,
        VolumeCommand,
    }
    supportedNotifications = {synthIndexReached, synthDoneSpeaking}
    cachePropertiesByDefault = False

    @property
    def supportedSettings(self) -> tuple[Any, ...]:
        if self._auto_language_detection_enabled():
            return (self._AUTO_LANGUAGE_NOTICE_SETTING, self._AUTO_LANGUAGE_PAUSE_MODE_SETTING)
        return self._STANDARD_SUPPORTED_SETTINGS

    def getConfigSpec(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        getSpecForSettings = getattr(self, "_getConfigSpecForSettings", None)
        if callable(getSpecForSettings):
            return dict(_call_compat(getSpecForSettings, self._STANDARD_SUPPORTED_SETTINGS, *args, **kwargs))
        superGetSpec = getattr(super(), "getConfigSpec", None)
        if callable(superGetSpec):
            return dict(_call_compat(superGetSpec, *args, **kwargs))
        return {
            setting.id: getattr(setting, "configSpec", f"string(default={getattr(setting, 'defaultVal', None)})")
            for setting in self._STANDARD_SUPPORTED_SETTINGS
            if getattr(setting, "useConfig", True)
        }

    def _get_initialSettingsRingSetting(self, *args: Any, **kwargs: Any) -> int | None:
        ringSettings = [s for s in self.supportedSettings if getattr(s, "availableInSettingsRing", False)]
        for index, setting in enumerate(ringSettings):
            if getattr(setting, "id", None) == "rate":
                return index
        return 0 if ringSettings else None

    def isSupported(self, settingID: str, *args: Any, **kwargs: Any) -> bool:
        # Always report voice support so NVDA's loadSettings() initializes the
        # active voice instead of calling changeVoice(self, None) when
        # Automatic Language Profiles hides voice controls from supportedSettings.
        if settingID == "voice":
            return True
        return bool(_call_compat(super().isSupported, settingID, *args, **kwargs))

    def languageIsSupported(self, lang: str | None = None, *args: Any, **kwargs: Any) -> bool:
        if lang is None:
            return True
        if self._auto_language_detection_enabled():
            candidates = self._auto_language_candidates()
            if candidates:
                return bool(self._auto_language_candidate_for_language(lang, candidates))
        return bool(self._speakers_for_language(lang))

    @classmethod
    def check(cls, *args: Any, **kwargs: Any) -> bool:
        # Keep the driver visible; runtime dependencies are validated when selected.
        return True

    @staticmethod
    def _schedule_ui_callback(func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        getApp = getattr(wx, "GetApp", None)
        if not callable(getApp) or getApp() is not None:
            wx.CallAfter(func, *args, **kwargs)
            return
        try:
            import core

            postNvdaStartup = getattr(core, "postNvdaStartup", None)
            register = getattr(postNvdaStartup, "register", None)
            unregister = getattr(postNvdaStartup, "unregister", None)
            if callable(register):

                def _on_post_startup(*_eventArgs: Any, **_eventKwargs: Any) -> None:
                    _PENDING_POST_STARTUP_HANDLERS.discard(_on_post_startup)
                    if callable(unregister):
                        with suppress(Exception):
                            unregister(_on_post_startup)
                    wx.CallAfter(func, *args, **kwargs)

                # Hold a strong reference because NVDA's HandlerRegistrar only stores weakrefs.
                _PENDING_POST_STARTUP_HANDLERS.add(_on_post_startup)
                try:
                    register(_on_post_startup)
                except Exception:
                    _PENDING_POST_STARTUP_HANDLERS.discard(_on_post_startup)
                    raise
                return
        except Exception:
            log.debug("Could not defer Google TTS UI callback until postNvdaStartup.", exc_info=True)
        with suppress(Exception):
            wx.CallAfter(func, *args, **kwargs)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        _call_compat(super().__init__, *args, **kwargs)
        ensure_config_spec()
        try:
            fullCatalog = VoiceCatalog.load()
        except EngineLibraryError as exc:
            self._schedule_ui_callback(self._show_engine_library_error, exc)
            raise RuntimeError(self._engine_library_error_message(exc)) from exc
        installedPackages = voice_store.installed_packages(fullCatalog)
        if not installedPackages:
            # Defer UI until after this constructor aborts so synth startup is
            # not blocked by a modal dialog waiting for user input.
            self._schedule_ui_callback(self._prompt_for_voice_install)
            raise RuntimeError(
                _(
                    "No Google TTS For NVDA voice packages are installed. "
                    "Open Google TTS Voice Manager to download a voice package."
                )
            )
        self.catalog = VoiceCatalog(installedPackages)
        if not self.catalog.speakers:
            self._schedule_ui_callback(self._prompt_for_voice_install, None, True)
            raise RuntimeError(
                _(
                    "The installed Google TTS For NVDA voice packages do not include any voices this engine can use. "
                    "Open Google TTS Voice Manager to install another voice package."
                )
            )
        if edge_webview2_blocks_effective_runtime():
            self._schedule_ui_callback(self._prompt_for_edge_webview2_install)
            raise RuntimeError(
                _(
                    "Microsoft Edge WebView2 Runtime was not found. "
                    "Install it before using Microsoft Edge as the Google TTS For NVDA Chromium browser runtime."
                )
            )
        if ChromeTtsBridge.find_browser() is None:
            self._schedule_ui_callback(self._show_missing_chrome_error)
            raise RuntimeError(no_browser_runtime_message())
        self._speakersByLanguage = self.catalog.voices_by_language()
        self._speakersByPackage = self._build_speakers_by_package()
        self._speakerVoiceInfos = self._build_speaker_voice_infos()
        self._variantsByLanguage: dict[str, OrderedDict[str, VoiceInfo]] = {}
        self._availableVoices = self._build_available_voices()
        self._store_available_languages(set(self._speakersByLanguage))
        self._playerLock = threading.RLock()
        # Serialize WavePlayer stream writes (feed/sync/idle/recreate) separately from
        # _playerLock so cancel()/pause() can still invoke stop()/pause() without blocking.
        self._playerFeedLock = threading.RLock()
        self._pendingFeedCallbacksLock = threading.Lock()
        self._pendingFeedCallbacks: list[tuple[Callable[[], None], Any]] = []
        self._pauseResumeEvent = threading.Event()
        self._pauseResumeEvent.set()
        self._catalogLock = threading.RLock()
        self._warmupLock = threading.Lock()
        self._playerOutputDevice = self._current_output_device()
        self._player: WavePlayer | None = self._open_wave_player(self._playerOutputDevice)
        self._bridge = standby.claim_bridge(self.catalog) or ChromeTtsBridge(self.catalog)
        self._speechCondition = threading.Condition()
        self._speechQueue: deque[_SpeechRequest] = deque()
        self._activeCancelEvent: threading.Event | None = None
        self._shutdownEvent = threading.Event()
        self._fallbackTriggered = False
        self._consecutiveRuntimeErrors = 0
        self._cacheLock = threading.RLock()
        self._shortAudioCache: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
        self._shortAudioTimepointsCache: dict[tuple[Any, ...], tuple[tuple[int, int], ...]] = {}
        self._shortAudioCacheBytes = 0
        self._shortAudioCacheHits = 0
        self._shortAudioCacheMisses = 0
        self._shortAudioCacheEvictions = 0
        self._shortAudioCacheEpoch = 0
        self._prefetchCondition = threading.Condition()
        self._prefetchQueue: deque[dict[str, Any]] = deque()
        self._prefetchGeneration = 0
        self._liveBridgeSpeaking = False
        self._liveSpeakingCacheKey: tuple[Any, ...] | None = None
        self._activePrefetchKey: tuple[Any, ...] | None = None
        self._activePrefetchCancel: threading.Event | None = None
        self._activePrefetchDone: threading.Event | None = None
        self._prefetchThread: threading.Thread | None = None
        self._speechQueuedHandler: Callable[..., Any] | None = None
        self._speechQueuedExtension: Any = None
        self._speechManagerFallbackPatch: tuple[Any, Any, Any, list[bool], bool, list[SynthDriver | None]] | None = None
        self._audioChunksSinceDeviceCheck = 0
        self._worker = threading.Thread(
            name="googleTtsForNvda.speech",
            target=self._speech_loop,
            daemon=True,
        )
        self._worker.start()
        self.__voice = self._initial_voice()
        self.__variant = self._initial_variant(self.__voice)
        self._availableVariants = self._build_available_variants(self.__voice)
        self._rate = 50
        self._rateBoost = False
        self._pitch = 50
        self._volume = 100
        self._pauseMode = _PAUSE_MODE_DO_NOT_SHORTEN
        self._lastAutoLanguageMode: bool | None = self._auto_language_detection_enabled()
        self._isPaused = False
        self._warmupThread: threading.Thread | None = None
        self._warmupThreads: set[threading.Thread] = set()
        self._warmupCancelEvent = threading.Event()
        self._register_speech_queued_hook()
        self._warm_current_voice_async(delay=_PRELOAD_RESUME_DELAY_SECONDS)
        log.info(
            "Loaded Google TTS synth driver (engine %s, %d installed voice packages, %d languages).",
            ENGINE_VERSION,
            len(self.catalog.packages),
            len(self._speakersByLanguage),
        )

    def _player_lock(self) -> threading.RLock | AbstractContextManager[Any]:
        lock = getattr(self, "_playerLock", None)
        return lock if lock is not None else nullcontext()

    def _player_feed_lock(self) -> threading.RLock | AbstractContextManager[Any]:
        lock = getattr(self, "_playerFeedLock", None)
        return lock if lock is not None else nullcontext()

    def _catalog_lock(self) -> threading.RLock | AbstractContextManager[Any]:
        lock = getattr(self, "_catalogLock", None)
        return lock if lock is not None else nullcontext()

    def _warmup_lock(self) -> threading.Lock | AbstractContextManager[Any]:
        lock = getattr(self, "_warmupLock", None)
        return lock if lock is not None else nullcontext()

    def _is_shutting_down(self) -> bool:
        shutdownEvent = getattr(self, "_shutdownEvent", None)
        return shutdownEvent is not None and shutdownEvent.is_set()

    def _current_player(self) -> Any:
        with self._player_lock():
            return getattr(self, "_player", None)

    @staticmethod
    def _is_secure_mode() -> bool:
        try:
            return bool(getattr(getattr(globalVars, "appArgs", None), "secure", False))
        except Exception:
            return False

    _NON_BLOCKING_MODAL_DIALOG_NAMES = (
        "SettingsDialog",
        "SynthesizerDialog",
        "SynthesizerSelectionDialog",
        "VoiceManagerDialog",
    )

    def _has_blocking_modal_dialog(self) -> bool:
        for win in wx.GetTopLevelWindows():
            try:
                if not win.IsShown():
                    continue
                clsName = win.__class__.__name__
                # Wait if there is an active MessageDialog (NVDA error dialog)
                # or any modal dialog other than settings/voice manager dialogs.
                if "MessageDialog" in clsName:
                    return True
                if isinstance(win, wx.Dialog) and getattr(win, "IsModal", lambda: False)():
                    if not any(known in clsName for known in self._NON_BLOCKING_MODAL_DIALOG_NAMES):
                        return True
            except RuntimeError:
                continue
        return False

    def _run_prompt_when_modal_dialogs_clear(
        self,
        callback: Callable[[], None],
        retries: int = 200,
    ) -> None:
        if self._is_secure_mode():
            return

        def prompt_when_ready(remaining: int = retries) -> None:
            if remaining <= 0 or self._is_secure_mode():
                return
            try:
                import core

                if getattr(core, "_hasShutdownBeenTriggered", False):
                    return
            except Exception:
                pass
            if self._has_blocking_modal_dialog():
                wx.CallLater(150, prompt_when_ready, remaining - 1)
                return
            callback()

        # Start checking after 250ms to allow NVDA to catch the RuntimeError,
        # restore the fallback synthesizer, and display its own warning message box.
        wx.CallLater(250, prompt_when_ready)

    def _schedule_plugin_prompt(self, showPrompt: Callable[[], None], errorLogMessage: str) -> None:
        def _show_prompt() -> None:
            try:
                showPrompt()
            except Exception:
                log.exception(errorLogMessage)

        self._run_prompt_when_modal_dialogs_clear(_show_prompt)

    def _prompt_for_voice_install(self, message: str | None = None, unusable: bool = False) -> None:
        # Fallback for direct synth-driver loads when the global plugin did
        # not intercept synth selection before this constructor was reached.
        def _open_prompt() -> None:
            from globalPlugins.googleTtsForNvda import show_missing_voices_prompt

            show_missing_voices_prompt(message, unusable=unusable)

        self._schedule_plugin_prompt(_open_prompt, "Could not show Google TTS voice install prompt.")

    def _prompt_for_edge_webview2_install(self) -> None:
        def _open_prompt() -> None:
            from globalPlugins.googleTtsForNvda import show_edge_webview2_prompt

            show_edge_webview2_prompt()

        self._schedule_plugin_prompt(_open_prompt, "Could not show Microsoft Edge WebView2 Runtime prompt.")

    def _engine_library_error_message(self, error: EngineLibraryError) -> str:
        return engine_library_error_message(error)

    def _show_runtime_error_message(self, message: str) -> None:
        try:
            from globalPlugins.googleTtsForNvda.uiUtils import show_runtime_error_dialog

            show_runtime_error_dialog(message)
        except Exception:
            try:
                _show_message_box(
                    message,
                    _("Google TTS For NVDA"),
                    wx.OK | wx.ICON_ERROR,
                )
            except Exception:
                log.exception("Could not show Google TTS runtime error dialog.")

    def _show_engine_library_error(self, error: EngineLibraryError) -> None:
        log.error("Google TTS WASM TTS Engine error: %s", error.technicalDetail)
        self._show_runtime_error_message(self._engine_library_error_message(error))

    def _show_missing_chrome_error(self) -> None:
        self._show_runtime_error_message(no_browser_runtime_message())

    def _trigger_fatal_fallback_async(self, message: str) -> None:
        getApp = getattr(wx, "GetApp", None)
        callAfter = getattr(wx, "CallAfter", None)
        if callable(callAfter) and (not callable(getApp) or getApp() is not None):
            try:
                callAfter(self._trigger_fatal_fallback, message)
                return
            except Exception:
                pass
        self._trigger_fatal_fallback(message)

    def _trigger_fatal_fallback(self, message: str) -> None:
        if self._fallbackTriggered or self._shutdownEvent.is_set():
            return
        self._fallbackTriggered = True
        log.error("Google TTS encountered a fatal runtime error: %s", message)
        with self._speechCondition:
            self._speechQueue.clear()
        try:
            self.cancel()
        except Exception:
            log.debugWarning("Could not cancel Google TTS speech before fallback.", exc_info=True)

        try:
            import synthDriverHandler

            isMain = getattr(wx, "IsMainThread", None)
            getApp = getattr(wx, "GetApp", None)
            if (
                callable(isMain)
                and not isMain()
                and callable(getApp)
                and getApp() is not None
                and callable(getattr(wx, "CallAfter", None))
            ):
                wx.CallAfter(_call_compat, synthDriverHandler.findAndSetNextSynth, self.name)
            else:
                _call_compat(synthDriverHandler.findAndSetNextSynth, self.name)
        except Exception:
            log.exception("Could not switch to NVDA fallback synthesizer.")

        try:
            from globalPlugins.googleTtsForNvda.uiUtils import show_runtime_error_dialog

            show_runtime_error_dialog(message=message, delayMs=150)
        except Exception:

            def show_dialog() -> None:
                try:
                    _show_message_box(
                        message or _("Google TTS For NVDA could not start speech in the Chromium browser runtime."),
                        _("Google TTS For NVDA"),
                        wx.OK | wx.ICON_ERROR,
                    )
                except Exception:
                    log.exception("Could not show Google TTS fatal error dialog.")

            try:
                self._schedule_ui_callback(lambda: wx.CallLater(150, show_dialog))
            except Exception:
                show_dialog()

    def terminate(self, *args: Any, **kwargs: Any) -> None:
        with suppress(Exception):
            self._unregister_speech_queued_hook()
        with self._warmup_lock():
            self._shutdownEvent.set()
            with suppress(Exception):
                self._warmupCancelEvent.set()
        self._cancel_prefetch(clearQueue=True, notify=True)
        self.cancel()
        with self._speechCondition:
            self._speechCondition.notify_all()
        threadsToJoin: list[threading.Thread] = []
        workerThread = getattr(self, "_worker", None)
        if isinstance(workerThread, threading.Thread):
            threadsToJoin.append(workerThread)
        prefetchThread = getattr(self, "_prefetchThread", None)
        if isinstance(prefetchThread, threading.Thread):
            threadsToJoin.append(prefetchThread)
        with self._warmup_lock():
            warmupThreads = list(getattr(self, "_warmupThreads", ()))
            latestWarmup = getattr(self, "_warmupThread", None)
            if isinstance(latestWarmup, threading.Thread) and latestWarmup not in warmupThreads:
                warmupThreads.append(latestWarmup)
        threadsToJoin.extend(warmupThreads)
        currentThread = threading.current_thread()
        for thread in threadsToJoin:
            if thread is not currentThread and thread.is_alive():
                thread.join(timeout=1.5)
        bridgeReusable = self._bridge_safe_for_standby_release()
        bridgeReleased = False
        releaseFailed = False
        if bridgeReusable:
            try:
                bridgeReleased = standby.release_synth_bridge(self._bridge, self.catalog)
            except Exception:
                releaseFailed = True
                log.debugWarning("Could not release idle Google TTS browser runtime to standby.", exc_info=True)
        if not bridgeReleased:
            with suppress(Exception):
                self._bridge.terminate()
            if not bridgeReusable or releaseFailed or not standby.keep_browser_runtime_ready_enabled():
                reason = (
                    "Google TTS synth released a busy browser runtime"
                    if not bridgeReusable
                    else "Google TTS synth could not release its browser runtime to standby"
                )
            else:
                reason = "Google TTS synth could not hand off its browser runtime to standby"
            with suppress(Exception):
                standby.release_synth_without_bridge(reason)
        with self._player_lock():
            player = getattr(self, "_player", None)
            self._player = None
        if player is not None:
            with suppress(Exception):
                player.close()
        with suppress(Exception):
            self._clear_short_audio_cache()
        superTerminate = getattr(super(), "terminate", None)
        if callable(superTerminate):
            try:
                _call_compat(superTerminate, *args, **kwargs)
            except Exception:
                log.debugWarning("Could not terminate base SynthDriver cleanly.", exc_info=True)

    def _bridge_safe_for_standby_release(self) -> bool:
        workerThread = getattr(self, "_worker", None)
        if workerThread is not None and workerThread.is_alive():
            return False
        prefetchThread = getattr(self, "_prefetchThread", None)
        if prefetchThread is not None and prefetchThread.is_alive():
            return False
        with self._warmup_lock():
            warmupThread = getattr(self, "_warmupThread", None)
            if warmupThread is not None and warmupThread.is_alive():
                return False
            if any(thread.is_alive() for thread in getattr(self, "_warmupThreads", ())):
                return False
        if not self._bridge.safe_for_standby_release():
            return False
        with self._speechCondition:
            return self._activeCancelEvent is None and not self._speechQueue

    def speak(self, speechSequence: list[Any], *args: Any, **kwargs: Any) -> None:
        sequence = list(speechSequence)
        cancelEvent = threading.Event()
        voice = self._current_speaker_id()
        rate = self._rate
        rateBoost = self._rateBoost
        pitch = self._pitch
        volume = self._volume
        pauseMode = self._pauseMode
        with self._speechCondition:
            if self._shutdownEvent.is_set():
                return
            self._speechQueue.append((sequence, voice, rate, rateBoost, pitch, volume, pauseMode, cancelEvent))
            self._speechCondition.notify()
        with self._warmup_lock(), suppress(Exception):
            self._warmupCancelEvent.set()

    def _pause_resume_event(self) -> threading.Event:
        event = getattr(self, "_pauseResumeEvent", None)
        if event is None:
            event = threading.Event()
            event.set()
            self._pauseResumeEvent = event
        return event

    def cancel(self, *args: Any, **kwargs: Any) -> None:
        with self._player_lock():
            self._isPaused = False
            self._pause_resume_event().set()
        self._cancel_prefetch(clearQueue=True, notify=True)
        with self._speechCondition:
            if self._activeCancelEvent is not None:
                self._activeCancelEvent.set()
            for request in self._speechQueue:
                request[-1].set()
            self._speechQueue.clear()
            self._speechCondition.notify_all()
        with suppress(Exception):
            self._bridge.cancel_current()
        player = self._current_player()
        if player is not None:
            with suppress(Exception):
                player.stop()
        self._clear_pending_feed_callbacks()

    def pause(self, switch: bool, *args: Any, **kwargs: Any) -> None:
        paused = bool(switch)
        with self._player_lock():
            self._isPaused = paused
            pauseEvent = self._pause_resume_event()
            if paused:
                pauseEvent.clear()
            else:
                pauseEvent.set()
            player = getattr(self, "_player", None)
            if player is not None:
                with suppress(Exception):
                    player.pause(paused)
        if paused:
            self._cancel_prefetch(clearQueue=False, notify=False)
        else:
            cond = getattr(self, "_prefetchCondition", None)
            if cond is not None:
                with cond:
                    cond.notify_all()

    def _current_output_device(self) -> str:
        for section in ("audio", "speech"):
            try:
                return str(config.conf[section]["outputDevice"])
            except Exception:
                continue
        return self._default_output_device()

    def _default_output_device(self) -> str:
        try:
            return str(config.conf.getConfigValidation(("audio", "outputDevice")).default)
        except Exception:
            pass
        try:
            return str(config.conf.getConfigValidation(("speech", "outputDevice")).default)
        except Exception:
            return getattr(_wave_player_class(), "DEFAULT_DEVICE_KEY", "default")

    def _audio_device_error(self) -> bool:
        for apiName in ("isInError", "audioDeviceError"):
            audioDeviceError = getattr(nvwave, apiName, None)
            if not callable(audioDeviceError):
                continue
            try:
                return bool(audioDeviceError())
            except Exception:
                log.debugWarning(
                    "Could not query NVDA audio device error state via %s.",
                    apiName,
                    exc_info=True,
                )
        return False

    def _create_wave_player(self, outputDevice: str, *args: Any, **kwargs: Any) -> WavePlayer:
        playerKwargs: dict[str, Any] = {
            "channels": 1,
            "samplesPerSec": SAMPLE_RATE,
            "bitsPerSample": 16,
            "outputDevice": outputDevice,
            "wantDucking": True,
        }
        speechPurpose = getattr(getattr(nvwave, "AudioPurpose", None), "SPEECH", None)
        if speechPurpose is not None:
            playerKwargs["purpose"] = speechPurpose
        playerKwargs.update(kwargs)
        wavePlayerCls = _wave_player_class()
        try:
            return _call_compat(wavePlayerCls, *args, **playerKwargs)
        except TypeError:
            coreKwargs = {key: value for key, value in playerKwargs.items() if key not in ("wantDucking", "purpose")}
            try:
                return _call_compat(wavePlayerCls, *args, **coreKwargs)
            except TypeError:
                fallbackKwargs = {key: value for key, value in coreKwargs.items() if key != "outputDevice"}
                try:
                    return _call_compat(wavePlayerCls, *args, **fallbackKwargs)
                except TypeError:
                    return _call_compat(wavePlayerCls, 1, SAMPLE_RATE, 16)

    def _open_wave_player(self, outputDevice: str) -> WavePlayer | None:
        try:
            return self._create_wave_player(outputDevice)
        except OSError:
            # Audio output device may be unavailable (e.g., remote session without audio).
            # Keep the driver alive without triggering browser-runtime fallback and retry later.
            log.debugWarning(
                "Could not open Google TTS audio output device %r; audio output is temporarily unavailable.",
                outputDevice,
                exc_info=True,
            )
            return None

    def _pending_feed_callbacks_state(self) -> tuple[threading.Lock, list[tuple[Callable[[], None], Any]]]:
        lock = getattr(self, "_pendingFeedCallbacksLock", None)
        callbacks = getattr(self, "_pendingFeedCallbacks", None)
        if lock is None or callbacks is None:
            lock = threading.Lock()
            callbacks = []
            self._pendingFeedCallbacksLock = lock
            self._pendingFeedCallbacks = callbacks
        return lock, callbacks

    def _register_pending_feed_callback(self, callback: Callable[[], None], player: Any) -> None:
        lock, callbacks = self._pending_feed_callbacks_state()
        with lock:
            callbacks.append((callback, player))

    def _unregister_pending_feed_callback(self, callback: Callable[[], None]) -> None:
        lock, callbacks = self._pending_feed_callbacks_state()
        with lock:
            callbacks[:] = [(cb, pl) for cb, pl in callbacks if cb is not callback]

    def _clear_pending_feed_callbacks(self) -> None:
        lock, callbacks = self._pending_feed_callbacks_state()
        with lock:
            callbacks.clear()

    def _flush_pending_feed_callbacks(self, *, forPlayer: Any = None) -> None:
        lock, callbacks = self._pending_feed_callbacks_state()
        with lock:
            if forPlayer is None:
                due = [cb for cb, _pl in callbacks]
                callbacks.clear()
            else:
                due = [cb for cb, pl in callbacks if pl is forPlayer]
                callbacks[:] = [(cb, pl) for cb, pl in callbacks if pl is not forPlayer]
        for cb in due:
            with suppress(Exception):
                cb()

    def _recreate_wave_player(self, outputDevice: str | None = None) -> bool:
        with self._player_feed_lock():
            oldPlayer: Any = None
            with self._player_lock():
                if self._is_shutting_down():
                    return False
                targetDevice = self._current_output_device() if outputDevice is None else outputDevice
                newPlayer = self._open_wave_player(targetDevice)
                oldPlayer = getattr(self, "_player", None)
                self._playerOutputDevice = targetDevice
                self._player = newPlayer
                if newPlayer is not None and getattr(self, "_isPaused", False):
                    with suppress(Exception):
                        newPlayer.pause(True)
            if oldPlayer is not None:
                with suppress(Exception):
                    oldPlayer.close()
                self._flush_pending_feed_callbacks(forPlayer=oldPlayer)
            return newPlayer is not None

    def _ensure_current_output_device(self) -> None:
        outputDevice = self._current_output_device()
        deviceError = self._audio_device_error()
        if self._current_player() is not None and outputDevice == self._playerOutputDevice and not deviceError:
            return
        self._recreate_wave_player(outputDevice)

    def _build_available_voices(self) -> OrderedDict[str, VoiceInfo]:
        voices: OrderedDict[str, VoiceInfo] = OrderedDict()
        voiceEntries = [
            (language, language_utils.get_language_display_name(language)) for language in self._speakersByLanguage
        ]
        voiceEntries.sort(key=lambda item: (language_utils.visible_language_sort_key(item[1]), item[0].lower()))
        for language, displayName in voiceEntries:
            voices[language] = VoiceInfo(language, displayName, language)
        return voices

    def _getAvailableVoices(self, *args: Any, **kwargs: Any) -> OrderedDict[str, VoiceInfo]:
        voices = getattr(self, "_availableVoices", None)
        if voices is not None:
            return voices
        if hasattr(self, "_speakersByLanguage"):
            return self._build_available_voices()
        return OrderedDict()

    def _build_speakers_by_package(self) -> dict[str, list[Any]]:
        return standby._speakers_by_package(self.catalog)

    def _build_speaker_voice_infos(self) -> OrderedDict[str, VoiceInfo]:
        voices: OrderedDict[str, VoiceInfo] = OrderedDict()
        for speaker in self.catalog.speakers:
            label = f"{speaker.name} ({speaker.language})"
            voices[speaker.id] = VoiceInfo(speaker.id, label, speaker.language)
        return voices

    def _speaker_voice_infos(self) -> OrderedDict[str, VoiceInfo]:
        with self._catalog_lock():
            return OrderedDict(self._speakerVoiceInfos)

    def _speakers_for_language(self, language: str | None) -> list[Any]:
        if not language:
            return []
        with self._catalog_lock():
            return standby._speakers_for_language_map(self._speakersByLanguage, language)

    def _build_available_variants(self, language: str | None = None) -> OrderedDict[str, VoiceInfo]:
        with self._catalog_lock():
            targetLanguage = language or getattr(self, "_SynthDriver__voice", "")
            cachedVariants = self._variantsByLanguage.get(targetLanguage)
            if cachedVariants is not None:
                return OrderedDict(cachedVariants)
            variants: OrderedDict[str, VoiceInfo] = OrderedDict()
            for speaker in self._speakers_for_language(targetLanguage):
                variants[speaker.id] = VoiceInfo(speaker.id, speaker.name, speaker.language)
            if not variants:
                for speaker in self.catalog.speakers:
                    variants[speaker.id] = VoiceInfo(speaker.id, speaker.name, speaker.language)
                    break
            self._variantsByLanguage[targetLanguage] = variants
            return OrderedDict(variants)

    def _store_available_languages(self, languages: set[str]) -> None:
        self._availableLanguages = set(languages)
        descriptor = getattr(type(self), "availableLanguages", None)
        if not (isinstance(descriptor, property) and descriptor.fset is None):
            self.availableLanguages = self._availableLanguages

    def _get_availableLanguages(self, *args: Any, **kwargs: Any) -> set[str]:
        languages = getattr(self, "_availableLanguages", None)
        if languages is not None:
            return set(languages)
        if hasattr(self, "_speakersByLanguage"):
            return set(self._speakersByLanguage)
        voices = getattr(self, "_availableVoices", None)
        if isinstance(voices, dict):
            return {voice.language for voice in voices.values() if getattr(voice, "language", None)}
        return set()

    def _get_availableNotices(self, *args: Any, **kwargs: Any) -> OrderedDict[str, VoiceInfo]:
        message = self._auto_language_notice_message()
        return OrderedDict({message: VoiceInfo(message, message)})

    def _initial_voice(self) -> str:
        try:
            configured = config.conf["speech"][self.name]["voice"]
            if configured in self.availableVoices:
                return configured
        except Exception:
            pass
        if "en-US" in self.availableVoices:
            return "en-US"
        return next(iter(self.availableVoices), "")

    def _initial_variant(self, language: str) -> str:
        variants = self._build_available_variants(language)
        try:
            configuredVariant = config.conf["speech"][self.name]["variant"]
            if configuredVariant in variants:
                return configuredVariant
        except Exception:
            pass
        return next(iter(variants), "")

    def refresh_installed_catalog(self) -> bool:
        try:
            fullCatalog = VoiceCatalog.load()
            installedPackages = voice_store.installed_packages(fullCatalog)
        except Exception:
            log.debugWarning("Could not reload installed Google TTS voice catalog.", exc_info=True)
            return False
        newCatalog = VoiceCatalog(installedPackages)
        if not newCatalog.speakers:
            return False
        with self._catalog_lock():
            self.catalog = newCatalog
            self._speakersByLanguage = self.catalog.voices_by_language()
            self._speakersByPackage = self._build_speakers_by_package()
            self._speakerVoiceInfos = self._build_speaker_voice_infos()
            self._variantsByLanguage = {}
            self._availableVoices = self._build_available_voices()
            self._store_available_languages(set(self._speakersByLanguage))
            if self.__voice not in self.availableVoices:
                self.__voice = self._initial_voice()
            self._availableVariants = self._build_available_variants(self.__voice)
            if self.__variant not in self._availableVariants:
                self.__variant = self._initial_variant(self.__voice)
            self._clear_short_audio_cache()
        updateBridgeCatalog = getattr(self._bridge, "update_catalog", None)
        if callable(updateBridgeCatalog):
            with suppress(Exception):
                updateBridgeCatalog(newCatalog)
        else:
            self._bridge.catalog = newCatalog
        self._ensure_config_compat()
        try:
            settingsRing = getattr(globalVars, "settingsRing", None)
            if settingsRing is not None:
                settingsRing.updateSupportedSettings(self)
        except Exception:
            log.debugWarning("Could not update NVDA settings ring after Google TTS catalog refresh.", exc_info=True)
        self._reload_voice_dict()
        return True

    def _ensure_config_compat(self) -> None:
        ensure_config_spec()
        try:
            synthConfig = config.conf["speech"][self.name]
        except Exception:
            return

        # Keep config specs for all standard settings populated even when the driver
        # initialized with Automatic Language Profiles enabled, and evict stale
        # unvalidated cache entries for newly added spec keys.
        try:
            spec = getattr(synthConfig, "spec", None)
            if isinstance(spec, dict):
                fullSpec = self.getConfigSpec()
                missingKeys = [key for key in fullSpec if key not in spec]
                if missingKeys:
                    spec.update(fullSpec)
                    cache = getattr(synthConfig, "_cache", None)
                    if isinstance(cache, dict):
                        for key in missingKeys:
                            cache.pop(key, None)
        except Exception:
            log.debugWarning("Could not update Google TTS config spec.", exc_info=True)

        # Ensure default values for all standard supported settings that use config.
        # This prevents NVDA's synthDriverHandler.SynthDriver.loadSettings() from crashing
        # with KeyError when evaluating `c[s.id] is None` on older profiles or profiles
        # created while Automatic Language Profiles was enabled (e.g. rateBoost, pauseMode).
        for setting in self._STANDARD_SUPPORTED_SETTINGS:
            if not getattr(setting, "useConfig", True):
                continue
            settingId = getattr(setting, "id", None)
            if not settingId or settingId in ("voice", "variant"):
                continue
            try:
                if settingId not in synthConfig or synthConfig[settingId] is None:
                    defaultVal = getattr(setting, "defaultVal", None)
                    if defaultVal is not None:
                        synthConfig[settingId] = defaultVal
            except Exception:
                log.debugWarning("Could not ensure Google TTS setting default for %s.", settingId, exc_info=True)

        try:
            configuredVoice = str(synthConfig.get("voice") or "")
        except Exception:
            configuredVoice = ""
        try:
            configuredVariant = str(synthConfig.get("variant") or "")
        except Exception:
            configuredVariant = ""

        if configuredVoice in self.availableVoices:
            language = configuredVoice
            variants = self._build_available_variants(language)
            if configuredVariant in variants:
                return
            try:
                synthConfig["variant"] = next(iter(variants))
            except Exception:
                log.debugWarning("Could not initialize Google TTS variant setting.", exc_info=True)
            return

        try:
            language = self.catalog.language_for_voice(configuredVoice)
        except Exception:
            language = self.__voice
            configuredVoice = ""
        variants = self._build_available_variants(language)
        replacementVariant = configuredVoice if configuredVoice in variants else next(iter(variants), "")
        try:
            synthConfig["voice"] = language
            if replacementVariant:
                synthConfig["variant"] = replacementVariant
        except Exception:
            log.debugWarning("Could not migrate Google TTS voice/variant settings.", exc_info=True)

    def loadSettings(self, onlyChanged: bool = False, *args: Any, **kwargs: Any) -> None:
        self._ensure_config_compat()
        prevAutoLanguageMode = getattr(self, "_lastAutoLanguageMode", None)
        currentAutoLanguageMode = self._auto_language_detection_enabled()
        self._lastAutoLanguageMode = currentAutoLanguageMode
        _call_compat(super().loadSettings, onlyChanged, *args, **kwargs)
        if currentAutoLanguageMode:
            try:
                synthConfig = config.conf["speech"][self.name]
            except Exception:
                synthConfig = None
            if synthConfig is not None:
                visibleIds = {getattr(s, "id", None) for s in self.supportedSettings}
                for setting in self._STANDARD_SUPPORTED_SETTINGS:
                    if not getattr(setting, "useConfig", True):
                        continue
                    settingId = getattr(setting, "id", None)
                    if not settingId or settingId == "voice" or settingId in visibleIds:
                        continue
                    try:
                        val = synthConfig.get(settingId)
                        if val is None:
                            continue
                        if onlyChanged and getattr(self, settingId, None) == val:
                            continue
                        setattr(self, settingId, val)
                    except Exception:
                        log.debugWarning("Could not load hidden Google TTS setting %s.", settingId, exc_info=True)
        try:
            settingsRing = getattr(globalVars, "settingsRing", None)
            if settingsRing is not None:
                expectedRingIds = [s.id for s in self.supportedSettings if getattr(s, "availableInSettingsRing", False)]
                ringSettings = getattr(settingsRing, "settings", None)
                ringIdsMismatch = (
                    isinstance(ringSettings, (list, tuple))
                    and [getattr(getattr(item, "setting", None), "id", None) for item in ringSettings]
                    != expectedRingIds
                )
                if (
                    prevAutoLanguageMode is not None and currentAutoLanguageMode != prevAutoLanguageMode
                ) or ringIdsMismatch:
                    settingsRing.updateSupportedSettings(self)
        except Exception:
            log.debugWarning(
                "Could not update NVDA settings ring after Google TTS profile switch.",
                exc_info=True,
            )
        self._reload_voice_dict()
        self._cancel_prefetch(clearQueue=True, notify=False)

    def _iter_speech_chunks(
        self,
        speechSequence: list[Any],
        voice: str,
        rate: int,
        rateBoost: bool,
        pitch: int,
        volume: int,
        pauseMode: str,
        cancelEvent: threading.Event,
    ) -> Iterator[tuple[str, Any]]:
        textParts: list[str] = []
        textCharCount = 0
        pendingIndexes: list[_IndexMarker] = []
        firstTextSegment = True
        sawIndexSinceLastText = False
        lastGroupProfileRate: int | None = None
        activeVoice = voice
        activeLanguage: str | None = None
        activeRateCommand: RateCommand | None = None
        activePitchCommand: PitchCommand | None = None
        activeVolumeCommand: VolumeCommand | None = None
        _inCharMode = False

        lastSpokenItemIndex = -1
        for seqIdx, seqItem in enumerate(speechSequence):
            if isinstance(seqItem, str):
                if self._sanitize_speech_text(_normalize_mathematical_alphanumeric(seqItem)).strip():
                    lastSpokenItemIndex = seqIdx
            elif isinstance(seqItem, PhonemeCommand) and getattr(seqItem, "text", None):
                if self._sanitize_speech_text(_normalize_mathematical_alphanumeric(seqItem.text)).strip():
                    lastSpokenItemIndex = seqIdx

        def is_trailing_command_at_utterance_end(seqIdx: int) -> bool:
            if seqIdx <= lastSpokenItemIndex:
                return False
            return not any(
                isinstance(rem, BreakCommand) and max(0, int(getattr(rem, "time", 0) or 0)) > 0
                for rem in speechSequence[seqIdx + 1 :]
            )

        def append_normalized_text(normalizedItem: str) -> None:
            nonlocal textCharCount, sawIndexSinceLastText
            if not normalizedItem:
                return
            if _inCharMode:
                # Space out items spoken under CharacterModeCommand while keeping
                # textCharCount aligned with IndexCommand offsets even after
                # a trailing CharacterModeCommand(False).
                if textParts and textParts[-1] and not textParts[-1][-1].isspace() and not normalizedItem[0].isspace():
                    textParts.append(" ")
                    textCharCount += 1
            elif (
                sawIndexSinceLastText
                and textParts
                and textParts[-1]
                and _TEXT_SEGMENTER.needs_index_boundary_space(textParts[-1][-1], normalizedItem[0])
            ):
                textParts.append(" ")
                textCharCount += 1
            sawIndexSinceLastText = False
            textParts.append(normalizedItem)
            textCharCount += len(normalizedItem)

        def flush_text(*, isUtteranceEnd: bool = False) -> Iterator[tuple[str, Any]]:
            nonlocal firstTextSegment, textCharCount, pendingIndexes, sawIndexSinceLastText
            rawText = "".join(textParts)
            textParts.clear()
            textCharCount = 0
            sawIndexSinceLastText = False
            sanitizedText = self._sanitize_speech_text(rawText)
            leftTrimmed = len(sanitizedText) - len(sanitizedText.lstrip())
            text = sanitizedText.strip()
            indexes = [
                (index, max(0, min(len(text), charOffset - leftTrimmed))) for index, charOffset in pendingIndexes
            ]
            pendingIndexes = []
            if not text:
                for index, _charOffset in indexes:
                    if cancelEvent.is_set():
                        return
                    yield ("index", index)
                return
            trailingUtteranceIndexes: list[Any] = []
            if isUtteranceEnd:
                trailingUtteranceIndexes = [index for index, charOffset in indexes if charOffset >= len(text)]
                indexes = [(index, charOffset) for index, charOffset in indexes if charOffset < len(text)]
            segments = list(self._iter_indexed_text_segments(text, indexes, firstTextSegment))
            groupedSegments: list[tuple[str, list[_IndexMarker]]] = []

            def flush_grouped_segments(
                pauseShorteningMode: str = _PAUSE_MODE_DO_NOT_SHORTEN,
            ) -> Iterator[tuple[str, Any]]:
                nonlocal firstTextSegment, lastGroupProfileRate
                if not groupedSegments:
                    return
                rawSegments = [segment for segment, _segmentIndexes in groupedSegments]
                spokenSegments = self._spoken_bridge_segments(rawSegments)
                textGroup = "".join(spokenSegments)
                hiddenSegments = spokenSegments if len(spokenSegments) > 1 else None
                groupIndexes: list[_IndexMarker] = []
                charOffset = 0
                for spokenSegment, (_rawSegment, segmentIndexes) in zip(spokenSegments, groupedSegments, strict=False):
                    for index, indexOffset in segmentIndexes:
                        groupIndexes.append((index, charOffset + indexOffset))
                    charOffset += len(spokenSegment)
                groupProfile = self._auto_detect_profile_for_text(
                    textGroup,
                    activeVoice,
                    activeLanguage,
                    voice,
                    rate,
                    rateBoost,
                    pitch,
                    volume,
                )
                lastGroupProfileRate = groupProfile["rate"]
                groupRate = self._apply_prosody_command(groupProfile["rate"], activeRateCommand)
                groupPitch = self._apply_prosody_command(groupProfile["pitch"], activePitchCommand)
                groupVolume = self._apply_prosody_command(groupProfile["volume"], activeVolumeCommand)
                options = self._speech_options(
                    groupRate,
                    groupPitch,
                    groupVolume,
                    groupProfile["voice"],
                    groupProfile["rateBoost"],
                )
                groupedSegments.clear()
                firstTextSegment = False
                yield ("text", (textGroup, options, groupIndexes, hiddenSegments, pauseShorteningMode))

            # Only split sentence groups mid-chunk when fallback per-sentence auto-language
            # detection is needed (no active profile tag) or to respect cache/batch caps;
            # otherwise keep sentences in one hiddenSegments session so Chromium synthesizes
            # ahead continuously without adding artificial inter-sentence synthesis gaps or breaks.
            autoDetectSentenceFlush = self._auto_language_detection_enabled() and activeLanguage is None
            for i, (segment, segmentIndexes) in enumerate(segments):
                if cancelEvent.is_set():
                    return
                accumulatedChars = sum(len(seg) for seg, _ in groupedSegments)
                if groupedSegments and (
                    len(groupedSegments) >= SHORT_CACHE_MAX_HIDDEN_SEGMENTS
                    or accumulatedChars + len(segment) > SHORT_CACHE_MAX_CHARS
                ):
                    intermediateMode = (
                        _PAUSE_MODE_SHORTEN_ALL
                        if pauseMode == _PAUSE_MODE_SHORTEN_ALL
                        else (
                            _PAUSE_MODE_DO_NOT_SHORTEN
                            if self._ends_with_pause_punctuation(groupedSegments[-1][0])
                            else _PAUSE_MODE_SHORTEN_END_ONLY
                        )
                    )
                    yield from flush_grouped_segments(intermediateMode)
                groupedSegments.append((segment, segmentIndexes))
                if autoDetectSentenceFlush and i < len(segments) - 1 and self._should_pause_after_segment(segment):
                    yield from flush_grouped_segments(
                        _PAUSE_MODE_SHORTEN_ALL if pauseMode == _PAUSE_MODE_SHORTEN_ALL else _PAUSE_MODE_DO_NOT_SHORTEN,
                    )
            lastSegment = segments[-1][0] if segments else ""
            lastSegmentEndsWithPunct = self._ends_with_pause_punctuation(lastSegment)
            if pauseMode == _PAUSE_MODE_SHORTEN_ALL:
                finalShorteningMode = _PAUSE_MODE_SHORTEN_ALL
            elif isUtteranceEnd:
                finalShorteningMode = (
                    _PAUSE_MODE_SHORTEN_END_ONLY
                    if pauseMode == _PAUSE_MODE_SHORTEN_END_ONLY and not lastSegmentEndsWithPunct
                    else _PAUSE_MODE_DO_NOT_SHORTEN
                )
            else:
                # Before BreakCommand or inline prosody/lang switches, trim unpunctuated WASM EOU
                # padding so explicit breaks and mid-utterance transitions avoid extra artificial
                # gaps, while keeping punctuated pauses intact in modes 0 and 1.
                finalShorteningMode = (
                    _PAUSE_MODE_DO_NOT_SHORTEN if lastSegmentEndsWithPunct else _PAUSE_MODE_SHORTEN_END_ONLY
                )
            yield from flush_grouped_segments(finalShorteningMode)
            for index in trailingUtteranceIndexes:
                if cancelEvent.is_set():
                    return
                yield ("index", index)

        for seqIdx, item in enumerate(speechSequence):
            if cancelEvent.is_set():
                return
            if isinstance(item, str):
                append_normalized_text(_normalize_mathematical_alphanumeric(item))
            elif isinstance(item, BreakCommand):
                breakMs = max(0, int(getattr(item, "time", 0) or 0))
                if breakMs <= 0:
                    continue
                yield from flush_text(isUtteranceEnd=False)
                if cancelEvent.is_set():
                    return
                baseBreakRate = (
                    lastGroupProfileRate
                    if lastGroupProfileRate is not None
                    else self._auto_detect_profile_for_text(
                        "",
                        activeVoice,
                        activeLanguage,
                        voice,
                        rate,
                        rateBoost,
                        pitch,
                        volume,
                    )["rate"]
                )
                effectiveBreakRate = self._apply_prosody_command(baseBreakRate, activeRateCommand)
                if effectiveBreakRate >= 0:
                    breakMs = int(breakMs * _break_rate_factor(effectiveBreakRate))
                yield ("break", breakMs)
            elif isinstance(item, CharacterModeCommand):
                _inCharMode = bool(item.state)
                if textParts:
                    sawIndexSinceLastText = True
            elif isinstance(item, IndexCommand):
                pendingIndexes.append((item.index, textCharCount))
                if textParts:
                    sawIndexSinceLastText = True
            elif isinstance(item, (LangChangeCommand, language_detector.GoogleTtsProfileLangCommand)):
                if not self._auto_language_detection_enabled():
                    continue
                if isinstance(item, language_detector.GoogleTtsProfileLangCommand):
                    googleLanguage = item.language
                else:
                    googleLanguage = getattr(item, _GOOGLE_TTS_LANG_CHANGE_ATTR, _MISSING_GOOGLE_TTS_LANGUAGE)
                    if googleLanguage is _MISSING_GOOGLE_TTS_LANGUAGE:
                        googleLanguage = getattr(item, "lang", None)
                yield from flush_text(isUtteranceEnd=is_trailing_command_at_utterance_end(seqIdx))
                if cancelEvent.is_set():
                    return
                lastGroupProfileRate = None
                activeLanguage = googleLanguage if isinstance(googleLanguage, str) else None
                activeVoice = self._voice_for_language(activeLanguage, voice)
            elif isinstance(item, PhonemeCommand):
                # Browser TTS does not support IPA phoneme input.
                # Fall back to the alternate text if available.
                if item.text:
                    if textParts:
                        sawIndexSinceLastText = True
                    append_normalized_text(_normalize_mathematical_alphanumeric(item.text))
                    if textParts:
                        sawIndexSinceLastText = True
            elif isinstance(item, (RateCommand, PitchCommand, VolumeCommand)):
                yield from flush_text(isUtteranceEnd=is_trailing_command_at_utterance_end(seqIdx))
                if cancelEvent.is_set():
                    return
                nextCommand = None if self._is_prosody_reset_command(item) else item
                if isinstance(item, RateCommand):
                    activeRateCommand = nextCommand
                elif isinstance(item, PitchCommand):
                    activePitchCommand = nextCommand
                else:
                    activeVolumeCommand = nextCommand
        yield from flush_text(isUtteranceEnd=True)

    def _apply_prosody_command(self, baseValue: Any, command: Any | None) -> int:
        value = audio_math.clamp_int(baseValue, 50, 0, 100)
        if command is not None:
            try:
                rawOffset = getattr(command, "_offset", None)
                if rawOffset is None:
                    rawOffset = getattr(command, "offset", 0)
                rawMultiplier = getattr(command, "_multiplier", None)
                if rawMultiplier is None:
                    rawMultiplier = getattr(command, "multiplier", 1)
                offset = audio_math.clamp_int(rawOffset, 0, -100, 100)
                multiplier = float(rawMultiplier)
                if not math.isfinite(multiplier):
                    multiplier = 1.0
                if offset:
                    value += offset
                elif multiplier != 1:
                    value = audio_math.clamp_int(value * multiplier, value, 0, 100)
            except (TypeError, ValueError, OverflowError):
                log.debugWarning("Could not apply Google TTS prosody command.", exc_info=True)
        return max(0, min(100, value))

    @staticmethod
    def _is_prosody_reset_command(command: Any) -> bool:
        try:
            rawOffset = getattr(command, "_offset", None)
            rawMultiplier = getattr(command, "_multiplier", None)
            if rawOffset is not None or rawMultiplier is not None:
                return int(0 if rawOffset is None else rawOffset) == 0 and (
                    float(1 if rawMultiplier is None else rawMultiplier) == 1
                )
            isDefault = getattr(command, "isDefault", None)
            if isinstance(isDefault, bool):
                return isDefault
            return int(getattr(command, "offset", 0)) == 0 and float(getattr(command, "multiplier", 1)) == 1
        except (TypeError, ValueError):
            return False

    def _iter_indexed_text_segments(
        self,
        text: str,
        indexes: list[_IndexMarker],
        fastFirstSegment: bool,
    ) -> Iterator[tuple[str, list[_IndexMarker]]]:
        yield from _TEXT_SEGMENTER.iter_indexed_text_segments(text, indexes, fastFirstSegment)

    def _sanitize_speech_text(self, text: str) -> str:
        return _TEXT_SEGMENTER.sanitize_speech_text(text)

    def _spoken_bridge_segments(self, segments: list[str]) -> list[str]:
        return _TEXT_SEGMENTER.spoken_bridge_segments(segments)

    def _looks_like_url_token(self, text: str) -> bool:
        return _TEXT_SEGMENTER.looks_like_url_token(text)

    def _should_pause_after_segment(self, segment: str) -> bool:
        return _TEXT_SEGMENTER.should_pause_after_segment(segment)

    def _ends_with_pause_punctuation(self, segment: str) -> bool:
        return _TEXT_SEGMENTER.ends_with_pause_punctuation(segment)

    def _speech_loop(self) -> None:
        while not self._shutdownEvent.is_set():
            with self._speechCondition:
                while not self._speechQueue and not self._shutdownEvent.is_set():
                    self._speechCondition.wait()
                if self._shutdownEvent.is_set():
                    return
                request = self._speechQueue.popleft()
                self._activeCancelEvent = request[-1]
            try:
                self._speak_worker(*request)
            except Exception:
                log.exception("Unexpected exception in speech loop worker.")
                if not self._shutdownEvent.is_set() and not self._fallbackTriggered:
                    fallbackMsg = _("Google TTS For NVDA could not start speech in the Chromium browser runtime.")
                    self._trigger_fatal_fallback_async(fallbackMsg)
            finally:
                with self._speechCondition:
                    if self._activeCancelEvent is request[-1]:
                        self._activeCancelEvent = None

    def _speak_worker(
        self,
        speechSequence: list[Any],
        voice: str,
        rate: int,
        rateBoost: bool,
        pitch: int,
        volume: int,
        pauseMode: str,
        cancelEvent: threading.Event,
    ) -> None:
        try:
            self._ensure_current_output_device()
            if self._current_player() is None:
                if not self._wait_if_paused(cancelEvent):
                    return
                for item in speechSequence:
                    if cancelEvent.is_set() or not self._wait_if_paused(cancelEvent):
                        return
                    if isinstance(item, IndexCommand):
                        synthIndexReached.notify(synth=self, index=item.index)
                if not cancelEvent.is_set():
                    synthDoneSpeaking.notify(synth=self)
                return
            self._audioChunksSinceDeviceCheck = 0
            hasEmittedAudio = False
            for kind, payload in self._iter_speech_chunks(
                speechSequence,
                voice,
                rate,
                rateBoost,
                pitch,
                volume,
                pauseMode,
                cancelEvent,
            ):
                if cancelEvent.is_set():
                    return
                if kind == "text":
                    text, options, indexes, hiddenSegments, pauseShorteningMode = payload
                    speakKwargs: dict[str, Any] = {}
                    shortenLeadingSilence = self._shorten_leading_silence_override(pauseMode, pauseShorteningMode)
                    if shortenLeadingSilence is not None:
                        speakKwargs["shortenLeadingSilence"] = shortenLeadingSilence
                    if hasEmittedAudio:
                        speakKwargs["syncLeadingIndexes"] = True
                    self._speak_text(
                        text,
                        options,
                        cancelEvent,
                        indexes,
                        hiddenSegments,
                        pauseShorteningMode,
                        **speakKwargs,
                    )
                    hasEmittedAudio = True
                elif kind == "break":
                    self._feed_silence(payload)
                    hasEmittedAudio = True
                elif kind == "index":
                    self._sync_player()
                    if self._wait_if_paused(cancelEvent) and not cancelEvent.is_set():
                        synthIndexReached.notify(synth=self, index=payload)
            if not cancelEvent.is_set():
                self._finish_request_audio()
            if self._wait_if_paused(cancelEvent) and not cancelEvent.is_set():
                synthDoneSpeaking.notify(synth=self)
                self._consecutiveRuntimeErrors = 0
        except CdpCancelled:
            log.debug("Google TTS speech cancelled.")
            if not cancelEvent.is_set() and not self._is_shutting_down():
                synthDoneSpeaking.notify(synth=self)
        except Exception as exc:
            technicalDetail = str(getattr(exc, "technicalDetail", "") or "")
            if technicalDetail:
                log.exception(f"Google TTS speech failed: {technicalDetail}")
            else:
                log.exception("Google TTS speech failed.")
            if not cancelEvent.is_set():
                synthDoneSpeaking.notify(synth=self)
            if not cancelEvent.is_set() and not self._shutdownEvent.is_set() and not self._fallbackTriggered:
                self._consecutiveRuntimeErrors += 1
                friendlyMessage = _user_friendly_runtime_error_message(exc)
                try:
                    runtimeAvailable = ChromeTtsBridge.browser_runtime_available()
                except Exception:
                    runtimeAvailable = False
                unrecoverable = not runtimeAvailable or self._consecutiveRuntimeErrors >= 2
                if unrecoverable:
                    self._trigger_fatal_fallback_async(friendlyMessage)
        finally:
            if not cancelEvent.is_set():
                self._maybe_recycle_bridge_after_request()

    def _notify_indexes_immediately(self, indexes: Sequence[Any], cancelEvent: threading.Event) -> None:
        for index in indexes:
            if cancelEvent.is_set():
                return
            if not self._wait_if_paused(cancelEvent):
                return
            if not cancelEvent.is_set():
                synthIndexReached.notify(synth=self, index=index)

    def _play_cached_audio(
        self,
        cached: bytes,
        remainingIndexes: list[_IndexMarker],
        totalCharacters: int,
        hasInternalIndexes: bool,
        cancelEvent: threading.Event,
        checkpoints: tuple[tuple[int, int], ...] | None = None,
    ) -> None:
        if cancelEvent.is_set():
            return
        if hasInternalIndexes:
            self._feed_audio_with_indexes(
                cached,
                remainingIndexes,
                totalCharacters,
                cancelEvent,
                checkpoints=checkpoints,
            )
            return
        if remainingIndexes:
            dispatcher = _SyncedIndexDispatcher(self, cancelEvent)
            dispatcher.feed(cached, [index for index, _charOffset in remainingIndexes])
        else:
            self._feed_audio(cached)

    def _speak_text(
        self,
        text: str,
        options: dict[str, Any],
        cancelEvent: threading.Event,
        indexes: list[_IndexMarker] | None = None,
        hiddenSegments: list[str] | None = None,
        pauseShorteningMode: str = _PAUSE_MODE_DO_NOT_SHORTEN,
        *,
        shortenLeadingSilence: bool | None = None,
        syncLeadingIndexes: bool = False,
    ) -> None:
        # Coalescing: if the request was already cancelled before we even start
        # the CDP round-trip, skip it entirely to avoid wasting browser resources.
        if cancelEvent.is_set():
            return
        text = _normalize_mathematical_alphanumeric(text)
        originalText = text
        originalHiddenSegments = (
            [_normalize_mathematical_alphanumeric(seg) for seg in hiddenSegments] if hiddenSegments else []
        )
        indexes = indexes or []
        leadingIndexes = [index for index, charOffset in indexes if charOffset <= 0]
        remainingIndexes = [(index, charOffset) for index, charOffset in indexes if charOffset > 0]
        if leadingIndexes and syncLeadingIndexes:
            self._sync_player()
        self._notify_indexes_immediately(leadingIndexes, cancelEvent)
        if cancelEvent.is_set():
            return

        hasInternalIndexes = any(0 < charOffset < len(originalText) for _index, charOffset in remainingIndexes)
        cacheKey = self._short_cache_key(
            originalText,
            options,
            originalHiddenSegments or None,
            pauseShorteningMode,
            shortenLeadingSilence=shortenLeadingSilence,
        )
        segmentCacheKeys: list[tuple[Any, ...] | None] = []
        if len(originalHiddenSegments) > 1:
            segmentCacheKeys = [
                self._segment_cache_key(
                    segment,
                    options,
                    pauseShorteningMode,
                    hasPreviousSegment=segmentIndex > 0,
                    hasNextSegment=segmentIndex < len(originalHiddenSegments) - 1,
                    trimLeadingSilence=(
                        segmentIndex > 0
                        and (
                            pauseShorteningMode == _PAUSE_MODE_SHORTEN_ALL
                            or not self._ends_with_pause_punctuation(originalHiddenSegments[segmentIndex - 1])
                        )
                    ),
                    shortenLeadingSilence=shortenLeadingSilence if segmentIndex == 0 else None,
                )
                for segmentIndex, segment in enumerate(originalHiddenSegments)
            ]
        debugSynth = _is_debug_for_synth_driver()
        if debugSynth:
            log.debug(
                "Google TTS speech group: chars=%d, hiddenSegments=%d, firstHiddenChars=%d, "
                "wholeCacheEligible=%s, pauseMode=%s.",
                len(originalText),
                len(originalHiddenSegments),
                len(originalHiddenSegments[0]) if originalHiddenSegments else len(originalText),
                cacheKey is not None,
                pauseShorteningMode,
            )
        if cacheKey is not None:
            self._drop_queued_prefetch_key(cacheKey)
            if not self._has_cached_audio(cacheKey):
                self._wait_for_matching_prefetch(cacheKey, cancelEvent)
                if cancelEvent.is_set():
                    return
            cached = self._get_cached_audio(cacheKey)
            if cached is not None:
                if debugSynth:
                    log.debug(
                        "Google TTS short audio cache hit: kind=group, chars=%d, bytes=%d.",
                        len(originalText),
                        len(cached),
                    )
                self._play_cached_audio(
                    cached,
                    remainingIndexes,
                    len(originalText),
                    hasInternalIndexes,
                    cancelEvent,
                    checkpoints=self._get_cached_timepoints(cacheKey),
                )
                return
            if debugSynth:
                log.debug("Google TTS short audio cache miss: kind=group, chars=%d.", len(originalText))

        cachedSegmentAudio: list[bytes] = []
        cachedSegmentCount = 0
        for segmentIndex, segmentKey in enumerate(segmentCacheKeys):
            if segmentKey is None:
                if debugSynth:
                    log.debug(
                        "Google TTS segment cache disabled: index=%d, chars=%d.",
                        segmentIndex,
                        len(originalHiddenSegments[segmentIndex]),
                    )
                break
            segmentAudio = self._get_cached_audio(segmentKey)
            if segmentAudio is None:
                if debugSynth:
                    log.debug(
                        "Google TTS short audio cache miss: kind=segment, index=%d, chars=%d.",
                        segmentIndex,
                        len(originalHiddenSegments[segmentIndex]),
                    )
                break
            if debugSynth:
                log.debug(
                    "Google TTS short audio cache hit: kind=segment, index=%d, chars=%d, bytes=%d.",
                    segmentIndex,
                    len(originalHiddenSegments[segmentIndex]),
                    len(segmentAudio),
                )
            cachedSegmentAudio.append(segmentAudio)
            cachedSegmentCount += 1

        if segmentCacheKeys and cachedSegmentCount == len(segmentCacheKeys):
            cached = b"".join(cachedSegmentAudio)
            if debugSynth:
                log.debug(
                    "Google TTS segment cache satisfied group: segments=%d, chars=%d, bytes=%d.",
                    cachedSegmentCount,
                    len(originalText),
                    len(cached),
                )
            self._play_cached_audio(
                cached,
                remainingIndexes,
                len(originalText),
                hasInternalIndexes,
                cancelEvent,
            )
            if cacheKey is not None and not cancelEvent.is_set():
                self._put_cached_audio(cacheKey, cached)
            return

        cachedPrefixAudio = b"".join(cachedSegmentAudio)
        cachedPrefixCharacters = sum(len(segment) for segment in originalHiddenSegments[:cachedSegmentCount])
        if cachedPrefixAudio:
            prefixIndexes = [
                (index, charOffset) for index, charOffset in remainingIndexes if charOffset <= cachedPrefixCharacters
            ]
            if prefixIndexes:
                self._feed_audio_with_indexes(
                    cachedPrefixAudio,
                    prefixIndexes,
                    cachedPrefixCharacters,
                    cancelEvent,
                )
            elif not cancelEvent.is_set():
                self._feed_audio(cachedPrefixAudio)
            remainingIndexes = [
                (index, charOffset - cachedPrefixCharacters)
                for index, charOffset in remainingIndexes
                if charOffset > cachedPrefixCharacters
            ]
            if cancelEvent.is_set():
                return

        if segmentCacheKeys:
            synthesisSegments = originalHiddenSegments[cachedSegmentCount:]
            text = "".join(synthesisSegments)
            bridgeSegments = synthesisSegments
        else:
            synthesisSegments = [originalText]
            text = originalText
            bridgeSegments = originalHiddenSegments or None
        if not text:
            self._notify_indexes_immediately([index for index, _charOffset in remainingIndexes], cancelEvent)
            return

        audioParts: list[bytes] = [cachedPrefixAudio] if cacheKey is not None and cachedPrefixAudio else []
        segmentAudioParts: list[bytes] = []
        completedSegmentAudio: list[bytes] = []
        collectSegmentAudio = any(key is not None for key in segmentCacheKeys)
        startCacheEpoch = self._cache_epoch()
        trimInitialLeadingSilence = cachedSegmentCount > 0 and (
            pauseShorteningMode == _PAUSE_MODE_SHORTEN_ALL
            or not self._ends_with_pause_punctuation(originalHiddenSegments[cachedSegmentCount - 1])
        )
        (
            effectiveShortenerMode,
            noiseFloor,
            segmentHasInternalPunct,
            needPunctuationMarks,
            silenceShortener,
        ) = self._build_shortener_context(
            options,
            pauseShorteningMode,
            synthesisSegments,
            cachedSegmentCount=cachedSegmentCount,
            trimInitialLeadingSilence=trimInitialLeadingSilence,
            shortenLeadingSilence=shortenLeadingSilence,
        )
        leadBuffer = (
            PcmLeadBuffer(sampleRate=SAMPLE_RATE, leadMs=LIVE_MULTI_SEGMENT_LEAD_MS)
            if len(synthesisSegments) > 1 and not cachedPrefixAudio
            else None
        )
        if leadBuffer is not None and debugSynth:
            log.debug(
                "Google TTS live PCM lead buffer enabled: milliseconds=%d, segments=%d.",
                LIVE_MULTI_SEGMENT_LEAD_MS,
                len(synthesisSegments),
            )
        pendingIndexes = sorted(remainingIndexes, key=lambda item: item[1])
        deferredMarkOffset = -1
        prevMarkCharOffset: int | None = None
        prevMarkSampleOffset: int | None = None
        boundarySegmentIndex = 0
        completedSegmentChars = 0
        dispatcher = _SyncedIndexDispatcher(self, cancelEvent)
        rawSamplesReceived = 0
        postShortenBytesFed = len(cachedPrefixAudio)
        scheduledSampleIndexes: list[tuple[int, int, Any]] = []
        markTieSeq = 0
        checkpointTracker = _CheckpointTracker(
            enabled=cacheKey is not None,
            initial=(
                [(cachedPrefixCharacters, len(cachedPrefixAudio))]
                if cachedPrefixAudio and cachedPrefixCharacters > 0
                else None
            ),
        )
        eventQueue: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()
        consumerErrors: list[BaseException] = []

        def flush_scheduled_indexes() -> None:
            if not scheduledSampleIndexes or cancelEvent.is_set():
                return
            dueScheduled = [index for _s, _seq, index in scheduledSampleIndexes]
            scheduledSampleIndexes.clear()
            dispatcher.notify_after_previous_audio(
                dueScheduled,
                deferIfEmpty=not dispatcher._hasFedAudio,
            )

        def notify_indexes_through(charOffset: int, *, sync: bool = False) -> None:
            nonlocal pendingIndexes
            due: list[Any] = []
            while pendingIndexes and pendingIndexes[0][1] <= charOffset:
                index, _indexOffset = pendingIndexes.pop(0)
                due.append(index)
            if not due or cancelEvent.is_set():
                return
            if sync:
                if not self._wait_if_paused(cancelEvent):
                    return
                dispatcher._fire_now(due)
            else:
                dispatcher.notify_after_previous_audio(
                    due,
                    deferIfEmpty=not dispatcher._hasFedAudio,
                )

        def on_mark_impl(charOffset: int) -> None:
            nonlocal deferredMarkOffset
            if cancelEvent.is_set():
                return
            clampedOffset = max(0, min(len(text), charOffset))
            if self._isPaused:
                deferredMarkOffset = max(deferredMarkOffset, clampedOffset)
                return
            flush_scheduled_indexes()
            notify_indexes_through(clampedOffset)

        def feed_processed_audio(pcm: bytes, dueIndexes: Sequence[Any] = ()) -> None:
            nonlocal deferredMarkOffset, postShortenBytesFed
            if pcm:
                if cacheKey is not None:
                    audioParts.append(pcm)
                if collectSegmentAudio:
                    segmentAudioParts.append(pcm)
                postShortenBytesFed += len(pcm)
            if cancelEvent.is_set():
                return
            outPcm = (
                leadBuffer.feed(pcm) if (leadBuffer is not None and pcm) else (b"" if leadBuffer is not None else pcm)
            )
            if outPcm:
                dispatcher.feed(outPcm, dueIndexes)
            elif dueIndexes:
                dispatcher.notify_after_previous_audio(
                    list(dueIndexes),
                    deferIfEmpty=not dispatcher._hasFedAudio,
                )
            if pcm and deferredMarkOffset >= 0 and not self._isPaused:
                flushedOffset = deferredMarkOffset
                deferredMarkOffset = -1
                notify_indexes_through(flushedOffset)

        def push_raw_pcm(rawChunk: bytes, dueIndexes: Sequence[Any] = ()) -> None:
            processed = silenceShortener.feed(rawChunk) if silenceShortener is not None else rawChunk
            if processed or dueIndexes:
                feed_processed_audio(processed, dueIndexes)

        def handle_audio_chunk(payload: bytes) -> None:
            nonlocal rawSamplesReceived
            payloadLen = len(payload) - (len(payload) % 2)
            if payloadLen <= 0:
                return
            chunkStart = rawSamplesReceived
            chunkSamples = payloadLen // 2
            chunkEnd = chunkStart + chunkSamples
            rawSamplesReceived = chunkEnd

            hasDueIndex = bool(scheduledSampleIndexes and scheduledSampleIndexes[0][0] <= chunkEnd)
            hasDueCheckpoint = checkpointTracker.next_due_sample(chunkEnd) is not None
            if not hasDueIndex and not hasDueCheckpoint:
                push_raw_pcm(payload[:payloadLen])
                return

            offsetInChunkBytes = 0
            while True:
                nextIdxSample = (
                    scheduledSampleIndexes[0][0]
                    if scheduledSampleIndexes and scheduledSampleIndexes[0][0] <= chunkEnd
                    else None
                )
                nextCpSample = checkpointTracker.next_due_sample(chunkEnd)
                if nextIdxSample is None and nextCpSample is None:
                    break
                if nextIdxSample is not None and nextCpSample is not None:
                    boundarySample = min(nextIdxSample, nextCpSample)
                else:
                    boundarySample = nextIdxSample if nextIdxSample is not None else nextCpSample  # type: ignore[assignment]
                splitSample = max(chunkStart, min(chunkEnd, boundarySample))
                splitByte = (splitSample - chunkStart) * 2
                subPayload = payload[offsetInChunkBytes:splitByte]
                offsetInChunkBytes = splitByte
                processed = (
                    silenceShortener.feed(subPayload) if (silenceShortener is not None and subPayload) else subPayload
                )
                dueIndexes: list[Any] = []
                while scheduledSampleIndexes and scheduledSampleIndexes[0][0] <= boundarySample:
                    _target, _seq, index = scheduledSampleIndexes.pop(0)
                    dueIndexes.append(index)
                feed_processed_audio(processed, dueIndexes)
                checkpointTracker.advance_up_to(boundarySample, postShortenBytesFed)
            if offsetInChunkBytes < payloadLen:
                push_raw_pcm(payload[offsetInChunkBytes:payloadLen])

        def handle_mark_event(charOffset: int, sampleOffset: int | None) -> None:
            nonlocal markTieSeq, prevMarkCharOffset, prevMarkSampleOffset
            if sampleOffset is None:
                on_mark_impl(charOffset)
                return
            if cancelEvent.is_set():
                return
            clampedOffset = max(0, min(len(text), charOffset))
            clampedSample = max(0, int(sampleOffset))
            if silenceShortener is not None and effectiveShortenerMode == _PAUSE_MODE_SHORTEN_ALL:
                prevMarkCharOffset, prevMarkSampleOffset = self._record_shortener_timepoint(
                    silenceShortener,
                    text,
                    clampedOffset,
                    clampedSample,
                    prevMarkCharOffset,
                    prevMarkSampleOffset,
                )
            checkpointTracker.note_mark(
                cachedPrefixCharacters + clampedOffset,
                clampedSample,
                rawSamplesReceived,
                postShortenBytesFed,
            )
            readyNow: list[Any] = []
            while pendingIndexes and pendingIndexes[0][1] <= clampedOffset:
                index, _indexOffset = pendingIndexes.pop(0)
                if not scheduledSampleIndexes and clampedSample <= rawSamplesReceived:
                    readyNow.append(index)
                else:
                    targetSample = (
                        max(clampedSample, scheduledSampleIndexes[-1][0]) if scheduledSampleIndexes else clampedSample
                    )
                    markTieSeq += 1
                    bisect.insort(scheduledSampleIndexes, (targetSample, markTieSeq, index))
            if readyNow:
                dispatcher.notify_after_previous_audio(
                    readyNow,
                    deferIfEmpty=not dispatcher._hasFedAudio,
                )

        def on_segment_end_impl() -> None:
            nonlocal boundarySegmentIndex, completedSegmentChars, prevMarkCharOffset, prevMarkSampleOffset
            boundarySegment = (
                synthesisSegments[boundarySegmentIndex] if boundarySegmentIndex < len(synthesisSegments) else ""
            )
            boundarySegmentIndex += 1
            completedSegmentChars += len(boundarySegment)
            prevMarkCharOffset = None
            prevMarkSampleOffset = None
            if silenceShortener is not None and not cancelEvent.is_set():
                shortenBoundary = (
                    pauseShorteningMode == _PAUSE_MODE_SHORTEN_ALL
                    or not self._ends_with_pause_punctuation(boundarySegment)
                )
                feed_processed_audio(
                    silenceShortener.flush_boundary(
                        shortenPause=shortenBoundary,
                        trimNextLeadingSilence=shortenBoundary,
                    )
                )
                if effectiveShortenerMode == _PAUSE_MODE_SHORTEN_ALL:
                    nextHasInternalPunct = (
                        segmentHasInternalPunct[boundarySegmentIndex]
                        if boundarySegmentIndex < len(segmentHasInternalPunct)
                        else False
                    )
                    silenceShortener.set_shorten_internal_pauses(nextHasInternalPunct)
            if not cancelEvent.is_set():
                if not self._isPaused:
                    flush_scheduled_indexes()
                if pendingIndexes:
                    on_mark_impl(completedSegmentChars)
            if collectSegmentAudio:
                completedSegmentAudio.append(b"".join(segmentAudioParts))
                segmentAudioParts.clear()

        def consume_events() -> None:
            try:
                while True:
                    kind, payload = eventQueue.get()
                    if kind == "audio":
                        if cancelEvent.is_set() or self._is_shutting_down():
                            continue
                        handle_audio_chunk(payload)
                    elif kind == "mark":
                        if isinstance(payload, tuple):
                            charOffset, sampleOffset = payload
                        else:
                            charOffset, sampleOffset = payload, None
                        handle_mark_event(charOffset, sampleOffset)
                    elif kind == "segmentEnd":
                        if not cancelEvent.is_set() and not self._is_shutting_down():
                            on_segment_end_impl()
                    elif kind == "flush":
                        if silenceShortener is not None and not cancelEvent.is_set():
                            feed_processed_audio(self._flush_shortener_end(silenceShortener, pauseShorteningMode))
                        if collectSegmentAudio and not cancelEvent.is_set():
                            completedSegmentAudio.append(b"".join(segmentAudioParts))
                            segmentAudioParts.clear()
                        if leadBuffer is not None and not cancelEvent.is_set():
                            dispatcher.feed(leadBuffer.finish())
                        if not cancelEvent.is_set():
                            checkpointTracker.advance_up_to(rawSamplesReceived + 10**9, postShortenBytesFed)
                            remainingScheduled = [index for _s, _seq, index in scheduledSampleIndexes]
                            scheduledSampleIndexes.clear()
                            dispatcher.flush_remaining(remainingScheduled)
                    elif kind == "done":
                        break
            except BaseException as exc:
                if not cancelEvent.is_set():
                    consumerErrors.append(exc)

        def on_audio(pcm: bytes) -> None:
            if not cancelEvent.is_set() and not self._is_shutting_down():
                eventQueue.put(("audio", pcm))

        def on_mark(charOffset: int, sampleOffset: int | None = None) -> None:
            if not cancelEvent.is_set() and not self._is_shutting_down():
                eventQueue.put(("mark", (charOffset, sampleOffset)))

        def on_segment_end() -> None:
            # Never block the shared CDP reader thread on WavePlayer real-time drain;
            # eventQueue preserves strict FIFO order between segments and audio chunks.
            if not cancelEvent.is_set() and not self._is_shutting_down():
                eventQueue.put(("segmentEnd", None))

        if not self._acquire_bridge_for_live_speech(cancelEvent, cacheKey=cacheKey):
            return
        liveBridgeAcquired = True
        liveCacheKeyTracked = cacheKey is not None
        try:
            try:
                consumerThread = threading.Thread(
                    name="googleTtsForNvda.audioConsumer",
                    target=consume_events,
                    daemon=True,
                )
                consumerThread.start()
                try:
                    needIndexMarks = any(0 < offset < len(text) for _index, offset in pendingIndexes)
                    try:
                        speechResult = self._bridge.speak(
                            text,
                            options,
                            on_audio,
                            cancelEvent,
                            onMark=on_mark if (needIndexMarks or needPunctuationMarks) else None,
                            onSegmentEnd=on_segment_end if len(synthesisSegments) > 1 else None,
                            segments=bridgeSegments,
                            hasPreviousSegment=cachedSegmentCount > 0,
                        )
                    finally:
                        liveBridgeAcquired = False
                        self._release_bridge_from_live_speech()
                    if not cancelEvent.is_set():
                        eventQueue.put(("flush", None))
                finally:
                    eventQueue.put(("done", None))
                    # While speech remains active, drain audioConsumer completely even for long
                    # utterances (>2s) so the previous sentence never bleeds into the next or
                    # races WavePlayer.feed across sequential requests.
                    while consumerThread.is_alive() and not cancelEvent.is_set() and not self._is_shutting_down():
                        consumerThread.join(timeout=0.05)
                    if consumerThread.is_alive():
                        player = self._current_player()
                        if player is not None:
                            with suppress(Exception):
                                player.stop()
                        consumerThread.join(timeout=2.0)
            finally:
                if liveBridgeAcquired:
                    liveBridgeAcquired = False
                    self._release_bridge_from_live_speech()
            if consumerErrors and not cancelEvent.is_set():
                raise consumerErrors[0]

            audio = b"".join(audioParts) if (audioParts and not consumerThread.is_alive()) else b""
            if scheduledSampleIndexes and not cancelEvent.is_set():
                dispatcher.flush_remaining([index for _s, _seq, index in scheduledSampleIndexes])
                scheduledSampleIndexes.clear()
            if deferredMarkOffset >= 0 and not cancelEvent.is_set():
                notify_indexes_through(deferredMarkOffset, sync=self._isPaused)
                deferredMarkOffset = -1
            if pendingIndexes and not cancelEvent.is_set():
                dispatcher.flush_remaining([index for index, _charOffset in pendingIndexes])
                pendingIndexes.clear()
            expectedSegmentEnds = max(0, len(synthesisSegments) - 1)
            speechComplete = not cancelEvent.is_set() and is_complete_speech_result(
                speechResult,
                expectedSegmentEnds=expectedSegmentEnds,
            )
            if (
                isinstance(speechResult, dict)
                and speechResult.get("success") is True
                and speechResult.get("done") is True
                and not cancelEvent.is_set()
                and not speechComplete
            ):
                log.debugWarning(
                    "Google TTS speech completion rejected: expectedSegmentEnds=%d, actualSegmentEnds=%r.",
                    expectedSegmentEnds,
                    speechResult.get("segmentEnds"),
                )
            if speechComplete and segmentCacheKeys:
                expectedSegmentCount = len(synthesisSegments)
                if len(completedSegmentAudio) != expectedSegmentCount:
                    log.debugWarning(
                        "Google TTS segment cache skipped after boundary mismatch: expected=%d, actual=%d.",
                        expectedSegmentCount,
                        len(completedSegmentAudio),
                    )
                else:
                    for relativeIndex, segmentAudio in enumerate(completedSegmentAudio):
                        segmentIndex = cachedSegmentCount + relativeIndex
                        segmentKey = segmentCacheKeys[segmentIndex]
                        if (
                            segmentKey is not None
                            and len(segmentAudio) >= 64
                            and _pcm_has_audible_sample(segmentAudio, noiseFloor=noiseFloor)
                        ):
                            if (
                                self._put_cached_audio(
                                    segmentKey,
                                    segmentAudio,
                                    expectedEpoch=startCacheEpoch,
                                )
                                and debugSynth
                            ):
                                log.debug(
                                    "Google TTS short audio cache stored: kind=segment, index=%d, chars=%d, bytes=%d.",
                                    segmentIndex,
                                    len(originalHiddenSegments[segmentIndex]),
                                    len(segmentAudio),
                                )
            self._store_group_cache_if_complete(
                cacheKey,
                audio,
                speechComplete=speechComplete and not cancelEvent.is_set(),
                noiseFloor=noiseFloor,
                checkpoints=checkpointTracker.checkpoints,
                expectedEpoch=startCacheEpoch,
                chars=len(originalText),
                logAction="cache stored",
                debugEnabled=debugSynth,
            )
        finally:
            if liveCacheKeyTracked:
                self._clear_live_speaking_cache_key(cacheKey)

    def _wait_if_paused(self, cancelEvent: threading.Event | None = None) -> bool:
        if not getattr(self, "_isPaused", False):
            return True
        self._sync_player()
        pauseEvent = self._pause_resume_event()
        while getattr(self, "_isPaused", False) and not pauseEvent.is_set():
            if (
                (cancelEvent is not None and cancelEvent.is_set())
                or self._is_shutting_down()
                or self._active_cancel_set()
            ):
                return False
            pauseEvent.wait(timeout=0.05)
        return not (
            (cancelEvent is not None and cancelEvent.is_set()) or self._is_shutting_down() or self._active_cancel_set()
        )

    def _active_cancel_set(self) -> bool:
        cancelEvent = getattr(self, "_activeCancelEvent", None)
        return cancelEvent is not None and cancelEvent.is_set()

    @staticmethod
    def _player_feed_supports_on_done(player: Any) -> bool:
        if player is None:
            return False
        feed = getattr(player, "feed", None)
        if not callable(feed):
            return False
        try:
            params = inspect.signature(feed).parameters
        except (TypeError, ValueError):
            return False
        if "onDone" in params:
            return True
        return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())

    def _write_pcm_to_player(
        self,
        pcm: bytes,
        *,
        preparePlayer: Callable[[Any], None] | None = None,
        isSilence: bool = False,
        onDone: Callable[[], None] | None = None,
    ) -> bool:
        if not pcm or self._is_shutting_down() or self._active_cancel_set():
            return False
        pauseEvent = self._pause_resume_event()
        while not pauseEvent.is_set():
            if self._is_shutting_down() or self._active_cancel_set():
                return False
            pauseEvent.wait(timeout=0.05)

        def call_feed(targetPlayer: Any) -> None:
            if onDone is not None and self._player_feed_supports_on_done(targetPlayer):
                self._register_pending_feed_callback(onDone, targetPlayer)
                try:
                    targetPlayer.feed(pcm, onDone=onDone)
                except Exception:
                    self._unregister_pending_feed_callback(onDone)
                    raise
            else:
                targetPlayer.feed(pcm)

        with self._player_feed_lock():
            if self._is_shutting_down() or self._active_cancel_set():
                return False
            self._audioChunksSinceDeviceCheck += 1
            if self._audioChunksSinceDeviceCheck >= 50:
                self._ensure_current_output_device()
                self._audioChunksSinceDeviceCheck = 0
            elif self._audio_device_error():
                self._recreate_wave_player()
                self._audioChunksSinceDeviceCheck = 0
            player = self._current_player()
            if player is None or self._is_shutting_down() or self._active_cancel_set():
                return False
            if preparePlayer is not None:
                preparePlayer(player)
            try:
                call_feed(player)
                return True
            except Exception:
                if self._is_shutting_down() or self._active_cancel_set():
                    return False
                label = (
                    "WavePlayer.feed failed during silence; recreating WavePlayer and retrying."
                    if isSilence
                    else "WavePlayer.feed failed; recreating WavePlayer and retrying."
                )
                log.debugWarning(label, exc_info=True)
                self._recreate_wave_player()
                if self._is_shutting_down() or self._active_cancel_set():
                    return False
                retryPlayer = self._current_player()
                if retryPlayer is not None:
                    if preparePlayer is not None:
                        preparePlayer(retryPlayer)
                    try:
                        call_feed(retryPlayer)
                        return True
                    except Exception:
                        log.debugWarning(
                            "WavePlayer.feed retry failed during silence."
                            if isSilence
                            else "WavePlayer.feed retry failed.",
                            exc_info=True,
                        )
            return False

    def _feed_audio(self, pcm: bytes, *, onDone: Callable[[], None] | None = None) -> bool:
        return self._write_pcm_to_player(pcm, isSilence=False, onDone=onDone)

    def _feed_audio_with_indexes(
        self,
        pcm: bytes,
        indexes: list[_IndexMarker],
        totalCharacters: int,
        cancelEvent: threading.Event,
        checkpoints: tuple[tuple[int, int], ...] | None = None,
    ) -> None:
        if not indexes:
            self._feed_audio(pcm)
            return
        dispatcher = _SyncedIndexDispatcher(self, cancelEvent)
        if not pcm:
            dispatcher.flush_remaining([index for index, _charOffset in indexes])
            return
        totalBytes = len(pcm)
        totalCharacters = max(1, totalCharacters)
        groupedOffsets: list[tuple[int, list[Any]]] = []
        for index, charOffset in indexes:
            byteOffset = interpolate_byte_offset(charOffset, totalCharacters, totalBytes, checkpoints)
            if groupedOffsets and byteOffset <= groupedOffsets[-1][0]:
                groupedOffsets[-1][1].append(index)
            else:
                groupedOffsets.append((byteOffset, [index]))
        position = 0
        for byteOffset, dueIndexes in groupedOffsets:
            if cancelEvent.is_set():
                return
            chunk = pcm[position:byteOffset]
            position = byteOffset
            if not chunk and byteOffset == 0 and not dispatcher._hasFedAudio:
                dispatcher.notify_after_previous_audio(dueIndexes, deferIfEmpty=False)
            else:
                dispatcher.feed(chunk, dueIndexes)
        if not cancelEvent.is_set() and position < totalBytes:
            dispatcher.feed(pcm[position:])

    def _drain_player(self, *, preferSync: bool, failureMessage: str) -> None:
        """Flush pending WavePlayer audio under the feeder lock, recreating on error."""
        if self._is_shutting_down() or self._active_cancel_set():
            return
        with self._player_feed_lock():
            if self._is_shutting_down() or self._active_cancel_set():
                return
            player = self._current_player()
            if player is None:
                return
            try:
                if preferSync:
                    sync = getattr(player, "sync", None)
                    if sync is not None:
                        sync()
                        return
                player.idle()
            except Exception:
                if self._is_shutting_down() or self._active_cancel_set():
                    return
                log.debugWarning(failureMessage, exc_info=True)
                self._recreate_wave_player()

    def _sync_player(self) -> None:
        self._drain_player(
            preferSync=True,
            failureMessage="WavePlayer sync/idle failed; recreating WavePlayer.",
        )
        if not self._is_shutting_down() and not self._active_cancel_set():
            self._flush_pending_feed_callbacks()

    def _has_queued_speech(self) -> bool:
        with self._speechCondition:
            return bool(self._speechQueue)

    def _maybe_recycle_bridge_after_request(self) -> None:
        if self._shutdownEvent.is_set():
            return
        queueIdle = not self._has_queued_speech()
        try:
            recycled = self._bridge.maybe_recycle_runtime(allowIdleRecycle=queueIdle)
        except Exception:
            log.debugWarning("Could not recycle Google TTS Chromium runtime.", exc_info=True)
            return
        if not recycled:
            return
        self._clear_short_audio_cache()
        if not self._has_queued_speech() and not self._shutdownEvent.is_set():
            self._warm_current_voice_async(delay=_PRELOAD_RESUME_DELAY_SECONDS)

    def _finish_request_audio(self) -> None:
        if self._is_shutting_down() or self._active_cancel_set():
            return
        if self._has_queued_speech():
            self._sync_player()
            self._flush_pending_feed_callbacks()
            return
        self._drain_player(
            preferSync=False,
            failureMessage="WavePlayer.idle failed at end of request; recreating WavePlayer.",
        )
        self._flush_pending_feed_callbacks()

    def _short_cache_key(
        self,
        text: str,
        options: dict[str, Any],
        hiddenSegments: list[str] | None = None,
        pauseShorteningMode: str = _PAUSE_MODE_DO_NOT_SHORTEN,
        *,
        shortenLeadingSilence: bool | None = None,
    ) -> tuple[Any, ...] | None:
        return short_audio_cache_key(
            text,
            options,
            hiddenSegments,
            pauseShorteningMode,
            shortenLeadingSilence=shortenLeadingSilence,
        )

    def _segment_cache_key(
        self,
        text: str,
        options: dict[str, Any],
        pauseShorteningMode: str,
        *,
        hasPreviousSegment: bool,
        hasNextSegment: bool,
        trimLeadingSilence: bool = False,
        shortenLeadingSilence: bool | None = None,
    ) -> tuple[Any, ...] | None:
        return segment_audio_cache_key(
            text,
            options,
            pauseShorteningMode,
            hasPreviousSegment=hasPreviousSegment,
            hasNextSegment=hasNextSegment,
            trimLeadingSilence=trimLeadingSilence,
            shortenLeadingSilence=shortenLeadingSilence,
        )

    def _cache_epoch(self) -> int:
        cacheLock = getattr(self, "_cacheLock", None)
        if cacheLock is None:
            return int(getattr(self, "_shortAudioCacheEpoch", 0))
        with cacheLock:
            return int(getattr(self, "_shortAudioCacheEpoch", 0))

    def _has_cached_audio(self, key: tuple[Any, ...]) -> bool:
        cacheLock = getattr(self, "_cacheLock", None)
        if cacheLock is None:
            return False
        with cacheLock:
            return key in self._shortAudioCache

    def _get_cached_audio(self, key: tuple[Any, ...]) -> bytes | None:
        with self._cacheLock:
            audio = self._shortAudioCache.get(key)
            if audio is not None:
                self._shortAudioCacheHits += 1
                self._shortAudioCache.move_to_end(key)
                return audio
            self._shortAudioCacheMisses += 1
        return None

    def _get_cached_timepoints(self, key: tuple[Any, ...] | None) -> tuple[tuple[int, int], ...] | None:
        if key is None:
            return None
        cacheLock = getattr(self, "_cacheLock", None)
        tpCache = getattr(self, "_shortAudioTimepointsCache", None)
        if cacheLock is None or tpCache is None:
            return None
        with cacheLock:
            return tpCache.get(key)

    def _put_cached_audio(
        self,
        key: tuple[Any, ...],
        audio: bytes,
        *,
        checkpoints: tuple[tuple[int, int], ...] | None = None,
        expectedEpoch: int | None = None,
    ) -> bool:
        if not audio:
            return False
        if len(audio) > _SHORT_CACHE_MAX_BYTES:
            return False
        tpCache = getattr(self, "_shortAudioTimepointsCache", None)
        with self._cacheLock:
            if expectedEpoch is not None and int(getattr(self, "_shortAudioCacheEpoch", 0)) != expectedEpoch:
                return False
            oldAudio = self._shortAudioCache.pop(key, None)
            if oldAudio is not None:
                self._shortAudioCacheBytes -= len(oldAudio)
            if tpCache is not None:
                tpCache.pop(key, None)
            self._shortAudioCache[key] = audio
            if tpCache is not None and checkpoints:
                tpCache[key] = checkpoints
            self._shortAudioCacheBytes += len(audio)
            self._shortAudioCache.move_to_end(key)
            evictionsBefore = self._shortAudioCacheEvictions
            while (
                len(self._shortAudioCache) > _SHORT_CACHE_MAX_ITEMS
                or self._shortAudioCacheBytes > _SHORT_CACHE_MAX_BYTES
            ):
                removedKey, removedAudio = self._shortAudioCache.popitem(last=False)
                if tpCache is not None:
                    tpCache.pop(removedKey, None)
                self._shortAudioCacheBytes -= len(removedAudio)
                self._shortAudioCacheEvictions += 1
            if (
                self._shortAudioCacheEvictions != evictionsBefore
                and self._shortAudioCacheEvictions
                and self._shortAudioCacheEvictions % _SHORT_CACHE_STATS_LOG_INTERVAL == 0
                and _is_debug_for_synth_driver()
            ):
                log.debug(
                    "Google TTS short audio cache stats: items=%d, bytes=%d, hits=%d, misses=%d, evictions=%d",
                    len(self._shortAudioCache),
                    self._shortAudioCacheBytes,
                    self._shortAudioCacheHits,
                    self._shortAudioCacheMisses,
                    self._shortAudioCacheEvictions,
                )
            return True

    def _clear_short_audio_cache(self) -> None:
        cacheLock = getattr(self, "_cacheLock", None)
        if cacheLock is None:
            return
        tpCache = getattr(self, "_shortAudioTimepointsCache", None)
        with cacheLock:
            self._shortAudioCacheEpoch = int(getattr(self, "_shortAudioCacheEpoch", 0)) + 1
            if self._shortAudioCache:
                if _is_debug_for_synth_driver():
                    log.debug(
                        "Clearing Google TTS short audio cache: items=%d, bytes=%d, hits=%d, misses=%d, evictions=%d",
                        len(self._shortAudioCache),
                        self._shortAudioCacheBytes,
                        getattr(self, "_shortAudioCacheHits", 0),
                        getattr(self, "_shortAudioCacheMisses", 0),
                        getattr(self, "_shortAudioCacheEvictions", 0),
                    )
            self._shortAudioCache.clear()
            if tpCache is not None:
                tpCache.clear()
            self._shortAudioCacheBytes = 0
            self._shortAudioCacheHits = 0
            self._shortAudioCacheMisses = 0
            self._shortAudioCacheEvictions = 0
        self._cancel_prefetch(clearQueue=True, notify=False)

    def _build_shortener_context(
        self,
        options: dict[str, Any],
        pauseShorteningMode: str,
        synthesisSegments: list[str],
        *,
        cachedSegmentCount: int = 0,
        trimInitialLeadingSilence: bool = False,
        shortenLeadingSilence: bool | None = None,
    ) -> tuple[str, int, list[bool], bool, Any]:
        chromeRate = effective_chrome_rate(options)
        hasUnpunctuatedHiddenBoundary = len(synthesisSegments) > 1 and any(
            not self._ends_with_pause_punctuation(seg) for seg in synthesisSegments[:-1]
        )
        effectiveShortenerMode = (
            _PAUSE_MODE_SHORTEN_END_ONLY
            if pauseShorteningMode == _PAUSE_MODE_DO_NOT_SHORTEN
            and (hasUnpunctuatedHiddenBoundary or trimInitialLeadingSilence)
            else pauseShorteningMode
        )
        packageId = ""
        voiceId = str(options.get("voiceId") or "")
        if voiceId:
            with self._catalog_lock(), suppress(KeyError, AttributeError):
                packageId = self.catalog.package_for_voice(voiceId).id
        keepSilenceMs = keep_silence_ms_for_rate(effectiveShortenerMode, chromeRate)
        noiseFloor = pause_silence_noise_floor(packageId, options)
        minPauseTriggerMs = (
            min_pause_trigger_ms_for_rate(chromeRate) if effectiveShortenerMode == _PAUSE_MODE_SHORTEN_ALL else 0
        )
        segmentHasInternalPunct = (
            [text_has_internal_pause_punctuation(seg) for seg in synthesisSegments]
            if effectiveShortenerMode == _PAUSE_MODE_SHORTEN_ALL
            else [False] * len(synthesisSegments)
        )
        needPunctuationMarks = effectiveShortenerMode == _PAUSE_MODE_SHORTEN_ALL and any(segmentHasInternalPunct)
        shortenInitialLeadingSilence = effectiveShortenerMode == _PAUSE_MODE_SHORTEN_ALL or (
            pauseShorteningMode == _PAUSE_MODE_SHORTEN_END_ONLY
            and cachedSegmentCount == 0
            and shortenLeadingSilence is not False
        )
        silenceShortener = create_pcm_silence_shortener(
            effectiveShortenerMode,
            SAMPLE_RATE,
            keepSilenceMs,
            noiseFloor=noiseFloor,
            minPauseTriggerMs=minPauseTriggerMs,
            trimLeadingSilence=trimInitialLeadingSilence,
            shortenLeadingSilence=shortenInitialLeadingSilence,
            punctuationGuided=effectiveShortenerMode == _PAUSE_MODE_SHORTEN_ALL,
            shortenInternalPauses=segmentHasInternalPunct[0] if segmentHasInternalPunct else False,
        )
        return (
            effectiveShortenerMode,
            noiseFloor,
            segmentHasInternalPunct,
            needPunctuationMarks,
            silenceShortener,
        )

    @staticmethod
    def _record_shortener_timepoint(
        silenceShortener: Any,
        text: str,
        clampedOffset: int,
        clampedSample: int,
        prevMarkCharOffset: int | None,
        prevMarkSampleOffset: int | None,
    ) -> tuple[int | None, int | None]:
        isPausePunct, _spanEnd = mark_starts_pause_punctuation(text, clampedOffset)
        if isPausePunct:
            silenceShortener.note_timepoint(clampedSample, isPausePunctuation=True)
        elif not mark_is_non_word_continuation(text, clampedOffset):
            hadOpenPunct = silenceShortener.has_open_punctuation_window
            silenceShortener.note_timepoint(clampedSample, isPausePunctuation=False)
            if (
                not hadOpenPunct
                and prevMarkCharOffset is not None
                and prevMarkSampleOffset is not None
                and clampedOffset > prevMarkCharOffset
                and any(is_pause_punctuation_at(text, pos) for pos in range(prevMarkCharOffset, clampedOffset))
            ):
                silenceShortener.note_punctuation_window(
                    prevMarkSampleOffset,
                    clampedSample,
                    requireMinTrigger=True,
                )
        else:
            silenceShortener.note_timepoint(clampedSample, isPausePunctuation=False, isContinuation=True)
        if prevMarkCharOffset is None or clampedOffset >= prevMarkCharOffset:
            return clampedOffset, clampedSample
        return prevMarkCharOffset, prevMarkSampleOffset

    def _prefetch_state(self) -> tuple[threading.Condition, deque[dict[str, Any]]]:
        cond = getattr(self, "_prefetchCondition", None)
        pending = getattr(self, "_prefetchQueue", None)
        if cond is None or pending is None:
            cond = threading.Condition()
            pending = deque()
            self._prefetchCondition = cond
            self._prefetchQueue = pending
            self._prefetchGeneration = 0
            self._liveBridgeSpeaking = False
            self._activePrefetchKey = None
            self._activePrefetchCancel = None
            self._activePrefetchDone = None
            self._prefetchThread = None
        return cond, pending

    def _is_speech_active(self) -> bool:
        speechCond = getattr(self, "_speechCondition", None)
        if speechCond is None:
            return False
        with speechCond:
            return getattr(self, "_activeCancelEvent", None) is not None or bool(getattr(self, "_speechQueue", ()))

    def _cancel_prefetch(self, *, clearQueue: bool = True, notify: bool = False) -> None:
        cond = getattr(self, "_prefetchCondition", None)
        if cond is None:
            return
        with cond:
            if clearQueue:
                self._prefetchGeneration = int(getattr(self, "_prefetchGeneration", 0)) + 1
                pending = getattr(self, "_prefetchQueue", None)
                if pending is not None:
                    pending.clear()
            activeCancel = getattr(self, "_activePrefetchCancel", None)
            if activeCancel is not None:
                activeCancel.set()
            if notify:
                cond.notify_all()

    def _drop_queued_prefetch_key(self, cacheKey: tuple[Any, ...]) -> None:
        cond = getattr(self, "_prefetchCondition", None)
        if cond is None:
            return
        with cond:
            pending = getattr(self, "_prefetchQueue", None)
            if not pending:
                return
            remaining = [item for item in pending if item.get("cacheKey") != cacheKey]
            if len(remaining) != len(pending):
                pending.clear()
                pending.extend(remaining)

    def _wait_for_matching_prefetch(
        self,
        cacheKey: tuple[Any, ...],
        cancelEvent: threading.Event,
    ) -> bool:
        cond = getattr(self, "_prefetchCondition", None)
        if cond is None:
            return False
        with cond:
            if getattr(self, "_activePrefetchKey", None) != cacheKey:
                return False
            activeDone = getattr(self, "_activePrefetchDone", None)
            activeCancel = getattr(self, "_activePrefetchCancel", None)
        if activeDone is None:
            return False
        while not activeDone.wait(timeout=0.02):
            if cancelEvent.is_set() or self._is_shutting_down():
                if activeCancel is not None:
                    activeCancel.set()
                return False
        return not cancelEvent.is_set() and not self._is_shutting_down()

    @staticmethod
    def _shorten_leading_silence_override(pauseMode: str, pauseShorteningMode: str) -> bool | None:
        if pauseMode == _PAUSE_MODE_DO_NOT_SHORTEN and pauseShorteningMode == _PAUSE_MODE_SHORTEN_END_ONLY:
            return False
        return None

    @staticmethod
    def _flush_shortener_end(silenceShortener: Any, pauseShorteningMode: str) -> bytes:
        if pauseShorteningMode == _PAUSE_MODE_DO_NOT_SHORTEN:
            return bytes(silenceShortener.flush_boundary(shortenPause=False))
        return bytes(silenceShortener.finish())

    def _store_group_cache_if_complete(
        self,
        cacheKey: tuple[Any, ...] | None,
        audio: bytes,
        *,
        speechComplete: bool,
        noiseFloor: int,
        checkpoints: Sequence[tuple[int, int]],
        expectedEpoch: int,
        chars: int,
        logAction: str,
        debugEnabled: bool | None = None,
    ) -> bool:
        if (
            cacheKey is None
            or not speechComplete
            or len(audio) < 64
            or not _pcm_has_audible_sample(audio, noiseFloor=noiseFloor)
        ):
            return False
        stored = self._put_cached_audio(
            cacheKey,
            audio,
            checkpoints=tuple(checkpoints) if checkpoints else None,
            expectedEpoch=expectedEpoch,
        )
        if stored and (_is_debug_for_synth_driver() if debugEnabled is None else debugEnabled):
            log.debug(
                "Google TTS short audio %s: kind=group, chars=%d, bytes=%d.",
                logAction,
                chars,
                len(audio),
            )
        return stored

    def _acquire_bridge_for_live_speech(
        self,
        cancelEvent: threading.Event,
        cacheKey: tuple[Any, ...] | None = None,
    ) -> bool:
        if cancelEvent.is_set() or self._is_shutting_down():
            return False
        cond, pending = self._prefetch_state()
        with cond:
            self._liveBridgeSpeaking = True
            self._liveSpeakingCacheKey = cacheKey
            if cacheKey is not None and pending:
                remaining = [item for item in pending if item.get("cacheKey") != cacheKey]
                if len(remaining) != len(pending):
                    pending.clear()
                    pending.extend(remaining)
            activeCancel = getattr(self, "_activePrefetchCancel", None)
            activeDone = getattr(self, "_activePrefetchDone", None)
            if activeCancel is not None:
                activeCancel.set()
        if activeDone is not None:
            deadline = time.monotonic() + _PREFETCH_CANCEL_WAIT_SECONDS
            while not activeDone.wait(timeout=0.01):
                if cancelEvent.is_set() or self._is_shutting_down():
                    self._release_bridge_from_live_speech(clearLiveCacheKey=True)
                    return False
                if time.monotonic() >= deadline:
                    break
        if cancelEvent.is_set() or self._is_shutting_down():
            self._release_bridge_from_live_speech(clearLiveCacheKey=True)
            return False
        return True

    def _release_bridge_from_live_speech(self, *, clearLiveCacheKey: bool = False) -> None:
        cond = getattr(self, "_prefetchCondition", None)
        if cond is None:
            return
        with cond:
            self._liveBridgeSpeaking = False
            if clearLiveCacheKey:
                self._liveSpeakingCacheKey = None
            cond.notify_all()

    def _clear_live_speaking_cache_key(self, cacheKey: tuple[Any, ...] | None) -> None:
        cond = getattr(self, "_prefetchCondition", None)
        if cond is None:
            return
        with cond:
            if getattr(self, "_liveSpeakingCacheKey", None) == cacheKey:
                self._liveSpeakingCacheKey = None

    def _register_speech_queued_hook(self) -> None:
        self._unregister_speech_queued_hook()
        if self._is_shutting_down():
            return
        extensionsMod = sys.modules.get("speech.extensions")
        if extensionsMod is None:
            with suppress(Exception):
                from speech import extensions as extensionsMod
        preSpeechQueued = getattr(extensionsMod, "pre_speechQueued", None) if extensionsMod is not None else None
        registerFn = getattr(preSpeechQueued, "register", None)
        if preSpeechQueued is not None and callable(registerFn):
            handler = self._on_speech_queued
            try:
                registerFn(handler)
            except Exception:
                log.debugWarning("Could not register Google TTS pre_speechQueued hook.", exc_info=True)
            else:
                self._speechQueuedHandler = handler
                self._speechQueuedExtension = preSpeechQueued
                return
        # Fallback for NVDA 2024.1-2024.4 where speech.extensions.pre_speechQueued is absent.
        speechMod = sys.modules.get("speech.speech")
        if speechMod is None:
            with suppress(Exception):
                from speech import speech as speechMod
        speechPkg = sys.modules.get("speech")
        speechManager = (getattr(speechMod, "_manager", None) if speechMod is not None else None) or (
            getattr(speechPkg, "_manager", None) if speechPkg is not None else None
        )
        originalSpeak = getattr(speechManager, "speak", None) if speechManager is not None else None
        if speechManager is None or not callable(originalSpeak):
            return
        hadInstanceAttr = "speak" in getattr(speechManager, "__dict__", {})
        patchActive = [True]
        driverRef: list[SynthDriver | None] = [self]

        @functools.wraps(originalSpeak)
        def wrapped_manager_speak(*args: Any, **kwargs: Any) -> Any:
            driver = driverRef[0]
            if patchActive[0] and driver is not None:
                speechSequence = kwargs.get("speechSequence", args[0] if args else None)
                priority = kwargs.get("priority", args[1] if len(args) > 1 else 0)
                try:
                    driver._on_speech_queued(speechSequence=speechSequence, priority=priority)
                except Exception:
                    log.debug("Google TTS queued-speech prefetch hook ignored error.", exc_info=True)
            return originalSpeak(*args, **kwargs)

        try:
            speechManager.speak = wrapped_manager_speak
        except Exception:
            log.debugWarning("Could not attach Google TTS SpeechManager.speak fallback hook.", exc_info=True)
            return
        self._speechManagerFallbackPatch = (
            speechManager,
            originalSpeak,
            wrapped_manager_speak,
            patchActive,
            hadInstanceAttr,
            driverRef,
        )

    def _unregister_speech_queued_hook(self) -> None:
        ext = getattr(self, "_speechQueuedExtension", None)
        handler = getattr(self, "_speechQueuedHandler", None)
        self._speechQueuedExtension = None
        self._speechQueuedHandler = None
        if ext is not None and handler is not None:
            unregisterFn = getattr(ext, "unregister", None)
            if callable(unregisterFn):
                with suppress(Exception):
                    unregisterFn(handler)
        patch = getattr(self, "_speechManagerFallbackPatch", None)
        self._speechManagerFallbackPatch = None
        if patch is not None:
            speechManager, originalSpeak, wrapper, patchActive, hadInstanceAttr, driverRef = patch
            patchActive[0] = False
            driverRef[0] = None
            with suppress(Exception):
                if getattr(speechManager, "speak", None) is wrapper:
                    if hadInstanceAttr:
                        speechManager.speak = originalSpeak
                    else:
                        delattr(speechManager, "speak")

    def _on_speech_queued(
        self,
        speechSequence: Sequence[Any] | None = None,
        priority: Any = 0,
        *_args: Any,
        **_kwargs: Any,
    ) -> None:
        if self._is_shutting_down() or getattr(self, "_isPaused", False) or not speechSequence:
            return
        try:
            priorityVal = int(priority)
        except (TypeError, ValueError):
            priorityVal = 0
        # Spri.NOW (2) interrupts current speech immediately; do not prefetch it.
        if priorityVal >= 2:
            return
        try:
            items = list(speechSequence)
        except TypeError:
            return
        if not items:
            return
        (
            endUtteranceCls,
            profileTriggerCls,
            baseCallbackCls,
            cancellableCls,
            suppressNormCls,
        ) = _speech_command_types()
        speechActive = self._is_speech_active()
        # When idle, utterance 0 is about to be pushed synchronously to speak(),
        # so only prefetch utterance 1 after a real EndUtteranceCommand boundary.
        if not speechActive and endUtteranceCls is None:
            return
        targetUtteranceIndex = 0 if speechActive else 1
        shouldSwitchVoiceFn = _speech_manager_should_switch_voice()
        allowLangChange = True if shouldSwitchVoiceFn is None else bool(shouldSwitchVoiceFn())
        currentUtteranceIndex = 0
        hasCurrentUtteranceContent = False
        activeParams: dict[type[Any], Any] = {}
        replayedParams: list[Any] = []
        cleanedSeq: list[Any] = []
        cancellables: list[Any] = []
        rawTextChars = 0
        paramCommandTypes = (
            CharacterModeCommand,
            LangChangeCommand,
            language_detector.GoogleTtsProfileLangCommand,
            RateCommand,
            PitchCommand,
            VolumeCommand,
        )
        for item in items:
            if profileTriggerCls is not None and isinstance(item, profileTriggerCls):
                return
            if endUtteranceCls is not None and isinstance(item, endUtteranceCls):
                if not hasCurrentUtteranceContent:
                    continue
                if currentUtteranceIndex == targetUtteranceIndex:
                    break
                currentUtteranceIndex += 1
                hasCurrentUtteranceContent = False
                replayedParams = list(activeParams.values())
                continue
            if suppressNormCls is not None and isinstance(item, suppressNormCls):
                continue
            if cancellableCls is not None and isinstance(item, cancellableCls):
                hasCurrentUtteranceContent = True
                if currentUtteranceIndex == targetUtteranceIndex:
                    if _is_cancellable_command_cancelled(item):
                        return
                    cancellables.append(item)
                continue
            if baseCallbackCls is not None and isinstance(item, baseCallbackCls):
                hasCurrentUtteranceContent = True
                if currentUtteranceIndex == targetUtteranceIndex:
                    cleanedSeq.append(IndexCommand(0))
                continue
            if isinstance(item, paramCommandTypes):
                if isinstance(item, LangChangeCommand) and not allowLangChange:
                    continue
                hasCurrentUtteranceContent = True
                if _is_default_synth_param(item):
                    activeParams.pop(type(item), None)
                else:
                    activeParams[type(item)] = item
                if currentUtteranceIndex == targetUtteranceIndex:
                    cleanedSeq.append(item)
                continue
            if isinstance(item, str):
                hasCurrentUtteranceContent = True
                if currentUtteranceIndex == targetUtteranceIndex:
                    rawTextChars += len(item)
                    if rawTextChars > _PREFETCH_MAX_CHARS * 2:
                        return
                    cleanedSeq.append(item)
                continue
            if isinstance(item, PhonemeCommand):
                hasCurrentUtteranceContent = True
                if currentUtteranceIndex == targetUtteranceIndex:
                    if item.text:
                        rawTextChars += len(item.text)
                        if rawTextChars > _PREFETCH_MAX_CHARS * 2:
                            return
                    cleanedSeq.append(item)
                continue
            if isinstance(item, (BreakCommand, IndexCommand)):
                hasCurrentUtteranceContent = True
                if currentUtteranceIndex == targetUtteranceIndex:
                    cleanedSeq.append(item)
                continue
            hasCurrentUtteranceContent = True
        if currentUtteranceIndex < targetUtteranceIndex or rawTextChars <= 0:
            return
        if replayedParams:
            cleanedSeq = [*replayedParams, *cleanedSeq]
        candidate: dict[str, Any] = {
            "sequence": cleanedSeq,
            "cancellables": cancellables,
            "voice": self._current_speaker_id(),
            "rate": self._rate,
            "rateBoost": self._rateBoost,
            "pitch": self._pitch,
            "volume": self._volume,
            "pauseMode": self._pauseMode,
            "cacheEpoch": self._cache_epoch(),
            "enqueuedAt": time.monotonic(),
            "cacheKey": None,
        }
        cond, pending = self._prefetch_state()
        with cond:
            if self._is_shutting_down():
                return
            if priorityVal == 1:
                pending.appendleft(candidate)
                while len(pending) > _PREFETCH_MAX_QUEUED:
                    pending.pop()
            elif len(pending) < _PREFETCH_MAX_QUEUED:
                pending.append(candidate)
            else:
                return
            prefetchThread = getattr(self, "_prefetchThread", None)
            if prefetchThread is None or not prefetchThread.is_alive():
                prefetchThread = threading.Thread(
                    name="googleTtsForNvda.prefetch",
                    target=self._prefetch_loop,
                    daemon=True,
                )
                self._prefetchThread = prefetchThread
                try:
                    prefetchThread.start()
                except Exception:
                    self._prefetchThread = None
                    log.debug("Could not start Google TTS prefetch thread.", exc_info=True)
                    return
            cond.notify_all()

    def _resolve_prefetch_chunk(
        self,
        candidate: dict[str, Any],
    ) -> tuple[str, dict[str, Any], str, bool | None, bool, tuple[Any, ...]] | None:
        if any(_is_cancellable_command_cancelled(cmd) for cmd in candidate.get("cancellables") or ()):
            return None
        if time.monotonic() - float(candidate.get("enqueuedAt", 0.0)) > _PREFETCH_STALE_SECONDS:
            return None
        if self._cache_epoch() != candidate.get("cacheEpoch"):
            return None
        pauseMode = str(candidate["pauseMode"])
        dummyCancel = threading.Event()
        for kind, payload in self._iter_speech_chunks(
            candidate["sequence"],
            candidate["voice"],
            candidate["rate"],
            candidate["rateBoost"],
            candidate["pitch"],
            candidate["volume"],
            pauseMode,
            dummyCancel,
        ):
            if kind != "text":
                continue
            text, options, indexes, hiddenSegments, pauseShorteningMode = payload
            text = _normalize_mathematical_alphanumeric(text)
            if not text or len(text) > _PREFETCH_MAX_CHARS or hiddenSegments:
                return None
            shortenLeadingSilence = self._shorten_leading_silence_override(pauseMode, pauseShorteningMode)
            cacheKey = self._short_cache_key(
                text,
                options,
                None,
                pauseShorteningMode,
                shortenLeadingSilence=shortenLeadingSilence,
            )
            if cacheKey is None or self._has_cached_audio(cacheKey):
                return None
            hasInternalIndexes = any(0 < charOffset < len(text) for _index, charOffset in (indexes or ()))
            return (text, options, pauseShorteningMode, shortenLeadingSilence, hasInternalIndexes, cacheKey)
        return None

    def _prefetch_single_group(
        self,
        text: str,
        options: dict[str, Any],
        pauseShorteningMode: str,
        shortenLeadingSilence: bool | None,
        hasInternalIndexes: bool,
        cacheKey: tuple[Any, ...],
        startCacheEpoch: int,
        prefetchCancel: threading.Event,
    ) -> None:
        isConnected = getattr(self._bridge, "is_connected", None)
        if callable(isConnected) and not isConnected():
            return
        (
            effectiveShortenerMode,
            noiseFloor,
            _segmentHasInternalPunct,
            needPunctuationMarks,
            silenceShortener,
        ) = self._build_shortener_context(
            options,
            pauseShorteningMode,
            [text],
            cachedSegmentCount=0,
            trimInitialLeadingSilence=False,
            shortenLeadingSilence=shortenLeadingSilence,
        )
        audioParts: list[bytes] = []
        rawSamplesReceived = 0
        postShortenBytesFed = 0
        prevMarkCharOffset: int | None = None
        prevMarkSampleOffset: int | None = None
        checkpointTracker = _CheckpointTracker(enabled=True)

        def push_processed(pcm: bytes) -> None:
            nonlocal postShortenBytesFed
            if pcm:
                audioParts.append(pcm)
                postShortenBytesFed += len(pcm)

        def on_audio(payload: bytes) -> None:
            nonlocal rawSamplesReceived
            if prefetchCancel.is_set() or self._is_shutting_down():
                return
            payloadLen = len(payload) - (len(payload) % 2)
            if payloadLen <= 0:
                return
            chunkStart = rawSamplesReceived
            chunkSamples = payloadLen // 2
            chunkEnd = chunkStart + chunkSamples
            rawSamplesReceived = chunkEnd
            if checkpointTracker.next_due_sample(chunkEnd) is None:
                processed = (
                    silenceShortener.feed(payload[:payloadLen])
                    if silenceShortener is not None
                    else payload[:payloadLen]
                )
                push_processed(processed)
                return
            offsetInChunkBytes = 0
            while (boundarySample := checkpointTracker.next_due_sample(chunkEnd)) is not None:
                splitSample = max(chunkStart, min(chunkEnd, boundarySample))
                splitByte = (splitSample - chunkStart) * 2
                subPayload = payload[offsetInChunkBytes:splitByte]
                offsetInChunkBytes = splitByte
                processed = (
                    silenceShortener.feed(subPayload) if (silenceShortener is not None and subPayload) else subPayload
                )
                push_processed(processed)
                checkpointTracker.advance_up_to(boundarySample, postShortenBytesFed)
            if offsetInChunkBytes < payloadLen:
                tailPayload = payload[offsetInChunkBytes:payloadLen]
                processed = silenceShortener.feed(tailPayload) if silenceShortener is not None else tailPayload
                push_processed(processed)

        def on_mark(charOffset: int, sampleOffset: int | None = None) -> None:
            nonlocal prevMarkCharOffset, prevMarkSampleOffset
            if prefetchCancel.is_set() or self._is_shutting_down() or sampleOffset is None:
                return
            clampedOffset = max(0, min(len(text), charOffset))
            clampedSample = max(0, int(sampleOffset))
            if silenceShortener is not None and effectiveShortenerMode == _PAUSE_MODE_SHORTEN_ALL:
                prevMarkCharOffset, prevMarkSampleOffset = self._record_shortener_timepoint(
                    silenceShortener,
                    text,
                    clampedOffset,
                    clampedSample,
                    prevMarkCharOffset,
                    prevMarkSampleOffset,
                )
            checkpointTracker.note_mark(clampedOffset, clampedSample, rawSamplesReceived, postShortenBytesFed)

        needMarks = needPunctuationMarks or hasInternalIndexes
        speechResult = _call_compat(
            self._bridge.speak,
            text,
            options,
            on_audio,
            prefetchCancel,
            onMark=on_mark if needMarks else None,
            allowReconnect=False,
        )
        if prefetchCancel.is_set() or self._is_shutting_down():
            return
        if silenceShortener is not None:
            push_processed(self._flush_shortener_end(silenceShortener, pauseShorteningMode))
        checkpointTracker.advance_up_to(rawSamplesReceived + 10**9, postShortenBytesFed)
        audio = b"".join(audioParts)
        self._store_group_cache_if_complete(
            cacheKey,
            audio,
            speechComplete=is_complete_speech_result(speechResult, expectedSegmentEnds=0),
            noiseFloor=noiseFloor,
            checkpoints=checkpointTracker.checkpoints,
            expectedEpoch=startCacheEpoch,
            chars=len(text),
            logAction="prefetched",
        )

    def _prefetch_loop(self) -> None:
        cond, pending = self._prefetch_state()
        while not self._is_shutting_down():
            with cond:
                while (
                    not pending or getattr(self, "_liveBridgeSpeaking", False) or getattr(self, "_isPaused", False)
                ) and not self._is_shutting_down():
                    cond.wait(timeout=0.5)
                if self._is_shutting_down():
                    return
                candidate = pending.popleft()
                popGeneration = int(getattr(self, "_prefetchGeneration", 0))
            if self._has_queued_speech():
                with cond:
                    if (
                        not self._is_shutting_down()
                        and int(getattr(self, "_prefetchGeneration", 0)) == popGeneration
                        and len(pending) < _PREFETCH_MAX_QUEUED
                    ):
                        pending.appendleft(candidate)
                    cond.wait(timeout=0.05)
                continue
            try:
                resolved = self._resolve_prefetch_chunk(candidate)
            except Exception:
                log.debug("Google TTS prefetch candidate resolution failed.", exc_info=True)
                continue
            if resolved is None:
                continue
            text, options, pauseShorteningMode, shortenLeadingSilence, hasInternalIndexes, cacheKey = resolved
            startCacheEpoch = int(candidate.get("cacheEpoch", self._cache_epoch()))
            prefetchCancel = threading.Event()
            prefetchDone = threading.Event()
            with cond:
                if self._is_shutting_down() or int(getattr(self, "_prefetchGeneration", 0)) != popGeneration:
                    continue
                if getattr(self, "_liveSpeakingCacheKey", None) == cacheKey:
                    continue
                if getattr(self, "_liveBridgeSpeaking", False) or getattr(self, "_isPaused", False):
                    if len(pending) < _PREFETCH_MAX_QUEUED:
                        candidate["cacheKey"] = cacheKey
                        pending.appendleft(candidate)
                    continue
                self._activePrefetchKey = cacheKey
                self._activePrefetchCancel = prefetchCancel
                self._activePrefetchDone = prefetchDone
            try:
                if (
                    self._cache_epoch() == startCacheEpoch
                    and not self._has_cached_audio(cacheKey)
                    and not any(_is_cancellable_command_cancelled(cmd) for cmd in candidate.get("cancellables") or ())
                ):
                    self._prefetch_single_group(
                        text,
                        options,
                        pauseShorteningMode,
                        shortenLeadingSilence,
                        hasInternalIndexes,
                        cacheKey,
                        startCacheEpoch,
                        prefetchCancel,
                    )
            except CdpCancelled:
                if _is_debug_for_synth_driver():
                    log.debug("Google TTS short audio prefetch cancelled: chars=%d.", len(text))
            except Exception:
                log.debug("Google TTS short audio prefetch skipped after error.", exc_info=True)
            finally:
                with cond:
                    if getattr(self, "_activePrefetchDone", None) is prefetchDone:
                        self._activePrefetchKey = None
                        self._activePrefetchCancel = None
                        self._activePrefetchDone = None
                    prefetchDone.set()
                    cond.notify_all()

    def _feed_silence(self, milliseconds: int) -> None:
        if milliseconds <= 0 or self._is_shutting_down() or self._active_cancel_set():
            return
        frameCount = int(SAMPLE_RATE * milliseconds / 1000)
        if frameCount <= 0:
            return

        def _disable_leading_silence_trimming(player: Any) -> None:
            # Keep WASAPI from trimming injected pause frames.
            startTrimming = getattr(player, "startTrimmingLeadingSilence", None)
            if callable(startTrimming):
                with suppress(Exception):
                    startTrimming(False)

        self._write_pcm_to_player(
            b"\x00\x00" * frameCount,
            preparePlayer=_disable_leading_silence_trimming,
            isSilence=True,
        )

    def _auto_detect_profile_for_text(
        self,
        text: str,
        activeVoice: str,
        activeLanguage: str | None,
        baseVoice: str,
        rate: int,
        rateBoost: bool,
        pitch: int,
        volume: int,
    ) -> dict[str, Any]:
        text = _normalize_mathematical_alphanumeric(text)
        # Unmarked commands can be NVDA's normalized copies of Google profile commands.
        # External NVDA/app language changes are ignored by _iter_speech_chunks when disabled.
        if not self._auto_language_detection_enabled():
            return self._speech_profile(activeVoice, rate, rateBoost, pitch, volume)
        candidateLanguages = self._auto_language_candidates()
        if not candidateLanguages:
            return self._speech_profile(activeVoice, rate, rateBoost, pitch, volume)
        targetLanguage: str | None = None
        if activeLanguage:
            targetLanguage = self._auto_language_candidate_for_language(activeLanguage, candidateLanguages) or None
            if not targetLanguage:
                return self._speech_profile(activeVoice, rate, rateBoost, pitch, volume)
        elif activeVoice != baseVoice:
            with self._catalog_lock():
                try:
                    voiceLanguage = self.catalog.language_for_voice(activeVoice)
                except KeyError:
                    voiceLanguage = ""
            targetLanguage = (
                self._auto_language_candidate_for_language(voiceLanguage, candidateLanguages) if voiceLanguage else ""
            ) or None
            if not targetLanguage:
                return self._speech_profile(activeVoice, rate, rateBoost, pitch, volume)
        elif len(candidateLanguages) == 1:
            targetLanguage = candidateLanguages[0]
        else:
            preferredLanguage = self._auto_language_preferred(candidateLanguages, activeVoice)
            targetLanguage = (
                self._detect_auto_language(text, candidateLanguages, preferredLanguage) or preferredLanguage
            )
        return self._auto_language_profile(
            targetLanguage,
            activeVoice,
            rate,
            rateBoost,
            pitch,
            volume,
        )

    def _speech_profile(
        self,
        voice: str,
        rate: int,
        rateBoost: bool,
        pitch: int,
        volume: int,
    ) -> dict[str, Any]:
        return {
            "voice": voice,
            "rate": audio_math.clamp_int(rate, 50, 0, 100),
            "rateBoost": audio_math.coerce_bool(rateBoost, False),
            "pitch": audio_math.clamp_int(pitch, 50, 0, 100),
            "volume": audio_math.clamp_int(volume, 100, 0, 100),
        }

    def _auto_language_profile(
        self,
        language: str | None,
        fallbackVoice: str,
        fallbackRate: int,
        fallbackRateBoost: bool,
        fallbackPitch: int,
        fallbackVolume: int,
    ) -> dict[str, Any]:
        with self._catalog_lock():
            return standby._auto_language_profile(
                self.catalog,
                language,
                fallbackVoice,
                fallbackRate,
                fallbackRateBoost,
                fallbackPitch,
                fallbackVolume,
                speakersByLanguage=self._speakersByLanguage,
                availableLanguages=self.availableLanguages,
                defaultVoice=self._current_speaker_id(),
            )

    def _voice_matches_language(self, voice: str, language: str | None) -> bool:
        with self._catalog_lock():
            return standby._voice_matches_language(self.catalog, voice, language)

    def _auto_language_notice_message(self) -> str:
        return _(
            "Voice settings are managed by automatic language profiles. "
            "Open the Google TTS For NVDA category in NVDA Settings to configure them."
        )

    def _get_notice(self) -> str:
        return self._auto_language_notice_message()

    def _set_notice(self, value: str) -> None:
        return

    def _auto_language_detection_enabled(self) -> bool:
        return standby._auto_language_detection_enabled()

    def _auto_language_profile_for_language(self, language: str | None) -> dict[str, Any]:
        return standby._auto_language_profile_for_language(language)

    def _auto_language_candidates(self) -> list[str]:
        return standby._select_auto_language_candidates(self.availableLanguages)

    def _auto_language_preferred(self, candidateLanguages: list[str], fallbackVoice: str) -> str:
        with self._catalog_lock():
            return standby._select_auto_language_preferred(candidateLanguages, fallbackVoice, self.catalog)

    def _auto_language_candidate_for_language(self, language: str | None, candidateLanguages: list[str]) -> str:
        if not language or not candidateLanguages:
            return ""
        matched = language_detector._candidate_for_language(language, candidateLanguages)
        if matched is not None:
            return matched
        languageKeys = self._language_match_keys(language)
        for candidate in candidateLanguages:
            if self._language_match_keys(candidate).intersection(languageKeys):
                return candidate
        return ""

    def _detect_auto_language(
        self,
        text: str,
        candidateLanguages: list[str],
        preferredLanguage: str | None = None,
    ) -> str | None:
        cldLanguage = language_detector.detect_language(
            text,
            candidateLanguages,
            preferredLanguage=preferredLanguage,
        )
        if cldLanguage is not None:
            return cldLanguage
        if not _has_language_words(text):
            return None
        candidateByRoot: dict[str, str] = {}
        if preferredLanguage and preferredLanguage in candidateLanguages:
            candidateByRoot[self._language_root(preferredLanguage)] = preferredLanguage
        for language in candidateLanguages:
            candidateByRoot.setdefault(self._language_root(language), language)
        scores = {root: 0 for root in candidateByRoot}
        for token in _LANGUAGE_WORD_RE.findall(text):
            root, score = self._language_token_signal(token, set(candidateByRoot))
            if root is not None and root in scores:
                scores[root] += score
        if not scores:
            return None
        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        bestRoot, bestScore = ranked[0]
        secondScore = ranked[1][1] if len(ranked) > 1 else 0
        if bestScore < _AUTO_DETECT_MIN_SCORE or bestScore - secondScore < _AUTO_DETECT_MIN_MARGIN:
            return None
        return candidateByRoot[bestRoot]

    def _language_token_signal(self, token: str, candidateRoots: set[str]) -> tuple[str | None, int]:
        return _language_token_signal(token, candidateRoots, is_url_token=self._looks_like_url_token)

    def _language_root(self, language: str | None) -> str:
        return language_utils.language_root(language)

    def _speech_options(
        self,
        rate: int,
        pitch: int,
        volume: int,
        voice: str | None = None,
        rateBoost: bool | None = None,
    ) -> dict[str, Any]:
        rateBoostVal = bool(self._rateBoost if rateBoost is None else rateBoost)
        with self._catalog_lock():
            return standby._speech_options(
                self.catalog,
                rate,
                pitch,
                volume,
                voice or self._current_speaker_id(),
                rateBoostVal,
            )

    def _voice_for_language(self, lang: str | None, fallbackVoice: str) -> str:
        with self._catalog_lock():
            return standby._voice_for_language(
                self.catalog,
                lang,
                fallbackVoice,
                speakersByLanguage=self._speakersByLanguage,
                availableLanguages=self.availableLanguages,
                defaultVoice=self._current_speaker_id(),
            )

    def _language_match_keys(self, language: str | None) -> set[str]:
        return language_detector.language_match_keys(language)

    def _get_voice(self) -> str:
        return self.__voice

    def _on_voice_or_variant_changed(self) -> None:
        self._clear_short_audio_cache()
        self._reload_voice_dict()
        self._warm_current_voice_async(delay=_PRELOAD_RESUME_DELAY_SECONDS)

    def _set_voice(self, value: str) -> None:
        with self._catalog_lock():
            if value not in self.availableVoices:
                value = next(iter(self.availableVoices), "")
            self.__voice = value
            self._availableVariants = self._build_available_variants(value)
            if getattr(self, "_SynthDriver__variant", "") not in self._availableVariants:
                self.__variant = next(iter(self._availableVariants), "")
        self._on_voice_or_variant_changed()

    def _get_variant(self) -> str:
        return self._current_speaker_id()

    def _set_variant(self, value: str) -> None:
        with self._catalog_lock():
            variants = self._getAvailableVariants()
            if value in variants:
                self.__variant = value
            else:
                self.__variant = next(iter(variants), "")
        self._on_voice_or_variant_changed()

    def _reload_voice_dict(self) -> None:
        if speechDictHandler is None:
            return
        definitions = getattr(speechDictHandler, "definitions", None)
        loadVoiceDict = (getattr(definitions, "loadVoiceDict", None) if definitions is not None else None) or getattr(
            speechDictHandler, "loadVoiceDict", None
        )
        if callable(loadVoiceDict):
            with suppress(Exception):
                _call_compat(loadVoiceDict, self)

    def _getAvailableVariants(self, *args: Any, **kwargs: Any) -> OrderedDict[str, VoiceInfo]:
        return self._build_available_variants(self.__voice)

    def _current_speaker_id(self) -> str:
        with self._catalog_lock():
            variants = self._build_available_variants(getattr(self, "_SynthDriver__voice", ""))
            if getattr(self, "_SynthDriver__variant", "") in variants:
                return self.__variant
            self._availableVariants = variants
            self.__variant = next(iter(variants), "")
            return self.__variant

    def _warmup_voice_ids(self) -> list[str]:
        currentVoice = self._current_speaker_id()
        if not self._auto_language_detection_enabled():
            return self._warmup_voice_ids_for_voice(currentVoice)
        candidateLanguages = self._auto_language_candidates_in_warmup_order(currentVoice)

        def _package_id_for_voice(warmupVoiceId: str) -> str:
            with self._catalog_lock():
                return self.catalog.package_for_voice(warmupVoiceId).id

        return standby._collect_warmup_voice_ids(
            currentVoice,
            candidateLanguages,
            lambda language: str(
                self._auto_language_profile(
                    language,
                    currentVoice,
                    self._rate,
                    self._rateBoost,
                    self._pitch,
                    self._volume,
                ).get("voice")
                or ""
            ),
            self._warmup_voice_ids_for_voice,
            _package_id_for_voice,
            logLabel="preload",
        )

    def _auto_language_candidates_in_warmup_order(self, currentVoice: str) -> list[str]:
        candidateLanguages = self._auto_language_candidates()
        if len(candidateLanguages) <= 1:
            return candidateLanguages
        return standby._order_warmup_candidates(
            candidateLanguages,
            self._auto_language_preferred(candidateLanguages, currentVoice),
        )

    def _warmup_voice_ids_for_voice(self, voiceId: str, seenPackages: set[str] | None = None) -> list[str]:
        with self._catalog_lock():
            return standby._warmup_voice_ids_for_voice(
                self.catalog,
                voiceId,
                seenPackages,
                speakersByPackage=self._speakersByPackage,
                logLabel="preload",
            )

    def _warmup_options_for_voice_ids(self, voiceIds: list[str]) -> list[dict[str, Any]]:
        return standby._warmup_options_for_voice_ids(
            voiceIds,
            lambda voiceId: self._speech_options(self._rate, self._pitch, 0, voiceId, self._rateBoost),
            logLabel="preload",
        )

    def _warm_current_voice_async(self, delay: float = 0.0) -> None:
        if self._shutdownEvent.is_set():
            return
        priorityVoiceIds = self._warmup_voice_ids()
        priorityOptionsList = self._warmup_options_for_voice_ids(priorityVoiceIds)
        if not priorityOptionsList:
            return
        with self._warmup_lock():
            if self._shutdownEvent.is_set() or self._has_queued_speech():
                return
            with suppress(Exception):
                self._warmupCancelEvent.set()
            cancelEvent = threading.Event()
            self._warmupCancelEvent = cancelEvent
            warmupThreads = getattr(self, "_warmupThreads", None)
            if warmupThreads is None:
                warmupThreads = set()
                self._warmupThreads = warmupThreads

            def preload_options(optionsList: list[dict[str, Any]]) -> bool:
                for options in optionsList:
                    if cancelEvent.is_set() or self._shutdownEvent.is_set():
                        return False
                    try:
                        warmupOptions = dict(options)
                        warmupOptions["warmupText"] = _VOICE_WARMUP_TEXT
                        self._bridge.preload_voice(warmupOptions, cancelEvent)
                    except CdpCancelled:
                        log.debug("Google TTS voice preload cancelled.")
                        return False
                    except Exception:
                        log.debugWarning("Google TTS voice preload failed.", exc_info=True)
                return True

            def warm() -> None:
                try:
                    if delay > 0 and cancelEvent.wait(delay):
                        return
                    try:
                        self._bridge.ensure_connection(cancelEvent=cancelEvent)
                    except CdpCancelled:
                        log.debug("Google TTS bridge eager connection cancelled.")
                        return
                    except Exception as exc:
                        detail = str(getattr(exc, "technicalDetail", "") or "")
                        if detail:
                            log.debugWarning("Google TTS bridge eager connection failed: %s", detail, exc_info=True)
                        else:
                            log.debugWarning("Google TTS bridge eager connection failed.", exc_info=True)
                        if (
                            not cancelEvent.is_set()
                            and not self._shutdownEvent.is_set()
                            and not self._fallbackTriggered
                        ):
                            try:
                                runtimeAvailable = ChromeTtsBridge.browser_runtime_available()
                            except Exception:
                                runtimeAvailable = False
                            if not runtimeAvailable:
                                self._trigger_fatal_fallback_async(_user_friendly_runtime_error_message(exc))
                        return
                    if cancelEvent.is_set() or self._shutdownEvent.is_set():
                        return
                    preload_options(priorityOptionsList)
                finally:
                    current = threading.current_thread()
                    with self._warmup_lock():
                        warmupThreads.discard(current)
                        if getattr(self, "_warmupThread", None) is current:
                            self._warmupThread = None

            thread = threading.Thread(name="googleTtsForNvda.preload", target=warm, daemon=True)
            warmupThreads.add(thread)
            self._warmupThread = thread
            try:
                thread.start()
            except Exception:
                warmupThreads.discard(thread)
                if getattr(self, "_warmupThread", None) is thread:
                    self._warmupThread = None
                raise

    def _get_language(self) -> str:
        with self._catalog_lock():
            currentVoice = getattr(self, "_SynthDriver__voice", "")
        if self._auto_language_detection_enabled():
            candidateLanguages = self._auto_language_candidates()
            if len(candidateLanguages) == 1:
                return language_utils.resolve_nvda_locale(candidateLanguages[0])
            if candidateLanguages:
                preferredLanguage = self._auto_language_preferred(candidateLanguages, currentVoice)
                if preferredLanguage:
                    return language_utils.resolve_nvda_locale(preferredLanguage)
        return language_utils.resolve_nvda_locale(currentVoice)

    def _get_rate(self) -> int:
        return self._rate

    def _set_rate(self, value: int) -> None:
        self._rate = audio_math.clamp_int(value, self._rate, 0, 100)

    def _get_rateBoost(self) -> bool:
        return self._rateBoost

    def _set_rateBoost(self, value: bool) -> None:
        self._rateBoost = audio_math.coerce_bool(value, False)

    def _get_pitch(self) -> int:
        return self._pitch

    def _set_pitch(self, value: int) -> None:
        self._pitch = audio_math.clamp_int(value, self._pitch, 0, 100)

    def _get_volume(self) -> int:
        return self._volume

    def _set_volume(self, value: int) -> None:
        self._volume = audio_math.clamp_int(value, self._volume, 0, 100)
        player = self._current_player()
        if player is not None:
            with suppress(Exception):
                player.setVolume(all=1.0)

    def _get_availablePausemodes(self, *args: Any, **kwargs: Any) -> OrderedDict[str, StringParameterInfo]:
        return self._pauseModes

    def _get_pauseMode(self) -> str:
        return self._pauseMode

    def _set_pauseMode(self, value: str) -> None:
        value = str(value)
        pauseMode = value if value in self._pauseModes else _PAUSE_MODE_DO_NOT_SHORTEN
        if pauseMode == self._pauseMode:
            return
        self._pauseMode = pauseMode
        self._clear_short_audio_cache()
