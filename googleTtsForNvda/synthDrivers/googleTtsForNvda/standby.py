from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    import config  # type: ignore
except Exception:  # pragma: no cover - used when imported standalone outside NVDA.
    config = None  # type: ignore

try:
    import globalVars  # type: ignore
except Exception:  # pragma: no cover - used when imported standalone outside NVDA.
    globalVars = None  # type: ignore

from . import language_detector, language_utils, voice_store
from .audio_math import (
    build_speech_options,
    clamp_int,
    coerce_bool,
)
from .bridge import (
    CONFIG_AUTO_LANGUAGE_CANDIDATES,
    CONFIG_AUTO_LANGUAGE_DETECTION,
    CONFIG_AUTO_LANGUAGE_PREFERRED,
    CONFIG_AUTO_LANGUAGE_PROFILES,
    CONFIG_SECTION,
    DEFAULT_AUTO_LANGUAGE_CANDIDATES,
    DEFAULT_AUTO_LANGUAGE_DETECTION,
    DEFAULT_AUTO_LANGUAGE_PREFERRED,
    DEFAULT_AUTO_LANGUAGE_PROFILES,
    DEFAULT_KEEP_BROWSER_RUNTIME_READY,
    SYNTH_NAME,
    CdpCancelled,
    ChromeTtsBridge,
    configured_browser_runtime,
    configured_keep_browser_runtime_ready,
)
from .catalog import CATALOG_PATH, ENGINE_DIR, ENGINE_VERSION, VoiceCatalog
from .language_utils import get_nvda_logger
from .watcher import DirectoryChangeWatcher

log = get_nvda_logger()

ADDON_DIR = Path(__file__).resolve().parents[2]
_VOICE_WARMUP_TEXT = " "


def keep_browser_runtime_ready_enabled() -> bool:
    if globalVars is not None:
        try:
            if globalVars.appArgs.secure:
                return False
        except Exception:
            log.debugWarning("Could not read NVDA secure-mode state for Google TTS standby.", exc_info=True)
            return False
    try:
        return configured_keep_browser_runtime_ready()
    except Exception:
        log.debugWarning("Could not read Google TTS standby browser runtime setting.", exc_info=True)
        return DEFAULT_KEEP_BROWSER_RUNTIME_READY


def _is_bridge_healthy(bridge: Any) -> bool:
    if bridge is None:
        return False
    safeForStandby = getattr(bridge, "safe_for_standby_release", None)
    isConnected = getattr(bridge, "is_connected", None)
    return (safeForStandby() if callable(safeForStandby) else True) and (
        isConnected() if callable(isConnected) else True
    )


def _installed_catalog() -> VoiceCatalog | None:
    fullCatalog = VoiceCatalog.load()
    installedPackages = voice_store.installed_packages(fullCatalog)
    catalog = VoiceCatalog(installedPackages)
    if not catalog.speakers:
        return None
    return catalog


def _wasm_engine_signature() -> tuple[Any, ...]:
    """Return a fingerprint of the WASM TTS engine directory.

    Includes the pinned engine version, the engine directory modification time,
    and the catalog file modification time so that replacing the engine files
    or editing the voice catalog forces standby to discard the stale bridge
    and warm a fresh one.
    """
    try:
        engine_mtime = ENGINE_DIR.stat().st_mtime_ns
    except OSError:
        engine_mtime = 0
    try:
        catalog_mtime = CATALOG_PATH.stat().st_mtime_ns
    except OSError:
        catalog_mtime = 0
    return (ENGINE_VERSION, engine_mtime, catalog_mtime)


def _catalog_signature(catalog: VoiceCatalog) -> tuple[Any, ...]:
    packageSignature = tuple(
        (package.id, package.compressedSize, package.sha256Checksum, package.dependentVoiceId)
        for package in catalog.packages
    )
    try:
        warmupSignature = tuple(_warmup_voice_ids(catalog, _current_speech_state(catalog)))
    except Exception:
        log.debugWarning("Could not build Google TTS standby warmup signature.", exc_info=True)
        warmupSignature = ()
    return (configured_browser_runtime(), _wasm_engine_signature(), packageSignature, warmupSignature)


def _speakers_by_package(catalog: VoiceCatalog) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = {}
    for speaker in catalog.speakers:
        grouped.setdefault(speaker.packageId, []).append(speaker)
    return grouped


def _speakers_for_language_map(
    speakersByLanguage: dict[str, list[Any]],
    language: str | None,
) -> list[Any]:
    if not language:
        return []
    speakers = speakersByLanguage.get(language)
    if speakers is not None:
        return list(speakers)
    normalizedLanguage = language_utils.normalize_language(language)
    if normalizedLanguage:
        for speakerLanguage, languageSpeakers in speakersByLanguage.items():
            if language_utils.normalize_language(speakerLanguage) == normalizedLanguage:
                return list(languageSpeakers)
        aliasCandidates = set(language_detector._subtag_alias_candidates(normalizedLanguage))
        if aliasCandidates:
            aliasMatches: list[Any] = []
            for speakerLanguage, languageSpeakers in speakersByLanguage.items():
                if language_utils.normalize_language(speakerLanguage) in aliasCandidates:
                    aliasMatches.extend(languageSpeakers)
            if aliasMatches:
                return aliasMatches
    matches: list[Any] = []
    for speakerLanguage, languageSpeakers in speakersByLanguage.items():
        if language_detector.language_matches(speakerLanguage, language):
            matches.extend(languageSpeakers)
    return matches


def _speakers_for_language(catalog: VoiceCatalog, language: str | None) -> list[Any]:
    if not language:
        return []
    return _speakers_for_language_map(catalog.voices_by_language(), language)


def _available_languages(catalog: VoiceCatalog) -> list[str]:
    return sorted(
        catalog.voices_by_language(),
        key=lambda lang: (
            language_utils.visible_language_sort_key(language_utils.get_language_display_name(lang)),
            lang.lower(),
        ),
    )


def _configured_synth_section() -> Any:
    try:
        return config.conf["speech"][SYNTH_NAME]
    except Exception:
        return {}


def _initial_voice(catalog: VoiceCatalog) -> str:
    available = _available_languages(catalog)
    try:
        configured = str(_configured_synth_section().get("voice") or "")
        if configured in available:
            return configured
    except Exception:
        pass
    if "en-US" in available:
        return "en-US"
    return next(iter(available), "")


def _variant_for_language(catalog: VoiceCatalog, language: str) -> str:
    variantIds = [speaker.id for speaker in _speakers_for_language(catalog, language)]
    if not variantIds and catalog.speakers:
        variantIds = [catalog.speakers[0].id]
    try:
        configured = str(_configured_synth_section().get("variant") or "")
        if configured in variantIds:
            return configured
    except Exception:
        pass
    return variantIds[0] if variantIds else ""


def _current_speech_state(catalog: VoiceCatalog) -> dict[str, Any]:
    section = _configured_synth_section()
    language = _initial_voice(catalog)
    voice = _variant_for_language(catalog, language)
    return {
        "voice": voice,
        "rate": clamp_int(section.get("rate"), 50, 0, 100),
        "rateBoost": coerce_bool(section.get("rateBoost"), False),
        "pitch": clamp_int(section.get("pitch"), 50, 0, 100),
        "volume": clamp_int(section.get("volume"), 100, 0, 100),
    }


def _auto_language_detection_enabled() -> bool:
    try:
        value = config.conf[CONFIG_SECTION][CONFIG_AUTO_LANGUAGE_DETECTION]
    except Exception:
        return DEFAULT_AUTO_LANGUAGE_DETECTION
    return coerce_bool(value, DEFAULT_AUTO_LANGUAGE_DETECTION)


def _auto_language_profiles() -> dict[str, dict[str, Any]]:
    try:
        rawValue = config.conf[CONFIG_SECTION][CONFIG_AUTO_LANGUAGE_PROFILES]
    except Exception:
        rawValue = DEFAULT_AUTO_LANGUAGE_PROFILES
    try:
        parsed = json.loads(str(rawValue or "{}"))
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    profiles: dict[str, dict[str, Any]] = {}
    for rawLanguage, rawProfile in parsed.items():
        languageKey = language_utils.normalize_language(str(rawLanguage))
        if languageKey and isinstance(rawProfile, dict):
            profiles[languageKey] = dict(rawProfile)
    return profiles


def _auto_language_profile_for_language(language: str | None) -> dict[str, Any]:
    languageKey = language_utils.normalize_language(language)
    if not languageKey:
        return {}
    profiles = _auto_language_profiles()
    profile = profiles.get(languageKey)
    if profile is not None:
        return profile
    matchedKey = language_detector._candidate_for_language(languageKey, list(profiles))
    if matchedKey is not None:
        return profiles[matchedKey]
    languageKeys = language_detector.language_match_keys(languageKey)
    for profileLanguage, profile in profiles.items():
        if language_detector.language_match_keys(profileLanguage).intersection(languageKeys):
            return profile
    return {}


def _select_auto_language_candidates(availableLanguages: Any) -> list[str]:
    profiles = _auto_language_profiles()
    try:
        if config is None:
            raise RuntimeError("NVDA config unavailable")
        rawValue = str(config.conf[CONFIG_SECTION][CONFIG_AUTO_LANGUAGE_CANDIDATES])
    except Exception:
        rawValue = DEFAULT_AUTO_LANGUAGE_CANDIDATES
    availableByKey = {language_utils.normalize_language(language): language for language in availableLanguages}
    if profiles:
        return [
            availableByKey[languageKey]
            for languageKey, profile in profiles.items()
            if languageKey in availableByKey and coerce_bool(profile.get("enabled"), False)
        ]
    return [
        availableByKey[key]
        for code in language_utils.parse_language_codes(rawValue)
        if (key := language_utils.normalize_language(code)) in availableByKey
    ]


def _auto_language_candidates(catalog: VoiceCatalog) -> list[str]:
    return _select_auto_language_candidates(_available_languages(catalog))


def _select_auto_language_preferred(
    candidateLanguages: list[str],
    fallbackVoice: str,
    catalog: VoiceCatalog,
) -> str:
    try:
        if config is None:
            raise RuntimeError("NVDA config unavailable")
        configured = str(config.conf[CONFIG_SECTION][CONFIG_AUTO_LANGUAGE_PREFERRED])
    except Exception:
        configured = DEFAULT_AUTO_LANGUAGE_PREFERRED
    configuredKey = language_utils.normalize_language(configured)
    for language in candidateLanguages:
        if language_utils.normalize_language(language) == configuredKey:
            return language
    try:
        fallbackLanguage = catalog.language_for_voice(fallbackVoice)
    except Exception:
        fallbackLanguage = fallbackVoice
    fallbackRoot = language_utils.language_root(fallbackLanguage)
    for language in candidateLanguages:
        if language_utils.language_root(language) == fallbackRoot:
            return language
    return candidateLanguages[0] if candidateLanguages else fallbackLanguage


def _auto_language_preferred(catalog: VoiceCatalog, candidateLanguages: list[str], fallbackVoice: str) -> str:
    return _select_auto_language_preferred(candidateLanguages, fallbackVoice, catalog)


def _order_warmup_candidates(candidateLanguages: list[str], preferredLanguage: str) -> list[str]:
    if len(candidateLanguages) <= 1:
        return candidateLanguages
    orderedLanguages = list(candidateLanguages)
    if preferredLanguage in orderedLanguages:
        orderedLanguages.remove(preferredLanguage)
        orderedLanguages.insert(0, preferredLanguage)
    return orderedLanguages


def _auto_language_candidates_in_warmup_order(catalog: VoiceCatalog, currentVoice: str) -> list[str]:
    candidateLanguages = _auto_language_candidates(catalog)
    if len(candidateLanguages) <= 1:
        return candidateLanguages
    return _order_warmup_candidates(
        candidateLanguages,
        _auto_language_preferred(catalog, candidateLanguages, currentVoice),
    )


def _voice_matches_language(catalog: VoiceCatalog, voice: str, language: str | None) -> bool:
    if not language:
        return True
    try:
        voiceLanguage = catalog.language_for_voice(voice)
    except Exception:
        return False
    return language_detector.language_matches(voiceLanguage, language)


def _voice_for_language(
    catalog: VoiceCatalog,
    language: str | None,
    fallbackVoice: str,
    *,
    speakersByLanguage: dict[str, list[Any]] | None = None,
    availableLanguages: set[str] | None = None,
    defaultVoice: str | None = None,
) -> str:
    languageMap = catalog.voices_by_language() if speakersByLanguage is None else speakersByLanguage
    if not language:
        return _speaker_for_voice_or_language(
            catalog,
            fallbackVoice,
            speakersByLanguage=languageMap,
            defaultVoice=defaultVoice,
        )
    normalizedLanguage = language_utils.normalize_language(language)
    if not normalizedLanguage:
        return _speaker_for_voice_or_language(
            catalog,
            fallbackVoice,
            speakersByLanguage=languageMap,
            defaultVoice=defaultVoice,
        )
    fallbackVoice = _speaker_for_voice_or_language(
        catalog,
        fallbackVoice,
        speakersByLanguage=languageMap,
        defaultVoice=defaultVoice,
    )
    if not fallbackVoice:
        for speaker in _speakers_for_language_map(languageMap, normalizedLanguage):
            return speaker.id
        return ""
    try:
        fallbackSpeaker = catalog.speaker_for_voice(fallbackVoice)
    except Exception:
        fallbackSpeaker = None
    if fallbackSpeaker is not None and language_detector.language_matches(fallbackSpeaker.language, normalizedLanguage):
        return fallbackVoice
    for speaker in _speakers_for_language_map(languageMap, normalizedLanguage):
        return speaker.id
    # Language redirect: map unsupported locale to best available alternative.
    knownLanguages = set(languageMap) if availableLanguages is None else availableLanguages
    redirected = language_detector.redirect_language(normalizedLanguage, knownLanguages)
    if redirected:
        for speaker in _speakers_for_language_map(languageMap, redirected):
            return speaker.id
    rootLanguage = normalizedLanguage.split("-", 1)[0]
    if fallbackSpeaker is not None and language_utils.language_root(fallbackSpeaker.language) == rootLanguage:
        return fallbackVoice
    for languageKey, speakers in languageMap.items():
        if language_utils.language_root(languageKey) == rootLanguage:
            return speakers[0].id
    return fallbackVoice


def _speaker_for_voice_or_language(
    catalog: VoiceCatalog,
    value: str | None,
    *,
    speakersByLanguage: dict[str, list[Any]] | None = None,
    defaultVoice: str | None = None,
) -> str:
    if value:
        try:
            return catalog.speaker_for_voice(value).id
        except Exception:
            pass
        languageMap = catalog.voices_by_language() if speakersByLanguage is None else speakersByLanguage
        for speaker in _speakers_for_language_map(languageMap, value):
            return speaker.id
    if defaultVoice is not None:
        return defaultVoice
    return catalog.speakers[0].id if catalog.speakers else ""


def _auto_language_profile(
    catalog: VoiceCatalog,
    language: str | None,
    fallbackVoice: str,
    fallbackRate: int,
    fallbackRateBoost: bool,
    fallbackPitch: int,
    fallbackVolume: int,
    *,
    speakersByLanguage: dict[str, list[Any]] | None = None,
    availableLanguages: Any = None,
    defaultVoice: str | None = None,
) -> dict[str, Any]:
    profile = _auto_language_profile_for_language(language)
    voice = str(profile.get("voice") or "")
    if not _voice_matches_language(catalog, voice, language):
        voice = _voice_for_language(
            catalog,
            language,
            fallbackVoice,
            speakersByLanguage=speakersByLanguage,
            availableLanguages=availableLanguages,
            defaultVoice=defaultVoice,
        )
    return {
        "voice": voice,
        "rate": clamp_int(profile.get("rate"), fallbackRate, 0, 100),
        "rateBoost": coerce_bool(profile.get("rateBoost"), fallbackRateBoost),
        "pitch": clamp_int(profile.get("pitch"), fallbackPitch, 0, 100),
        "volume": clamp_int(profile.get("volume"), fallbackVolume, 0, 100),
    }


def _voice_id_for_package(
    catalog: VoiceCatalog,
    speakersByPackage: dict[str, list[Any]],
    packageId: str,
    preferredSpeaker: str | None = None,
) -> str:
    speakers = speakersByPackage.get(packageId, [])
    fallbackVoiceId = speakers[0].id if speakers else ""
    for speaker in speakers:
        if preferredSpeaker and speaker.speaker == preferredSpeaker:
            return speaker.id
    return fallbackVoiceId


def _warmup_voice_ids_for_voice(
    catalog: VoiceCatalog,
    voiceId: str,
    seenPackages: set[str] | None = None,
    *,
    speakersByPackage: dict[str, list[Any]] | None = None,
    logLabel: str = "standby preload",
) -> list[str]:
    if seenPackages is None:
        seenPackages = set()
    try:
        speaker = catalog.speaker_for_voice(voiceId)
        package = catalog.package_for_voice(voiceId)
    except Exception:
        log.debugWarning("Could not resolve Google TTS %s voice %s.", logLabel, voiceId, exc_info=True)
        return []
    if package.id in seenPackages:
        return []
    seenPackages.add(package.id)
    voiceIds: list[str] = []
    if package.dependentVoiceId:
        packageMap = _speakers_by_package(catalog) if speakersByPackage is None else speakersByPackage
        dependencyVoiceId = _voice_id_for_package(
            catalog,
            packageMap,
            package.dependentVoiceId,
            speaker.speaker,
        )
        if dependencyVoiceId:
            voiceIds.extend(
                _warmup_voice_ids_for_voice(
                    catalog,
                    dependencyVoiceId,
                    seenPackages,
                    speakersByPackage=packageMap,
                    logLabel=logLabel,
                )
            )
    if voiceId not in voiceIds:
        voiceIds.append(voiceId)
    return voiceIds


def _collect_warmup_voice_ids(
    currentVoice: str,
    candidateLanguages: list[str],
    resolveProfileVoice: Callable[[str], str],
    expandVoiceIds: Callable[[str], list[str]],
    resolvePackageId: Callable[[str], str],
    *,
    logLabel: str = "standby preload",
) -> list[str]:
    if not candidateLanguages:
        return expandVoiceIds(currentVoice)
    voiceIds: list[str] = []
    seenPackages: set[str] = set()
    for language in candidateLanguages:
        voiceId = resolveProfileVoice(language)
        if not voiceId:
            continue
        for warmupVoiceId in expandVoiceIds(voiceId):
            try:
                packageId = resolvePackageId(warmupVoiceId)
            except Exception:
                log.debugWarning(
                    "Could not resolve Google TTS %s package for %s.",
                    logLabel,
                    warmupVoiceId,
                    exc_info=True,
                )
                continue
            if packageId in seenPackages:
                continue
            seenPackages.add(packageId)
            voiceIds.append(warmupVoiceId)
    return voiceIds or [currentVoice]


def _warmup_voice_ids(catalog: VoiceCatalog, state: dict[str, Any]) -> list[str]:
    currentVoice = str(state["voice"])
    if not _auto_language_detection_enabled():
        return _warmup_voice_ids_for_voice(catalog, currentVoice)
    candidateLanguages = _auto_language_candidates_in_warmup_order(catalog, currentVoice)
    return _collect_warmup_voice_ids(
        currentVoice,
        candidateLanguages,
        lambda language: str(
            _auto_language_profile(
                catalog,
                language,
                currentVoice,
                int(state["rate"]),
                bool(state["rateBoost"]),
                int(state["pitch"]),
                int(state["volume"]),
            ).get("voice")
            or ""
        ),
        lambda voiceId: _warmup_voice_ids_for_voice(catalog, voiceId),
        lambda warmupVoiceId: catalog.package_for_voice(warmupVoiceId).id,
    )


def _speech_options(
    catalog: VoiceCatalog,
    rate: int,
    pitch: int,
    volume: int,
    voice: str,
    rateBoost: bool,
) -> dict[str, Any]:
    speaker = catalog.speaker_for_voice(voice)
    package = catalog.package_for_voice(speaker.id)
    options = build_speech_options(
        speaker_id=speaker.id,
        speaker_name=speaker.name,
        lang=speaker.language,
        package_id=package.id,
        rate=rate,
        pitch=pitch,
        volume=volume,
        rateBoost=rateBoost,
    )
    return options


def _warmup_options_for_voice_ids(
    voiceIds: list[str],
    buildOptions: Callable[[str], dict[str, Any]],
    *,
    logLabel: str = "standby preload",
) -> list[dict[str, Any]]:
    optionsList: list[dict[str, Any]] = []
    for voiceId in voiceIds:
        try:
            optionsList.append(buildOptions(voiceId))
        except Exception:
            log.debugWarning("Could not prepare Google TTS %s options for %s.", logLabel, voiceId, exc_info=True)
    return optionsList


def _warmup_options(catalog: VoiceCatalog) -> list[dict[str, Any]]:
    state = _current_speech_state(catalog)
    return _warmup_options_for_voice_ids(
        _warmup_voice_ids(catalog, state),
        lambda voiceId: _speech_options(
            catalog,
            int(state["rate"]),
            int(state["pitch"]),
            0,
            voiceId,
            bool(state["rateBoost"]),
        ),
        logLabel="standby preload",
    )


def _refresh_reason_requires_runtime_restart(reason: str) -> bool:
    if not reason.startswith("watched directory changed"):
        return False
    prefix = "watched directory changed: "
    if reason.startswith(prefix):
        changedPathText = reason[len(prefix) :].strip()
        if changedPathText:
            try:
                changedPath = Path(changedPathText).resolve()
                voicesDir = voice_store.voice_dir().resolve()
                addonDir = ADDON_DIR.resolve()
                if changedPath == voicesDir and voicesDir != addonDir:
                    # Voice folder edits (.download temp files, etc.) still go through
                    # _catalog_signature() and restart only when installed voices change.
                    return False
            except OSError:
                pass
    return True


class _StandbyRuntimeManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._bridge: ChromeTtsBridge | None = None
        self._signature: tuple[Any, ...] | None = None
        self._ready = False
        self._generation = 0
        self._cancelEvent: threading.Event | None = None
        self._worker: threading.Thread | None = None
        self._watcher: DirectoryChangeWatcher | None = None
        self._cleanupThreads: set[threading.Thread] = set()
        self._synthActive = False
        self._shutdown = True

    def initialize(self) -> None:
        with self._lock:
            self._shutdown = False

    def refresh_async(self, reason: str = "", *, force: bool = True) -> None:
        bridgeToTerminate: ChromeTtsBridge | None = None
        watcherToStop: DirectoryChangeWatcher | None = None
        previousWorker: threading.Thread | None = None
        worker: threading.Thread | None = None
        pendingGeneration = 0
        with self._lock:
            if self._shutdown:
                return
            if not keep_browser_runtime_ready_enabled() or self._synthActive:
                self._generation += 1
                bridgeToTerminate = self._clear_standby_locked(cancelWorker=True)
                watcherToStop = self._detach_watchers_locked()
                workerAlive = self._worker is not None and self._worker.is_alive()
                if workerAlive:
                    log.debug("Google TTS standby runtime refresh skipped while synth is active or disabled.")
                else:
                    self._worker = None
            elif not force and self._worker is not None and self._worker.is_alive():
                return
            else:
                self._generation += 1
                pendingGeneration = self._generation
                cancelEvent = threading.Event()
                previousWorker = self._worker
                workerAlive = previousWorker is not None and previousWorker.is_alive()
                self._cancel_current_worker_locked()
                watcherToStop = self._detach_watchers_locked()
                if workerAlive:
                    # A cancelled worker may still be unwinding a CDP request; do not let
                    # the replacement worker reuse the same browser bridge concurrently.
                    bridgeToTerminate = self._clear_standby_locked(cancelWorker=False)
                self._cancelEvent = cancelEvent
                worker = threading.Thread(
                    name="googleTtsForNvda.standby",
                    target=self._run_refresh,
                    args=(pendingGeneration, cancelEvent, reason),
                    daemon=True,
                )
                self._worker = worker
        self._stop_watcher(watcherToStop)
        self._terminate_bridge(bridgeToTerminate)
        if worker is None:
            return
        if (
            previousWorker is not None
            and previousWorker is not threading.current_thread()
            and hasattr(previousWorker, "join")
            and previousWorker.is_alive()
        ):
            previousWorker.join(timeout=0.5)
        abortedBridge: ChromeTtsBridge | None = None
        with self._lock:
            keepReady = keep_browser_runtime_ready_enabled()
            if (
                self._shutdown
                or self._synthActive
                or not keepReady
                or self._generation != pendingGeneration
                or self._worker is not worker
            ):
                if self._worker is worker:
                    self._worker = None
                if self._shutdown or not keepReady:
                    abortedBridge = self._clear_standby_locked(cancelWorker=False)
                worker = None
            else:
                try:
                    worker.start()
                except Exception:
                    if self._worker is worker:
                        self._worker = None
                    raise
        if abortedBridge is not None:
            self._dispose_detached_async(None, abortedBridge)

    def _dispose_detached_async(
        self,
        watcher: DirectoryChangeWatcher | None,
        bridge: ChromeTtsBridge | None,
    ) -> None:
        if watcher is None and bridge is None:
            return

        cleanupThread: threading.Thread | None = None

        def _cleanup() -> None:
            try:
                self._stop_watcher(watcher)
                self._terminate_bridge(bridge)
            finally:
                with self._lock:
                    if cleanupThread is not None:
                        self._cleanupThreads.discard(cleanupThread)

        cleanupThread = threading.Thread(
            name="googleTtsForNvda.standbyCleanup",
            target=_cleanup,
            daemon=True,
        )
        with self._lock:
            if self._shutdown:
                runInline = True
            else:
                runInline = False
                self._cleanupThreads.add(cleanupThread)
                try:
                    cleanupThread.start()
                except Exception:
                    self._cleanupThreads.discard(cleanupThread)
                    runInline = True
        if runInline:
            self._stop_watcher(watcher)
            self._terminate_bridge(bridge)

    def claim_bridge(self, catalog: VoiceCatalog) -> ChromeTtsBridge | None:
        bridgeToTerminate: ChromeTtsBridge | None = None
        watcherToStop: DirectoryChangeWatcher | None = None
        claimedBridge: ChromeTtsBridge | None = None
        with self._lock:
            if self._shutdown:
                return None
            self._synthActive = True
            self._generation += 1
            self._cancel_current_worker_locked()
            watcherToStop = self._detach_watchers_locked()
            signature = _catalog_signature(catalog)
            if (
                self._bridge is not None
                and self._ready
                and self._signature == signature
                and _is_bridge_healthy(self._bridge)
            ):
                claimedBridge = self._bridge
                self._bridge = None
                self._signature = None
                self._ready = False
            else:
                bridgeToTerminate = self._clear_standby_locked(cancelWorker=False)
        if claimedBridge is not None:
            self._dispose_detached_async(watcherToStop, None)
            return claimedBridge
        self._dispose_detached_async(watcherToStop, bridgeToTerminate)
        return None

    def note_synth_active(self) -> None:
        bridgeToTerminate: ChromeTtsBridge | None = None
        watcherToStop: DirectoryChangeWatcher | None = None
        with self._lock:
            if self._shutdown:
                return
            self._synthActive = True
            self._generation += 1
            self._cancel_current_worker_locked()
            watcherToStop = self._detach_watchers_locked()
            bridgeToTerminate = self._clear_standby_locked(cancelWorker=False)
        self._dispose_detached_async(watcherToStop, bridgeToTerminate)

    def release_synth_bridge(self, bridge: ChromeTtsBridge, catalog: VoiceCatalog) -> bool:
        previousBridge: ChromeTtsBridge | None = None
        watcherToStop: DirectoryChangeWatcher | None = None
        bridgeHealthy = _is_bridge_healthy(bridge)
        with self._lock:
            if self._shutdown or not keep_browser_runtime_ready_enabled() or not bridgeHealthy:
                self._synthActive = False
                return False
            self._synthActive = False
            self._generation += 1
            self._cancel_current_worker_locked()
            watcherToStop = self._detach_watchers_locked()
            previousBridge = self._bridge if self._bridge is not bridge else None
            self._bridge = bridge
            self._signature = _catalog_signature(catalog)
            self._ready = True
        self._dispose_detached_async(watcherToStop, previousBridge)
        self.refresh_async("Google TTS synth released its browser runtime")
        return True

    def release_synth_without_bridge(self, reason: str = "") -> None:
        watcherToStop: DirectoryChangeWatcher | None = None
        with self._lock:
            if self._shutdown:
                self._synthActive = False
                return
            self._synthActive = False
            self._generation += 1
            self._cancel_current_worker_locked()
            watcherToStop = self._detach_watchers_locked()
        self._dispose_detached_async(watcherToStop, None)
        self.refresh_async(reason or "Google TTS synth released without a reusable browser runtime")

    def terminate(self) -> None:
        bridgeToTerminate: ChromeTtsBridge | None
        watcherToStop: DirectoryChangeWatcher | None = None
        workerToJoin: threading.Thread | None = None
        with self._lock:
            self._shutdown = True
            self._synthActive = False
            self._generation += 1
            workerToJoin = self._worker
            bridgeToTerminate = self._clear_standby_locked(cancelWorker=True)
            watcherToStop = self._detach_watchers_locked()
        self._stop_watcher(watcherToStop)
        self._terminate_bridge(bridgeToTerminate)
        if (
            workerToJoin is not None
            and workerToJoin is not threading.current_thread()
            and hasattr(workerToJoin, "join")
            and workerToJoin.is_alive()
        ):
            workerToJoin.join(timeout=2.0)
        deadline = time.monotonic() + 2.0
        while True:
            with self._lock:
                cleanupThreadsToJoin = [
                    thread
                    for thread in self._cleanupThreads
                    if thread is not threading.current_thread() and thread.is_alive()
                ]
            if not cleanupThreadsToJoin:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            for cleanupThread in cleanupThreadsToJoin:
                cleanupThread.join(timeout=max(0.01, deadline - time.monotonic()))

    def _run_refresh(self, generation: int, cancelEvent: threading.Event, reason: str) -> None:
        bridgeForWorker: ChromeTtsBridge | None = None
        bridgeToTerminate: ChromeTtsBridge | None = None
        watcherToStop: DirectoryChangeWatcher | None = None
        try:
            needsCatalogCheck = False
            if not _refresh_reason_requires_runtime_restart(reason):
                with self._lock:
                    needsCatalogCheck = bool(
                        self._bridge is not None
                        and self._ready
                        and generation == self._generation
                        and not self._shutdown
                        and not self._synthActive
                    )
            catalog = _installed_catalog()
            if cancelEvent.is_set():
                raise CdpCancelled()
            if catalog is None:
                with self._lock:
                    if generation == self._generation:
                        bridgeToTerminate = self._clear_standby_locked(cancelWorker=False)
                        watcherToStop = self._finish_worker_and_start_watchers_locked(generation)
                return
            signature = _catalog_signature(catalog)
            if cancelEvent.is_set():
                raise CdpCancelled()
            if needsCatalogCheck:
                with self._lock:
                    if (
                        generation == self._generation
                        and not self._shutdown
                        and not self._synthActive
                        and self._bridge is not None
                        and self._ready
                        and self._signature == signature
                        and _is_bridge_healthy(self._bridge)
                    ):
                        watcherToStop = self._finish_worker_and_start_watchers_locked(generation)
                        log.debug("Google TTS standby browser runtime already warm, skipping refresh.")
                        return
            with self._lock:
                if generation != self._generation or self._shutdown or self._synthActive:
                    raise CdpCancelled()
                if (
                    self._bridge is not None
                    and self._signature == signature
                    and not _refresh_reason_requires_runtime_restart(reason)
                    and _is_bridge_healthy(self._bridge)
                ):
                    bridgeForWorker = self._bridge
                    self._ready = False
                else:
                    bridgeToTerminate = self._bridge
                    bridgeForWorker = ChromeTtsBridge(catalog)
                    self._bridge = bridgeForWorker
                    self._signature = signature
                    self._ready = False
            self._terminate_bridge(bridgeToTerminate)
            bridgeToTerminate = None
            bridgeForWorker.ensure_connection(cancelEvent=cancelEvent)
            for options in _warmup_options(catalog):
                if cancelEvent.is_set():
                    raise CdpCancelled()
                warmupOptions = dict(options)
                warmupOptions["warmupText"] = _VOICE_WARMUP_TEXT
                bridgeForWorker.preload_voice(warmupOptions, cancelEvent=cancelEvent)
            with self._lock:
                if generation != self._generation or self._bridge is not bridgeForWorker:
                    raise CdpCancelled()
                if self._shutdown or self._synthActive or not keep_browser_runtime_ready_enabled():
                    bridgeToTerminate = self._clear_standby_locked(cancelWorker=False)
                    raise CdpCancelled()
                self._ready = True
                watcherToStop = self._finish_worker_and_start_watchers_locked(generation)
            if reason:
                log.debug("Google TTS standby browser runtime is ready: %s.", reason)
            else:
                log.debug("Google TTS standby browser runtime is ready.")
        except CdpCancelled:
            log.debug("Google TTS standby browser runtime refresh cancelled.")
            with self._lock:
                if generation == self._generation and self._bridge is bridgeForWorker and not self._ready:
                    bridgeToTerminate = self._clear_standby_locked(cancelWorker=False)
        except Exception as exc:
            detail = str(getattr(exc, "technicalDetail", "") or "")
            if detail:
                log.debugWarning("Google TTS standby browser runtime refresh failed: %s", detail, exc_info=True)
            else:
                log.debugWarning("Google TTS standby browser runtime refresh failed.", exc_info=True)
            with self._lock:
                if generation == self._generation and (bridgeForWorker is None or self._bridge is bridgeForWorker):
                    bridgeToTerminate = self._clear_standby_locked(cancelWorker=False)
                    watcherToStop = self._finish_worker_and_start_watchers_locked(generation)
        finally:
            with self._lock:
                if generation == self._generation and self._worker is threading.current_thread():
                    self._worker = None
            self._stop_watcher(watcherToStop)
            self._terminate_bridge(bridgeToTerminate)

    def _clear_standby_locked(self, *, cancelWorker: bool) -> ChromeTtsBridge | None:
        if cancelWorker:
            self._cancel_current_worker_locked()
        bridge = self._bridge
        self._bridge = None
        self._signature = None
        self._ready = False
        return bridge

    def _cancel_current_worker_locked(self) -> None:
        if self._cancelEvent is not None:
            self._cancelEvent.set()
        self._cancelEvent = None

    def _finish_worker_and_start_watchers_locked(self, generation: int) -> DirectoryChangeWatcher | None:
        if generation == self._generation and self._worker is threading.current_thread():
            self._worker = None
        return self._start_watchers_locked()

    def _start_watchers_locked(self) -> DirectoryChangeWatcher | None:
        oldWatcher = self._detach_watchers_locked()
        if self._shutdown or self._synthActive or not keep_browser_runtime_ready_enabled():
            return oldWatcher
        generation = self._generation
        newWatcher = DirectoryChangeWatcher(
            self._watch_paths,
            lambda reason: self._refresh_from_watcher(reason, generation),
        )
        newWatcher.start()
        self._watcher = newWatcher
        return oldWatcher

    def _detach_watchers_locked(self) -> DirectoryChangeWatcher | None:
        if self._watcher is None:
            return None
        watcher = self._watcher
        self._watcher = None
        if hasattr(watcher, "signal_stop"):
            watcher.signal_stop()
        return watcher

    def _stop_watcher(self, watcher: DirectoryChangeWatcher | None) -> None:
        if watcher is None:
            return
        try:
            watcher.stop()
        except Exception:
            log.debugWarning("Could not stop Google TTS standby directory watcher.", exc_info=True)

    def _refresh_from_watcher(self, reason: str, generation: int) -> None:
        if generation != self._generation or self._shutdown:
            return
        with self._lock:
            if generation != self._generation or self._shutdown:
                return
        self.refresh_async(reason, force=False)

    def _watch_paths(self) -> tuple[Path, ...]:
        paths: list[Path] = [ENGINE_DIR]
        try:
            paths.append(voice_store.voice_dir())
        except Exception:
            log.debugWarning("Could not resolve Google TTS voices directory for standby watcher.", exc_info=True)
        uniquePaths: list[Path] = []
        seen: set[str] = set()
        for path in paths:
            try:
                resolved = str(path.resolve())
            except OSError:
                resolved = str(path)
            key = resolved.lower()
            if key in seen:
                continue
            seen.add(key)
            uniquePaths.append(path)
        return tuple(uniquePaths)

    def _terminate_bridge(self, bridge: ChromeTtsBridge | None) -> None:
        if bridge is None:
            return
        try:
            bridge.terminate()
        except Exception:
            log.debugWarning("Could not terminate Google TTS standby browser runtime.", exc_info=True)


_manager = _StandbyRuntimeManager()


def initialize() -> None:
    _manager.initialize()


def refresh_async(reason: str = "", *, force: bool = True) -> None:
    _manager.refresh_async(reason, force=force)


def claim_bridge(catalog: VoiceCatalog) -> ChromeTtsBridge | None:
    return _manager.claim_bridge(catalog)


def note_synth_active() -> None:
    _manager.note_synth_active()


def release_synth_bridge(bridge: ChromeTtsBridge, catalog: VoiceCatalog) -> bool:
    return _manager.release_synth_bridge(bridge, catalog)


def release_synth_without_bridge(reason: str = "") -> None:
    _manager.release_synth_without_bridge(reason)


def terminate() -> None:
    _manager.terminate()
