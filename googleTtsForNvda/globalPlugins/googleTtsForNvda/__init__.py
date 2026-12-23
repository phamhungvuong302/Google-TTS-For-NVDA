from __future__ import annotations

import contextlib
import functools
import inspect
import os
import sys
import threading
import unicodedata
from typing import Any

import addonHandler
import config
import globalPluginHandler
import gui
import speech.extensions
import speech.shortcutKeys as shortcutKeysModule
import speechDictHandler
import synthDriverHandler
import wx
from autoSettingsUtils.driverSetting import BooleanDriverSetting, NumericDriverSetting
from gui import guiHelper
from speech import speech as speechModule

try:
    from speech import languageHandling as languageHandlingModule
except ImportError:
    languageHandlingModule = None  # type: ignore[assignment]
try:
    from speech import manager as speechManagerModule
except ImportError:
    speechManagerModule = None  # type: ignore[assignment]
try:
    from speech import sayAll as sayAllModule
except ImportError:
    sayAllModule = None  # type: ignore[assignment]
try:
    from speech.commands import CharacterModeCommand, EndUtteranceCommand, LangChangeCommand
except ImportError:
    from speech.commands import LangChangeCommand  # type: ignore[assignment]

    CharacterModeCommand = None  # type: ignore[misc,assignment]
    EndUtteranceCommand = None  # type: ignore[misc,assignment]
try:
    from speech.commands import SuppressUnicodeNormalizationCommand
except ImportError:
    SuppressUnicodeNormalizationCommand = None  # type: ignore[misc,assignment]
from synthDrivers.googleTtsForNvda import (
    audio_math,
    language_detector,
    language_profiles,
    language_utils,
    standby,
    voice_store,
)
from synthDrivers.googleTtsForNvda.bridge import (
    CONFIG_AUTO_LANGUAGE_CANDIDATES as CONFIG_AUTO_LANGUAGE_CANDIDATES,
)
from synthDrivers.googleTtsForNvda.bridge import (
    CONFIG_AUTO_LANGUAGE_DETECTION as CONFIG_AUTO_LANGUAGE_DETECTION,
)
from synthDrivers.googleTtsForNvda.bridge import (
    CONFIG_AUTO_LANGUAGE_PREFERRED as CONFIG_AUTO_LANGUAGE_PREFERRED,
)
from synthDrivers.googleTtsForNvda.bridge import (
    CONFIG_AUTO_LANGUAGE_PROFILES as CONFIG_AUTO_LANGUAGE_PROFILES,
)
from synthDrivers.googleTtsForNvda.bridge import (
    CONFIG_SECTION as CONFIG_SECTION,
)
from synthDrivers.googleTtsForNvda.bridge import (
    SYNTH_NAME,
    edge_webview2_blocks_effective_runtime,
    ensure_config_spec,
)
from synthDrivers.googleTtsForNvda.catalog import EngineLibraryError, VoiceCatalog, engine_library_error_message

from . import settings as settingsModule
from . import updateGui, updater
from .settings import GoogleTtsSettingsPanel
from .uiUtils import (
    call_compat as _call_compat,
)
from .uiUtils import (
    dialog_parent,
    is_modal_dialog_open,
    is_secure_mode,
    notify_modal_dialog_blocked,
    open_web_url,
    post_popup,
    pre_popup,
    resize_read_only_text_for_content,
    show_message_box,
    show_runtime_error_dialog,
    show_three_button_dialog,
    window_is_alive,
)
from .voiceManager import VoiceManagerDialog

log = language_utils.get_nvda_logger()

addonHandler.initTranslation()
ensure_config_spec()

_AUTO_LANGUAGE_NOTICE_ID = "notice"
_dialog: VoiceManagerDialog | None = None
_originalSetSynth: Any | None = None
_originalInternalSetSynth: Any | None = None
_originalSettingsDialogSetSynth: Any | None = None
_originalAutoSettingsGetSettingMaker: Any | None = None
_originalAutoSettingsUpdateValueForControl: Any | None = None
_originalAutoSettingsOnDiscard: Any | None = None
_originalAutoSettingsRefreshGui: Any | None = None
_originalVoiceSettingsMakeSettings: Any | None = None
_originalSpeechSpeak: Any | None = None
_originalSpeechPackageSpeak: Any | None = None
_originalSayAllSpeak: Any | None = None
_originalSayAllSpeakWithoutPauses: Any | None = None
_originalSayAllInitialize: Any | None = None
_originalSpeechProcessText: Any | None = None
_originalSpeechPackageProcessText: Any | None = None
_originalSpeechGetSpellingSpeech: Any | None = None
_originalSpeechPackageGetSpellingSpeech: Any | None = None
_originalSpeechGetSingleCharDescription: Any | None = None
_originalSpeechPackageGetSingleCharDescription: Any | None = None
_originalShortcutKeysShouldUseSpellingFunctionality: Any | None = None
_originalLanguageHandlingShouldMakeLangChangeCommand: Any | None = None
_originalLanguageHandlingShouldSwitchVoice: Any | None = None
_originalSpeechManagerShouldSwitchVoice: Any | None = None
_originalSpeechDictLoadVoiceDict: Any | None = None
_originalSpeechDictDefinitionsLoadVoiceDict: Any | None = None
_originalPopupSettingsDialog: Any | None = None
_patchedAutoSettingsGetSettingMaker: Any | None = None
_patchedAutoSettingsUpdateValueForControl: Any | None = None
_patchedAutoSettingsOnDiscard: Any | None = None
_patchedAutoSettingsRefreshGui: Any | None = None
_patchedVoiceSettingsMakeSettings: Any | None = None
_patchedSpeechSpeak: Any | None = None
_patchedSpeechPackageSpeak: Any | None = None
_patchedSayAllSpeak: Any | None = None
_patchedSayAllSpeakWithoutPauses: Any | None = None
_patchedSayAllInitialize: Any | None = None
_patchedSpeechProcessText: Any | None = None
_patchedSpeechPackageProcessText: Any | None = None
_patchedSpeechGetSpellingSpeech: Any | None = None
_patchedSpeechPackageGetSpellingSpeech: Any | None = None
_patchedSpeechGetSingleCharDescription: Any | None = None
_patchedSpeechPackageGetSingleCharDescription: Any | None = None
_patchedShortcutKeysShouldUseSpellingFunctionality: Any | None = None
_patchedLanguageHandlingShouldMakeLangChangeCommand: Any | None = None
_patchedLanguageHandlingShouldSwitchVoice: Any | None = None
_patchedSpeechManagerShouldSwitchVoice: Any | None = None
_patchedSpeechDictLoadVoiceDict: Any | None = None
_patchedSpeechDictDefinitionsLoadVoiceDict: Any | None = None
_patchedPopupSettingsDialog: Any | None = None
_patchedSettingsDialogSetSynth: Any | None = None
_settingsDialogSetSynthPatchActive: list[bool] | None = None
_autoLanguageSpeechFilterRegistered = False
_GOOGLE_TTS_LANG_CHANGE_ATTR = language_detector.GOOGLE_TTS_LANG_CHANGE_ATTR
_GOOGLE_TTS_SPELLING_LANG_ATTR = "googleTtsForNvdaSpellingLanguage"
_MISSING_GOOGLE_TTS_LANGUAGE = language_detector.MISSING_GOOGLE_TTS_LANGUAGE
_GoogleTtsProfileLangCommand = language_detector.GoogleTtsProfileLangCommand
_missingVoicesPromptActive = False
_edgeWebView2PromptActive = False
_voiceDictLock = threading.RLock()
_speechConfigOverlayLock = threading.RLock()
_speakPipelineState = threading.local()
_EDGE_WEBVIEW2_BOOTSTRAPPER_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
_EDGE_WEBVIEW2_DOWNLOAD_PAGE_URL = "https://developer.microsoft.com/microsoft-edge/webview2"
_UNSET = object()
_SET_SYNTH_WRAPPER_METADATA: dict[str, Any] | None = None
_INTERNAL_SET_SYNTH_WRAPPER_METADATA: dict[str, Any] | None = None
_retainedSetSynth: Any | None = None
_retainedInternalSetSynth: Any | None = None
_synthSelectionPatchActive = False
_synthSelectionGuard = threading.local()
_readOnlyTextSettingPatchActive: list[bool] | None = None
_voiceDictionaryDialogPatchActive: list[bool] | None = None
_voiceDictionaryLoadingPatchActive: list[bool] | None = None
_autoLanguagePatchActive: list[bool] | None = None


def _wrap_nvda_callable(wrapper: Any, original: Any) -> Any:
    """Copy NVDA callable metadata and __wrapped__ onto a monkeypatch wrapper."""
    if wrapper is None or original is None:
        return wrapper
    with contextlib.suppress(Exception):
        functools.wraps(original)(wrapper)
    return wrapper


def _restore_patched_attr(target: Any, attr: str, patched: Any, original: Any) -> None:
    if target is not None and original is not None and getattr(target, attr, None) is patched:
        targetDict = getattr(target, "__dict__", None)
        if (
            inspect.ismethod(original)
            and getattr(original, "__self__", None) is target
            and isinstance(targetDict, dict)
            and attr in targetDict
            and hasattr(type(target), attr)
        ):
            delattr(target, attr)
        else:
            setattr(target, attr, original)


def _extract_named_arg(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    name: str,
    posIndex: int,
    default: Any = None,
) -> Any:
    if name in kwargs:
        return kwargs[name]
    if len(args) > posIndex:
        return args[posIndex]
    return default


def _replace_text_locale(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    textIndex: int = 0,
    localeIndex: int = 1,
    text: Any = _UNSET,
    locale: Any = _UNSET,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    newArgs = list(args)
    newKwargs = dict(kwargs)
    if text is not _UNSET:
        if "text" in newKwargs:
            newKwargs["text"] = text
        elif len(newArgs) > textIndex:
            newArgs[textIndex] = text
        else:
            newKwargs["text"] = text
    if locale is not _UNSET:
        if "locale" in newKwargs:
            newKwargs["locale"] = locale
        elif len(newArgs) > localeIndex:
            newArgs[localeIndex] = locale
        else:
            newKwargs["locale"] = locale
    return tuple(newArgs), newKwargs


def _replace_speech_sequence_arg(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    speechSequence: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if "speechSequence" in kwargs:
        return args, dict(kwargs, speechSequence=speechSequence)
    if args:
        argsList = list(args)
        argsList[0] = speechSequence
        return tuple(argsList), kwargs
    return (speechSequence,), kwargs


def _extract_set_synth_invocation(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> tuple[str | None, bool, list[str] | None, tuple[Any, ...], dict[str, Any], bool, bool]:
    remainingKwargs = dict(kwargs)
    if args:
        name = args[0]
    elif "name" in remainingKwargs:
        name = remainingKwargs.pop("name")
    elif "synthName" in remainingKwargs:
        name = remainingKwargs.pop("synthName")
    else:
        raise TypeError("setSynth() missing required argument: 'name'")
    explicitIsFallback = False
    isFallback = False
    if len(args) >= 2:
        if "isFallback" in remainingKwargs:
            raise TypeError("setSynth() got multiple values for argument 'isFallback'")
        isFallback = bool(args[1])
        explicitIsFallback = True
    elif "isFallback" in remainingKwargs:
        isFallback = bool(remainingKwargs.pop("isFallback"))
        explicitIsFallback = True
    explicitLeftToTry = False
    _leftToTry = None
    if len(args) >= 3:
        if "_leftToTry" in remainingKwargs:
            raise TypeError("setSynth() got multiple values for argument '_leftToTry'")
        _leftToTry = args[2]
        explicitLeftToTry = True
    elif "_leftToTry" in remainingKwargs:
        _leftToTry = remainingKwargs.pop("_leftToTry")
        explicitLeftToTry = True
    extraArgs = args[3:]
    return name, isFallback, _leftToTry, extraArgs, remainingKwargs, explicitIsFallback, explicitLeftToTry


def _call_set_synth_compat(
    setSynth: Any,
    name: str | None,
    isFallback: bool = False,
    _leftToTry: list[str] | None = None,
    extraArgs: tuple[Any, ...] = (),
    extraKwargs: dict[str, Any] | None = None,
    *,
    explicitIsFallback: bool = True,
    explicitLeftToTry: bool = False,
) -> bool:
    extraKwargs = dict(extraKwargs or {})
    try:
        signature = inspect.signature(setSynth, follow_wrapped=False)
    except (TypeError, ValueError):
        try:
            if explicitLeftToTry:
                return bool(setSynth(name, isFallback, _leftToTry, *extraArgs, **extraKwargs))
            if explicitIsFallback:
                return bool(setSynth(name, isFallback, *extraArgs, **extraKwargs))
            return bool(setSynth(name, *extraArgs, **extraKwargs))
        except TypeError as exc:
            message = str(exc)
            if "_leftToTry" in message or "positional argument" in message:
                try:
                    return bool(setSynth(name, isFallback))
                except TypeError:
                    return bool(setSynth(name))
            raise

    parameters = signature.parameters
    acceptsVarargs = any(parameter.kind == inspect.Parameter.VAR_POSITIONAL for parameter in parameters.values())
    acceptsKwargs = any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
    positionalArgs: list[Any] = [name]
    kwargs: dict[str, Any] = {}
    forwardFallback = explicitIsFallback or (explicitLeftToTry and acceptsVarargs and not acceptsKwargs)
    for parameterName, value, shouldForwardIfVar in (
        ("isFallback", isFallback, forwardFallback or "isFallback" in parameters),
        ("_leftToTry", _leftToTry, explicitLeftToTry or "_leftToTry" in parameters),
    ):
        parameter = parameters.get(parameterName)
        if parameter is not None:
            if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                positionalArgs.append(value)
            else:
                kwargs[parameterName] = value
        elif acceptsKwargs and shouldForwardIfVar:
            kwargs[parameterName] = value
        elif acceptsVarargs and shouldForwardIfVar and not acceptsKwargs:
            positionalArgs.append(value)

    if acceptsVarargs and extraArgs:
        positionalArgs.extend(extraArgs)
    for key, value in extraKwargs.items():
        parameter = parameters.get(key)
        if acceptsKwargs or (
            parameter is not None
            and parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ):
            kwargs[key] = value
    try:
        return bool(setSynth(*positionalArgs, **kwargs))
    except TypeError:
        if extraKwargs and acceptsKwargs:
            filteredKwargs = {key: value for key, value in kwargs.items() if key not in extraKwargs}
            return bool(setSynth(*positionalArgs, **filteredKwargs))
        raise


def _clear_dialog_reference(dialog: VoiceManagerDialog) -> None:
    global _dialog
    if _dialog is dialog:
        _dialog = None


def _open_voice_manager(initialPage: str = "installed") -> None:
    global _dialog
    if is_secure_mode():
        return
    if is_modal_dialog_open():
        notify_modal_dialog_blocked()
        return
    if _dialog is not None:
        if not window_is_alive(_dialog):
            _dialog = None
        else:
            pre_popup()
            try:
                isIconized = getattr(_dialog, "IsIconized", None)
                if callable(isIconized) and isIconized():
                    iconize = getattr(_dialog, "Iconize", None)
                    if callable(iconize):
                        iconize(False)
                if not _dialog.IsShown():
                    _dialog.Show()
                if initialPage == "download":
                    _dialog.show_download_tab()
                _dialog.Raise()
                _dialog.focus_default_control()
                return
            except RuntimeError:
                _dialog = None
            finally:
                post_popup()
    engineError: EngineLibraryError | None = None
    parent = dialog_parent()
    pre_popup()
    try:
        try:
            _dialog = VoiceManagerDialog(parent, _clear_dialog_reference, initialPage=initialPage)
        except EngineLibraryError as exc:
            engineError = exc
        else:
            _dialog.Show()
    finally:
        post_popup()
    if engineError is not None:
        _show_engine_library_error(engineError)


def open_voice_manager_download_tab() -> None:
    _open_voice_manager("download")


def _google_tts_voice_status() -> str:
    try:
        fullCatalog = VoiceCatalog.load()
        installedPackages = voice_store.installed_packages(fullCatalog)
        if not installedPackages:
            return "missing"
        if not VoiceCatalog(installedPackages).speakers:
            return "unusable"
        return "ready"
    except EngineLibraryError:
        raise
    except Exception:
        log.exception("Could not check installed Google TTS voice packages.")
        return "missing"


def _show_engine_library_error(error: EngineLibraryError) -> None:
    log.error("Google TTS WASM TTS Engine error: %s", error.technicalDetail)
    show_runtime_error_dialog(engine_library_error_message(error))


def show_missing_voices_prompt(message: str | None = None, *, unusable: bool = False) -> None:
    global _missingVoicesPromptActive
    if _missingVoicesPromptActive or is_secure_mode():
        return
    _missingVoicesPromptActive = True
    try:
        if message is None:
            if unusable:
                message = _(
                    "No installed Google TTS For NVDA voices can be used.\n\n"
                    "Press OK to open Google TTS Voice Manager and install another voice package.\n"
                    "Press Cancel to keep using your current synthesizer for now."
                )
            else:
                message = _(
                    "No Google TTS For NVDA voices are installed.\n\n"
                    "Press OK to open Google TTS Voice Manager and download a voice package.\n"
                    "Press Cancel to keep using your current synthesizer for now.\n\n"
                    "You can also open Voice Manager later from NVDA Menu > Tools > "
                    "Google TTS Voice Manager, or press NVDA+Ctrl+Shift+G."
                )
        answer = show_message_box(
            message,
            _("Google TTS For NVDA"),
            wx.OK | wx.CANCEL | wx.ICON_INFORMATION,
            dialog_parent(),
        )
        if answer == wx.OK or answer == getattr(wx, "ID_OK", wx.OK):
            open_voice_manager_download_tab()
    finally:
        _missingVoicesPromptActive = False


def _open_web_url(url: str) -> None:
    open_web_url(url, logContext="Microsoft Edge WebView2 Runtime")


def show_edge_webview2_prompt() -> None:
    global _edgeWebView2PromptActive
    if _edgeWebView2PromptActive or is_secure_mode():
        return
    _edgeWebView2PromptActive = True
    try:
        result, _parentWindow = show_three_button_dialog(
            title=_("Microsoft Edge WebView2 Runtime is needed"),
            messageText=_(
                "Microsoft Edge is available, but Microsoft Edge WebView2 Runtime is not available.\n\n"
                "Google TTS For NVDA needs WebView2 when Microsoft Edge is the Chromium browser runtime. "
                "NVDA will keep using the previous synthesizer until WebView2 is installed.\n\n"
                "Choose Download online installer to download Microsoft's Evergreen Bootstrapper. "
                "Choose Open Microsoft WebView2 page if you need an offline installer or a fixed-version package."
            ),
            primaryLabel=_("&Download online installer"),
            secondaryLabel=_("&Open Microsoft WebView2 page"),
            cancelLabel=_("&Maybe later"),
        )
        if result == wx.ID_YES:
            _open_web_url(_EDGE_WEBVIEW2_BOOTSTRAPPER_URL)
        elif result == wx.ID_NO:
            _open_web_url(_EDGE_WEBVIEW2_DOWNLOAD_PAGE_URL)
    finally:
        _edgeWebView2PromptActive = False


def _maybe_prompt_blocked_google_tts_selection(name: Any, isFallback: bool) -> bool:
    if name != SYNTH_NAME or isFallback:
        return False
    try:
        if synthDriverHandler.getSynth() is None:
            return False
    except Exception:
        return False
    if edge_webview2_blocks_effective_runtime():
        wx.CallAfter(show_edge_webview2_prompt)
        return True
    try:
        voiceStatus = _google_tts_voice_status()
    except EngineLibraryError as exc:
        wx.CallAfter(_show_engine_library_error, exc)
        return True
    if voiceStatus != "ready":
        wx.CallAfter(show_missing_voices_prompt, None, unusable=(voiceStatus == "unusable"))
        return True
    return False


def _snapshot_wrapper_metadata(func: Any) -> dict[str, Any]:
    return {
        "__module__": func.__module__,
        "__name__": func.__name__,
        "__qualname__": func.__qualname__,
        "__doc__": func.__doc__,
        "__annotations__": dict(getattr(func, "__annotations__", {})),
    }


def _restore_wrapper_metadata(func: Any, metadata: dict[str, Any] | None) -> None:
    if metadata is None:
        return
    for attrName, attrValue in metadata.items():
        with contextlib.suppress(Exception):
            setattr(func, attrName, attrValue)
    with contextlib.suppress(Exception):
        delattr(func, "__wrapped__")


def _invoke_set_synth_with_voice_prompt(
    targetSetSynth: Any,
    patchActive: bool,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> bool:
    name, isFallback, _leftToTry, extraArgs, extraKwargs, explicitIsFallback, explicitLeftToTry = (
        _extract_set_synth_invocation(args, kwargs)
    )
    # Keep the current synthesizer active so NVDA can speak the prompt instead of
    # showing its generic "could not load synthesizer" error first.
    if patchActive and _maybe_prompt_blocked_google_tts_selection(name, isFallback):
        return True
    if targetSetSynth is None:
        return False
    prevDepth = getattr(_synthSelectionGuard, "depth", 0)
    _synthSelectionGuard.depth = prevDepth + 1
    try:
        return _call_set_synth_compat(
            targetSetSynth,
            name,
            isFallback,
            _leftToTry,
            extraArgs,
            extraKwargs,
            explicitIsFallback=explicitIsFallback,
            explicitLeftToTry=explicitLeftToTry,
        )
    finally:
        _synthSelectionGuard.depth = max(0, getattr(_synthSelectionGuard, "depth", 1) - 1)


def _make_set_synth_wrapper(targetSetSynth: Any, patchActive: list[bool]) -> Any:
    def wrapped_set_synth(*args: Any, **kwargs: Any) -> bool:
        return _invoke_set_synth_with_voice_prompt(targetSetSynth, patchActive[0], args, kwargs)

    return _wrap_nvda_callable(wrapped_set_synth, targetSetSynth)


def _set_synth_with_google_tts_voice_prompt(
    *args: Any,
    **kwargs: Any,
) -> bool:
    usingSingleton = _synthSelectionPatchActive and _patchedSetSynth is _set_synth_with_google_tts_voice_prompt
    originalSetSynth = _originalSetSynth if usingSingleton else _retainedSetSynth
    return _invoke_set_synth_with_voice_prompt(originalSetSynth, usingSingleton, args, kwargs)


_patchedSetSynth: Any = None
_setSynthFallbackPatchActive: list[bool] | None = None
_patchedInternalSetSynth: Any = None
_internalSetSynthFallbackPatchActive: list[bool] | None = None


def _make_internal_set_synth_wrapper(targetInternalSetSynth: Any, patchActive: list[bool]) -> Any:
    def wrapped_internal_set_synth(*args: Any, **kwargs: Any) -> bool:
        name = args[0] if args else kwargs.get("name")
        if (
            patchActive[0]
            and getattr(_synthSelectionGuard, "depth", 0) == 0
            and _maybe_prompt_blocked_google_tts_selection(name, False)
        ):
            return False
        return bool(_call_compat(targetInternalSetSynth, *args, **kwargs))

    return _wrap_nvda_callable(wrapped_internal_set_synth, targetInternalSetSynth)


def _internal_set_synth_with_google_tts_voice_prompt(*args: Any, **kwargs: Any) -> bool:
    usingSingleton = (
        _synthSelectionPatchActive and _patchedInternalSetSynth is _internal_set_synth_with_google_tts_voice_prompt
    )
    name = args[0] if args else kwargs.get("name")
    if (
        usingSingleton
        and getattr(_synthSelectionGuard, "depth", 0) == 0
        and _maybe_prompt_blocked_google_tts_selection(name, False)
    ):
        return False
    originalInternalSetSynth = _originalInternalSetSynth if usingSingleton else _retainedInternalSetSynth
    if originalInternalSetSynth is None:
        return False
    return bool(_call_compat(originalInternalSetSynth, *args, **kwargs))


def _callable_contains_target(func: Any, target: Any) -> bool:
    seen: set[int] = set()
    stack: list[Any] = [func]
    while stack and len(seen) < 64:
        current = stack.pop()
        if not callable(current):
            continue
        if current is target:
            return True
        objId = id(current)
        if objId in seen:
            continue
        seen.add(objId)
        for attrName in ("__wrapped__", "__func__", "func"):
            nested = getattr(current, attrName, None)
            if callable(nested):
                stack.append(nested)
        closure = getattr(current, "__closure__", None)
        if closure:
            for cell in closure:
                with contextlib.suppress(ValueError):
                    cellVal = cell.cell_contents
                    if callable(cellVal):
                        stack.append(cellVal)
        if not isinstance(current, type):
            instanceDict = getattr(current, "__dict__", None)
            if isinstance(instanceDict, dict):
                for attrVal in instanceDict.values():
                    if callable(attrVal):
                        stack.append(attrVal)
    return False


def _unwrap_self_reference(func: Any, target: Any) -> Any:
    current = func
    while current is target:
        unwrapped = getattr(current, "__wrapped__", None)
        if not callable(unwrapped) or unwrapped is current:
            return None
        current = unwrapped
    return current


def _patch_internal_set_synth() -> None:
    global _originalInternalSetSynth, _retainedInternalSetSynth, _INTERNAL_SET_SYNTH_WRAPPER_METADATA
    global _patchedInternalSetSynth, _internalSetSynthFallbackPatchActive
    if _originalInternalSetSynth is not None or not hasattr(synthDriverHandler, "_setSynth"):
        return
    currentInternal = getattr(synthDriverHandler, "_setSynth", None)
    if not callable(currentInternal):
        return
    if _retainedInternalSetSynth is not None:
        if _callable_contains_target(currentInternal, _internal_set_synth_with_google_tts_voice_prompt):
            _originalInternalSetSynth = _retainedInternalSetSynth
            _patchedInternalSetSynth = _internal_set_synth_with_google_tts_voice_prompt
            _retainedInternalSetSynth = None
            return
        # Keep _retainedInternalSetSynth intact so an opaque wrapper delegating to our
        # retained singleton never recurses when we wrap currentInternal with a fresh closure.
        fallbackActive = [True]
        wrappedInternal = _make_internal_set_synth_wrapper(currentInternal, fallbackActive)
        _originalInternalSetSynth = currentInternal
        _patchedInternalSetSynth = wrappedInternal
        _internalSetSynthFallbackPatchActive = fallbackActive
        synthDriverHandler._setSynth = wrappedInternal
        return
    originalInternal = _unwrap_self_reference(currentInternal, _internal_set_synth_with_google_tts_voice_prompt)
    if originalInternal is None:
        return
    _retainedInternalSetSynth = None
    _originalInternalSetSynth = originalInternal
    _patchedInternalSetSynth = _internal_set_synth_with_google_tts_voice_prompt
    if _INTERNAL_SET_SYNTH_WRAPPER_METADATA is None:
        _INTERNAL_SET_SYNTH_WRAPPER_METADATA = _snapshot_wrapper_metadata(
            _internal_set_synth_with_google_tts_voice_prompt
        )
    _wrap_nvda_callable(_internal_set_synth_with_google_tts_voice_prompt, _originalInternalSetSynth)
    synthDriverHandler._setSynth = _internal_set_synth_with_google_tts_voice_prompt


def _unpatch_internal_set_synth() -> None:
    global _originalInternalSetSynth, _retainedInternalSetSynth, _INTERNAL_SET_SYNTH_WRAPPER_METADATA
    global _patchedInternalSetSynth, _internalSetSynthFallbackPatchActive
    if _originalInternalSetSynth is None:
        return
    if _internalSetSynthFallbackPatchActive is not None:
        _internalSetSynthFallbackPatchActive[0] = False
        _internalSetSynthFallbackPatchActive = None
    usingSingleton = _patchedInternalSetSynth is _internal_set_synth_with_google_tts_voice_prompt
    stillReferenced = False
    if getattr(synthDriverHandler, "_setSynth", None) is _patchedInternalSetSynth:
        synthDriverHandler._setSynth = _originalInternalSetSynth
    elif usingSingleton:
        stillReferenced = True
    if usingSingleton:
        if stillReferenced:
            _retainedInternalSetSynth = _originalInternalSetSynth
        else:
            _retainedInternalSetSynth = None
            _restore_wrapper_metadata(
                _internal_set_synth_with_google_tts_voice_prompt, _INTERNAL_SET_SYNTH_WRAPPER_METADATA
            )
            _INTERNAL_SET_SYNTH_WRAPPER_METADATA = None
    _originalInternalSetSynth = None
    _patchedInternalSetSynth = None


def _patch_synth_selection() -> None:
    global _originalSetSynth, _originalSettingsDialogSetSynth, _SET_SYNTH_WRAPPER_METADATA
    global _retainedSetSynth, _synthSelectionPatchActive
    global _patchedSetSynth, _setSynthFallbackPatchActive
    global _patchedSettingsDialogSetSynth, _settingsDialogSetSynthPatchActive
    if _originalSetSynth is not None:
        _patch_internal_set_synth()
        return

    def _patch_settings_dialog_set_synth(originalPrimary: Any, primaryWrapper: Any) -> None:
        global _originalSettingsDialogSetSynth, _patchedSettingsDialogSetSynth, _settingsDialogSetSynthPatchActive
        settingsDialogs = getattr(gui, "settingsDialogs", None)
        if settingsDialogs is None or not hasattr(settingsDialogs, "setSynth"):
            return
        dialogSetSynth = _unwrap_self_reference(settingsDialogs.setSynth, _set_synth_with_google_tts_voice_prompt)
        if dialogSetSynth is None or dialogSetSynth is originalPrimary:
            _originalSettingsDialogSetSynth = originalPrimary
            _patchedSettingsDialogSetSynth = primaryWrapper
            settingsDialogs.setSynth = primaryWrapper
        elif callable(dialogSetSynth):
            dialogPatchActive = [True]
            _settingsDialogSetSynthPatchActive = dialogPatchActive
            wrappedDialogSetSynth = _make_set_synth_wrapper(dialogSetSynth, dialogPatchActive)
            _originalSettingsDialogSetSynth = dialogSetSynth
            _patchedSettingsDialogSetSynth = wrappedDialogSetSynth
            settingsDialogs.setSynth = wrappedDialogSetSynth

    currentSetSynth = synthDriverHandler.setSynth
    if _retainedSetSynth is not None:
        if _callable_contains_target(currentSetSynth, _set_synth_with_google_tts_voice_prompt):
            _synthSelectionPatchActive = True
            _originalSetSynth = _retainedSetSynth
            _patchedSetSynth = _set_synth_with_google_tts_voice_prompt
            _retainedSetSynth = None
            _patch_settings_dialog_set_synth(_originalSetSynth, _set_synth_with_google_tts_voice_prompt)
            _patch_internal_set_synth()
            return
        # Keep _retainedSetSynth intact so an opaque wrapper delegating to our
        # retained singleton never recurses when we wrap currentSetSynth with a fresh closure.
        _synthSelectionPatchActive = True
        fallbackActive = [True]
        wrappedSetSynth = _make_set_synth_wrapper(currentSetSynth, fallbackActive)
        _originalSetSynth = currentSetSynth
        _patchedSetSynth = wrappedSetSynth
        _setSynthFallbackPatchActive = fallbackActive
        synthDriverHandler.setSynth = wrappedSetSynth
        _patch_settings_dialog_set_synth(currentSetSynth, wrappedSetSynth)
        _patch_internal_set_synth()
        return
    originalSetSynth = _unwrap_self_reference(currentSetSynth, _set_synth_with_google_tts_voice_prompt)
    if originalSetSynth is None:
        return
    _synthSelectionPatchActive = True
    _retainedSetSynth = None
    _originalSetSynth = originalSetSynth
    _patchedSetSynth = _set_synth_with_google_tts_voice_prompt
    if _SET_SYNTH_WRAPPER_METADATA is None:
        _SET_SYNTH_WRAPPER_METADATA = _snapshot_wrapper_metadata(_set_synth_with_google_tts_voice_prompt)
    _wrap_nvda_callable(_set_synth_with_google_tts_voice_prompt, _originalSetSynth)
    synthDriverHandler.setSynth = _set_synth_with_google_tts_voice_prompt
    _patch_settings_dialog_set_synth(originalSetSynth, _set_synth_with_google_tts_voice_prompt)
    _patch_internal_set_synth()


def _unpatch_synth_selection() -> None:
    global _originalSetSynth, _originalSettingsDialogSetSynth, _SET_SYNTH_WRAPPER_METADATA
    global _retainedSetSynth, _synthSelectionPatchActive
    global _patchedSetSynth, _setSynthFallbackPatchActive
    global _patchedSettingsDialogSetSynth, _settingsDialogSetSynthPatchActive
    if _originalSetSynth is None:
        _unpatch_internal_set_synth()
        return
    _synthSelectionPatchActive = False
    if _setSynthFallbackPatchActive is not None:
        _setSynthFallbackPatchActive[0] = False
        _setSynthFallbackPatchActive = None
    if _settingsDialogSetSynthPatchActive is not None:
        _settingsDialogSetSynthPatchActive[0] = False
        _settingsDialogSetSynthPatchActive = None
    _unpatch_internal_set_synth()
    usingSingleton = _patchedSetSynth is _set_synth_with_google_tts_voice_prompt
    stillReferenced = False
    if getattr(synthDriverHandler, "setSynth", None) is _patchedSetSynth:
        synthDriverHandler.setSynth = _originalSetSynth
    elif usingSingleton:
        stillReferenced = True
    settingsDialogs = getattr(gui, "settingsDialogs", None)
    if settingsDialogs is not None and _originalSettingsDialogSetSynth is not None:
        if getattr(settingsDialogs, "setSynth", None) is _patchedSettingsDialogSetSynth:
            settingsDialogs.setSynth = _originalSettingsDialogSetSynth
        elif _patchedSettingsDialogSetSynth is _set_synth_with_google_tts_voice_prompt:
            stillReferenced = True
    if usingSingleton:
        if stillReferenced:
            _retainedSetSynth = _originalSetSynth
        else:
            _retainedSetSynth = None
            _restore_wrapper_metadata(_set_synth_with_google_tts_voice_prompt, _SET_SYNTH_WRAPPER_METADATA)
            _SET_SYNTH_WRAPPER_METADATA = None
    _originalSetSynth = None
    _patchedSetSynth = None
    _originalSettingsDialogSetSynth = None
    _patchedSettingsDialogSetSynth = None


def _make_read_only_text_setting_control(self: Any, setting: Any, settingsStorage: Any) -> wx.BoxSizer:
    labelText = f"{getattr(setting, 'displayNameWithAccelerator', getattr(setting, 'displayName', setting.id))}:"
    value = str(getattr(settingsStorage, setting.id, "") or "")
    labeledControl = guiHelper.LabeledControlHelper(
        self,
        labelText,
        wx.TextCtrl,
        value=value,
        style=wx.TE_READONLY | wx.TE_MULTILINE | wx.TE_WORDWRAP,
    )
    edit = labeledControl.control
    edit.SetName(str(getattr(setting, "displayName", setting.id)))
    resize_read_only_text_for_content(edit, minLines=2, maxLines=5)
    setattr(self, f"{setting.id}Edit", edit)
    setattr(self, f"{setting.id}List", edit)
    try:
        self.bindHelpEvent(self._getSettingControlHelpId(setting.id), edit)
    except Exception:
        log.debugWarning("Could not bind help for Google TTS read-only speech setting.", exc_info=True)
    lastControl = getattr(self, "lastControl", None)
    if lastControl is not None:
        edit.MoveAfterInTabOrder(lastControl)
    self.lastControl = edit
    return labeledControl.sizer


def _is_google_tts_read_only_setting(setting: Any, settingsStorage: Any | None = None) -> bool:
    if getattr(setting, "id", "") != _AUTO_LANGUAGE_NOTICE_ID:
        return False
    if not getattr(setting, "readOnlyText", False):
        return False
    return not (settingsStorage is not None and getattr(settingsStorage, "name", "") != SYNTH_NAME)


def _hide_google_tts_auto_profile_speech_controls(panel: Any) -> None:
    if not window_is_alive(panel):
        return
    driver = getattr(panel, "driver", None)
    if driver is None and callable(getattr(panel, "getSettings", None)):
        with contextlib.suppress(Exception):
            driver = panel.getSettings()
    isGoogleTts = driver is not None and getattr(driver, "name", "") == SYNTH_NAME
    hideControls = isGoogleTts and _google_auto_language_detection_active()
    previouslyHidden = bool(getattr(panel, "_googleTtsHidAutoProfileSpeechControls", False))
    if not hideControls and not previouslyHidden:
        return
    for controlName in (
        "capPitchChangeEdit",
        "sayCapForCapsCheckBox",
        "beepForCapsCheckBox",
        "useSpellingFunctionalityCheckBox",
    ):
        control = getattr(panel, controlName, None)
        if control is None or not window_is_alive(control):
            continue
        try:
            if controlName == "capPitchChangeEdit":
                sizer = control.GetContainingSizer()
                if sizer is not None:
                    sizer.ShowItems(not hideControls)
                    control.Enable(not hideControls)
                    continue
            if hideControls:
                control.Hide()
                control.Disable()
            else:
                control.Show()
                control.Enable()
        except Exception:
            log.debugWarning("Could not hide Google TTS auto-profile speech setting.", exc_info=True)
    panel._googleTtsHidAutoProfileSpeechControls = hideControls
    try:
        panel.Layout()
        parent = panel.GetParent()
        if parent is not None and window_is_alive(parent):
            parent.Layout()
    except Exception:
        log.debugWarning("Could not relayout Google TTS Speech Settings controls.", exc_info=True)


def _patch_read_only_text_setting() -> None:
    global \
        _originalAutoSettingsGetSettingMaker, \
        _originalAutoSettingsUpdateValueForControl, \
        _originalAutoSettingsOnDiscard
    global _originalAutoSettingsRefreshGui
    global _originalVoiceSettingsMakeSettings
    global _patchedAutoSettingsGetSettingMaker, _patchedAutoSettingsUpdateValueForControl, _patchedAutoSettingsOnDiscard
    global _patchedAutoSettingsRefreshGui
    global _patchedVoiceSettingsMakeSettings
    global _readOnlyTextSettingPatchActive
    if _originalAutoSettingsGetSettingMaker is not None:
        return
    autoSettingsMixin = getattr(gui.settingsDialogs, "AutoSettingsMixin", None)
    if autoSettingsMixin is None:
        return
    voiceSettingsPanel = getattr(gui.settingsDialogs, "VoiceSettingsPanel", None)
    _originalAutoSettingsGetSettingMaker = autoSettingsMixin._getSettingMaker
    _originalAutoSettingsUpdateValueForControl = autoSettingsMixin._updateValueForControl
    _originalAutoSettingsOnDiscard = autoSettingsMixin.onDiscard
    _originalAutoSettingsRefreshGui = autoSettingsMixin.refreshGui
    originalGetSettingMaker = _originalAutoSettingsGetSettingMaker
    originalUpdateValueForControl = _originalAutoSettingsUpdateValueForControl
    originalOnDiscard = _originalAutoSettingsOnDiscard
    originalRefreshGui = _originalAutoSettingsRefreshGui
    if voiceSettingsPanel is not None:
        _originalVoiceSettingsMakeSettings = voiceSettingsPanel.makeSettings
        originalVoiceMakeSettings = _originalVoiceSettingsMakeSettings
    else:
        originalVoiceMakeSettings = None
    patchActive = [True]
    _readOnlyTextSettingPatchActive = patchActive

    def _get_setting_maker(self: Any, setting: Any, *args: Any, **kwargs: Any) -> Any:
        if patchActive[0] and _is_google_tts_read_only_setting(setting):

            def _make_control(
                setting: Any,
                settingsStorage: Any,
                *controlArgs: Any,
                **controlKwargs: Any,
            ) -> wx.BoxSizer:
                if not patchActive[0] or not _is_google_tts_read_only_setting(setting, settingsStorage):
                    maker = _call_compat(originalGetSettingMaker, self, setting, *args, **kwargs)
                    return _call_compat(maker, setting, settingsStorage, *controlArgs, **controlKwargs)
                return _make_read_only_text_setting_control(self, setting, settingsStorage)

            return _make_control
        return _call_compat(originalGetSettingMaker, self, setting, *args, **kwargs)

    def _update_value_for_control(
        self: Any,
        setting: Any,
        settingsStorage: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        originalKwargs = dict(kwargs)
        if not patchActive[0]:
            return _call_compat(originalUpdateValueForControl, self, setting, settingsStorage, *args, **originalKwargs)
        if _is_google_tts_read_only_setting(setting, settingsStorage):
            try:
                if setting.id not in getattr(self, "sizerDict", {}):
                    return
                self.settingsSizer.Show(self.sizerDict[setting.id])
                getattr(self, f"{setting.id}Edit").SetValue(str(getattr(settingsStorage, setting.id, "") or ""))
            except Exception:
                log.debugWarning("Could not update Google TTS read-only speech setting.", exc_info=True)
            return
        settingId = getattr(setting, "id", "")
        if getattr(settingsStorage, "name", "") == SYNTH_NAME and settingId in ("voice", "variant"):
            try:
                availableAttr = "availableVoices" if settingId == "voice" else "availableVariants"
                available = getattr(settingsStorage, availableAttr, None)
                if available is not None and hasattr(available, "values"):
                    options = list(available.values())
                    control = getattr(self, f"{settingId}List", None)
                    if control is not None:
                        currentOptions = getattr(self, f"_{settingId}s", [])
                        if [option.id for option in currentOptions] != [option.id for option in options]:
                            setattr(self, f"_{settingId}s", options)
                            control.Clear()
                            for option in options:
                                control.Append(option.displayName)
            except Exception:
                log.debugWarning("Could not refresh Google TTS %s choices.", settingId, exc_info=True)
        return _call_compat(originalUpdateValueForControl, self, setting, settingsStorage, *args, **originalKwargs)

    def _on_discard(self: Any, *args: Any, **kwargs: Any) -> None:
        if not patchActive[0]:
            return _call_compat(originalOnDiscard, self, *args, **kwargs)
        try:
            settingsInst = self.getSettings()
        except Exception:
            return _call_compat(originalOnDiscard, self, *args, **kwargs)
        if getattr(settingsInst, "name", "") != SYNTH_NAME:
            return _call_compat(originalOnDiscard, self, *args, **kwargs)
        supportedSettings = tuple(getattr(settingsInst, "supportedSettings", ()))
        nonStringIds = {
            getattr(setting, "id", "")
            for setting in supportedSettings
            if isinstance(setting, (NumericDriverSetting, BooleanDriverSetting))
        }
        candidateIds = {
            getattr(setting, "id", "")
            for setting in supportedSettings
            if getattr(setting, "id", "") and getattr(setting, "id", "") not in nonStringIds
        }
        sizerDict = getattr(self, "sizerDict", None)
        if isinstance(sizerDict, dict):
            candidateIds.update(name for name in sizerDict if name and name not in nonStringIds)
        for settingId in candidateIds:
            control = getattr(self, f"{settingId}List", None)
            if control is None:
                continue
            try:
                control.Unbind(wx.EVT_CHOICE)
            except Exception:
                log.debugWarning("Could not unbind Google TTS speech setting control.", exc_info=True)
        if originalOnDiscard is not None:
            try:
                _call_compat(originalOnDiscard, self, *args, **kwargs)
            except AttributeError:
                log.debug("Ignoring missing control during base NVDA onDiscard cleanup.", exc_info=True)
                settingsInst.loadSettings()
        else:
            settingsInst.loadSettings()

    def _refresh_gui(self: Any, *args: Any, **kwargs: Any) -> None:
        if not patchActive[0]:
            return _call_compat(originalRefreshGui, self, *args, **kwargs)
        try:
            ref = getattr(self, "_currentSettingsRef", None)
            prevSettings = ref() if callable(ref) else None
            result = _call_compat(originalRefreshGui, self, *args, **kwargs)
            try:
                settingsInst = self.getSettings()
                if (
                    prevSettings is settingsInst
                    and getattr(settingsInst, "name", "") == SYNTH_NAME
                    and isinstance(getattr(self, "sizerDict", None), dict)
                ):
                    supportedIds = {getattr(s, "id", "") for s in getattr(settingsInst, "supportedSettings", ())}
                    for name, sizer in self.sizerDict.items():
                        if name not in supportedIds:
                            self.settingsSizer.Hide(sizer)
                    self.updateDriverSettings()
                    _hide_google_tts_auto_profile_speech_controls(self)
                elif getattr(self, "_googleTtsHidAutoProfileSpeechControls", False) and (
                    getattr(settingsInst, "name", "") != SYNTH_NAME or prevSettings is settingsInst
                ):
                    _hide_google_tts_auto_profile_speech_controls(self)
            except Exception:
                log.debugWarning("Could not sync Google TTS Speech Settings panel on refresh.", exc_info=True)
            return result
        except RuntimeError as exc:
            if window_is_alive(self) and "has been deleted" not in str(exc):
                raise
            log.debug("Ignoring refresh for destroyed NVDA auto settings panel.", exc_info=True)

    def _voice_make_settings(self: Any, settingsSizer: wx.Sizer, *args: Any, **kwargs: Any) -> None:
        _call_compat(originalVoiceMakeSettings, self, settingsSizer, *args, **kwargs)
        if patchActive[0]:
            _hide_google_tts_auto_profile_speech_controls(self)

    _wrap_nvda_callable(_get_setting_maker, originalGetSettingMaker)
    _wrap_nvda_callable(_update_value_for_control, originalUpdateValueForControl)
    _wrap_nvda_callable(_on_discard, originalOnDiscard)
    _wrap_nvda_callable(_refresh_gui, originalRefreshGui)
    _patchedAutoSettingsGetSettingMaker = _get_setting_maker
    _patchedAutoSettingsUpdateValueForControl = _update_value_for_control
    _patchedAutoSettingsOnDiscard = _on_discard
    _patchedAutoSettingsRefreshGui = _refresh_gui
    autoSettingsMixin._getSettingMaker = _get_setting_maker
    autoSettingsMixin._updateValueForControl = _update_value_for_control
    autoSettingsMixin.onDiscard = _on_discard
    autoSettingsMixin.refreshGui = _refresh_gui
    if voiceSettingsPanel is not None and originalVoiceMakeSettings is not None:
        _wrap_nvda_callable(_voice_make_settings, originalVoiceMakeSettings)
        _patchedVoiceSettingsMakeSettings = _voice_make_settings
        voiceSettingsPanel.makeSettings = _voice_make_settings


def _unpatch_read_only_text_setting() -> None:
    global \
        _originalAutoSettingsGetSettingMaker, \
        _originalAutoSettingsUpdateValueForControl, \
        _originalAutoSettingsOnDiscard
    global _originalAutoSettingsRefreshGui
    global _originalVoiceSettingsMakeSettings
    global _patchedAutoSettingsGetSettingMaker, _patchedAutoSettingsUpdateValueForControl, _patchedAutoSettingsOnDiscard
    global _patchedAutoSettingsRefreshGui
    global _patchedVoiceSettingsMakeSettings
    global _readOnlyTextSettingPatchActive
    if _originalAutoSettingsGetSettingMaker is None:
        return
    if _readOnlyTextSettingPatchActive is not None:
        _readOnlyTextSettingPatchActive[0] = False
        _readOnlyTextSettingPatchActive = None
    autoSettingsMixin = getattr(gui.settingsDialogs, "AutoSettingsMixin", None)
    _restore_patched_attr(
        autoSettingsMixin, "_getSettingMaker", _patchedAutoSettingsGetSettingMaker, _originalAutoSettingsGetSettingMaker
    )
    _restore_patched_attr(
        autoSettingsMixin,
        "_updateValueForControl",
        _patchedAutoSettingsUpdateValueForControl,
        _originalAutoSettingsUpdateValueForControl,
    )
    _restore_patched_attr(autoSettingsMixin, "onDiscard", _patchedAutoSettingsOnDiscard, _originalAutoSettingsOnDiscard)
    _restore_patched_attr(
        autoSettingsMixin, "refreshGui", _patchedAutoSettingsRefreshGui, _originalAutoSettingsRefreshGui
    )
    voiceSettingsPanel = getattr(gui.settingsDialogs, "VoiceSettingsPanel", None)
    _restore_patched_attr(
        voiceSettingsPanel, "makeSettings", _patchedVoiceSettingsMakeSettings, _originalVoiceSettingsMakeSettings
    )
    _originalAutoSettingsGetSettingMaker = None
    _originalAutoSettingsUpdateValueForControl = None
    _originalAutoSettingsOnDiscard = None
    _originalAutoSettingsRefreshGui = None
    _originalVoiceSettingsMakeSettings = None
    _patchedAutoSettingsGetSettingMaker = None
    _patchedAutoSettingsUpdateValueForControl = None
    _patchedAutoSettingsOnDiscard = None
    _patchedAutoSettingsRefreshGui = None
    _patchedVoiceSettingsMakeSettings = None


def _google_auto_language_detection_active() -> bool:
    try:
        synth = synthDriverHandler.getSynth()
        return getattr(synth, "name", "") == SYNTH_NAME and synth._auto_language_detection_enabled()
    except Exception:
        return False


def _google_auto_language_multiple_profiles_active() -> bool:
    try:
        synth = synthDriverHandler.getSynth()
        if getattr(synth, "name", "") != SYNTH_NAME or not synth._auto_language_detection_enabled():
            return False
        return len(synth._auto_language_candidates()) > 1
    except Exception:
        return False


def _show_voice_dictionary_auto_language_message() -> None:
    if is_secure_mode():
        return
    show_message_box(
        _(
            "Voice dictionary preferences are unavailable while automatic language profiles are enabled.\n\n"
            "Google TTS For NVDA may switch between several profile variants while speaking, so NVDA cannot "
            "know which single variant voice dictionary to edit.\n\n"
            "Open the Google TTS For NVDA category in NVDA Settings and turn off automatic language profiles, "
            "then open Voice dictionary again."
        ),
        _("Google TTS For NVDA"),
        wx.OK | wx.ICON_INFORMATION,
        dialog_parent(),
    )


def _is_voice_dictionary_dialog(dialog: Any) -> bool:
    if dialog is None:
        return False
    candidates = {
        getattr(gui, "VoiceDictionaryDialog", None),
        getattr(getattr(gui, "speechDict", None), "VoiceDictionaryDialog", None),
        getattr(getattr(gui, "settingsDialogs", None), "VoiceDictionaryDialog", None),
    }
    candidates.discard(None)
    if dialog in candidates:
        return True
    return getattr(dialog, "__name__", "") == "VoiceDictionaryDialog"


def _patch_voice_dictionary_dialog() -> None:
    global _originalPopupSettingsDialog, _patchedPopupSettingsDialog, _voiceDictionaryDialogPatchActive
    if _originalPopupSettingsDialog is not None:
        return
    mainFrame = getattr(gui, "mainFrame", None)
    if mainFrame is None or not hasattr(mainFrame, "popupSettingsDialog"):
        return
    _originalPopupSettingsDialog = mainFrame.popupSettingsDialog
    originalPopupSettingsDialog = _originalPopupSettingsDialog
    patchActive = [True]
    _voiceDictionaryDialogPatchActive = patchActive

    def popup_settings_dialog(dialog: Any, *args: Any, **kwargs: Any) -> Any:
        global _activeLoadedVoiceDictVariant
        if patchActive[0] and _is_voice_dictionary_dialog(dialog) and not is_modal_dialog_open():
            if _google_auto_language_detection_active():
                _show_voice_dictionary_auto_language_message()
                return None
            with _voiceDictLock:
                _voiceDictCache.clear()
                _activeLoadedVoiceDictVariant = None
            try:
                currentSynth = synthDriverHandler.getSynth()
                if getattr(currentSynth, "name", "") == SYNTH_NAME:
                    voice = _current_google_tts_speaker_id(currentSynth)
                    if voice:
                        _load_voice_dictionary_for_voice(currentSynth, voice)
            except Exception:
                log.debugWarning("Could not reload Google TTS voice dictionary before opening dialog.", exc_info=True)
        return _call_compat(originalPopupSettingsDialog, dialog, *args, **kwargs)

    _wrap_nvda_callable(popup_settings_dialog, originalPopupSettingsDialog)
    _patchedPopupSettingsDialog = popup_settings_dialog
    mainFrame.popupSettingsDialog = popup_settings_dialog


def _unpatch_voice_dictionary_dialog() -> None:
    global _originalPopupSettingsDialog, _patchedPopupSettingsDialog, _voiceDictionaryDialogPatchActive
    if _originalPopupSettingsDialog is None:
        return
    if _voiceDictionaryDialogPatchActive is not None:
        _voiceDictionaryDialogPatchActive[0] = False
        _voiceDictionaryDialogPatchActive = None
    mainFrame = getattr(gui, "mainFrame", None)
    _restore_patched_attr(mainFrame, "popupSettingsDialog", _patchedPopupSettingsDialog, _originalPopupSettingsDialog)
    _originalPopupSettingsDialog = None
    _patchedPopupSettingsDialog = None


def _language_matches(left: str | None, right: str | None) -> bool:
    return language_detector.language_matches(left, right)


def _nvda_unicode_normalization_enabled() -> bool:
    try:
        speechConf = config.conf["speech"]
        value = (
            speechConf.get("unicodeNormalization", False)
            if isinstance(speechConf, dict)
            else speechConf["unicodeNormalization"]
        )
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized == "enabled":
                return True
            if normalized == "disabled":
                return False
            if normalized == "default":
                getValidation = getattr(config.conf, "getConfigValidation", None)
                if callable(getValidation):
                    with contextlib.suppress(Exception):
                        validation = getValidation(("speech", "unicodeNormalization"))
                        defaultBehavior = getattr(validation, "kwargs", {}).get("behaviorOfDefault")
                        if isinstance(defaultBehavior, str):
                            return defaultBehavior.strip().lower() == "enabled"
                        defaultValue = getattr(validation, "default", None)
                        if defaultValue is not None and not isinstance(defaultValue, str):
                            return bool(defaultValue)
                return False
        return audio_math.coerce_bool(value, False)
    except Exception:
        return False


def _google_lang_change_command(language: str | None, *, spelling: bool = False) -> LangChangeCommand:
    nvdaLocale = (
        None
        if language is None
        else (_normalize_nvda_locale_for_language(language) or _nvda_locale_for_language(language))
    )
    command = LangChangeCommand(nvdaLocale)
    try:
        setattr(command, _GOOGLE_TTS_LANG_CHANGE_ATTR, language)
        if spelling:
            setattr(command, _GOOGLE_TTS_SPELLING_LANG_ATTR, True)
    except Exception:
        log.debugWarning("Could not preserve Google TTS language code on LangChangeCommand.", exc_info=True)
    return command


def _append_google_lang_change(targetList: list[Any], language: str | None, *, spelling: bool = False) -> None:
    targetList.append(_google_lang_change_command(language, spelling=spelling))
    if getattr(_speakPipelineState, "depth", 0) > 0:
        targetList.append(_GoogleTtsProfileLangCommand(language, spelling=spelling))


def _google_lang_change_language(command: LangChangeCommand) -> object:
    return getattr(command, _GOOGLE_TTS_LANG_CHANGE_ATTR, _MISSING_GOOGLE_TTS_LANGUAGE)


def _normalize_nvda_locale_for_language(language: str | None) -> str | None:
    return language_utils.get_nvda_locale_for_language(language) or None


def _nvda_locale_for_language(language: str | None) -> str | None:
    return language_utils.resolve_nvda_locale(language)


def _auto_language_candidates_or_single(synth: Any) -> tuple[list[str], str | None]:
    candidates = synth._auto_language_candidates()
    if not candidates:
        return [], None
    if len(candidates) == 1:
        return candidates, candidates[0]
    return candidates, None


def _auto_detect_language_for_speech_filter(synth: Any, text: str) -> str | None:
    candidates, single = _auto_language_candidates_or_single(synth)
    if not candidates:
        return None
    if single is not None:
        return single
    preferred = synth._auto_language_preferred(candidates, synth.voice)
    detected = synth._detect_auto_language(text, candidates, preferred)
    if detected is not None:
        return detected
    return preferred


def _auto_language_for_spelling_text(synth: Any, text: str) -> str | None:
    candidates, single = _auto_language_candidates_or_single(synth)
    if not candidates:
        return None
    if single is not None:
        return single
    preferred = synth._auto_language_preferred(candidates, synth.voice)
    normalizedText = language_profiles.normalize_mathematical_alphanumeric(text)
    stripped = normalizedText.strip()
    if stripped:
        if language_profiles.is_single_grapheme_token(stripped):
            resolved = language_detector.resolve_single_grapheme_candidate(stripped, candidates, preferred)
            if resolved:
                return resolved
        else:
            candidateRoots: dict[str, str] = {}
            for c in candidates:
                candidateRoots.setdefault(synth._language_root(c), c)
            prefRoot = synth._language_root(preferred)
            scriptSignal = language_profiles.language_script_signal(stripped, candidateRoots)
            if (
                scriptSignal
                and scriptSignal != prefRoot
                and scriptSignal in candidateRoots
                and not any(
                    language_profiles.get_character_script(ord(ch)) == "Latin" for ch in stripped if ch.isalpha()
                )
            ):
                return candidateRoots[scriptSignal]
    return preferred


def _auto_language_for_process_text(synth: Any, locale: str | None, text: str) -> str | None:
    candidates, single = _auto_language_candidates_or_single(synth)
    if not candidates:
        return None
    if single is not None:
        return single
    localeCandidate = synth._auto_language_candidate_for_language(locale, candidates) if locale else ""
    if getattr(_speakPipelineState, "depth", 0) > 0 and localeCandidate:
        return localeCandidate
    preferred = synth._auto_language_preferred(candidates, synth.voice)
    stripped = language_profiles.normalize_mathematical_alphanumeric(text).strip()
    if language_profiles.is_single_grapheme_token(stripped) or language_profiles.is_spelling_only_text(stripped):
        detected = synth._detect_auto_language(text, candidates, preferred)
        return detected or preferred
    detected = synth._detect_auto_language(text, candidates, None)
    if detected is not None:
        return detected
    return localeCandidate or preferred


def _auto_profile_variant_for_language(synth: Any, language: str | None) -> str | None:
    candidates = synth._auto_language_candidates()
    if not language or not candidates:
        return None
    targetLanguage = synth._auto_language_candidate_for_language(language, candidates)
    if not targetLanguage:
        return None
    profile = synth._auto_language_profile_for_language(targetLanguage)
    voice = str(profile.get("voice") or "")
    if synth._voice_matches_language(voice, targetLanguage):
        return voice
    return synth._voice_for_language(targetLanguage, synth.voice)


def _profile_int(value: Any, default: int, minimum: int = 0, maximum: int = 100) -> int:
    return audio_math.clamp_int(value, default, minimum, maximum)


def _profile_bool(value: Any, default: bool = False) -> bool:
    return audio_math.coerce_bool(value, default)


def _auto_profile_character_settings_for_language(synth: Any, language: str | None) -> dict[str, Any] | None:
    candidates = synth._auto_language_candidates()
    if not candidates:
        return None
    targetLanguage = language
    if not targetLanguage and len(candidates) == 1:
        targetLanguage = candidates[0]
    if not targetLanguage:
        return None
    profileLanguage = synth._auto_language_candidate_for_language(targetLanguage, candidates)
    if not profileLanguage:
        return None
    profile = synth._auto_language_profile_for_language(profileLanguage)
    try:
        synthConfig = config.conf["speech"][SYNTH_NAME]
    except Exception:
        return None
    return {
        "capPitchChange": _profile_int(profile.get("capPitchChange"), synthConfig.get("capPitchChange", 30), -100, 100),
        "sayCapForCapitals": _profile_bool(
            profile.get("sayCapForCapitals"),
            synthConfig.get("sayCapForCapitals", False),
        ),
        "beepForCapitals": _profile_bool(
            profile.get("beepForCapitals"),
            synthConfig.get("beepForCapitals", False),
        ),
        "useSpellingFunctionality": _profile_bool(
            profile.get("useSpellingFunctionality"),
            synthConfig.get("useSpellingFunctionality", True),
        ),
    }


def _auto_profile_character_context_with_language(
    locale: str | None,
    text: str | None,
) -> tuple[dict[str, Any], str | None, str | None] | None:
    if not isinstance(text, str):
        return None
    try:
        synth = synthDriverHandler.getSynth()
        if getattr(synth, "name", "") != SYNTH_NAME or not synth._auto_language_detection_enabled():
            return None
        targetLanguage = _auto_language_for_spelling_text(synth, text)
        settings = _auto_profile_character_settings_for_language(synth, targetLanguage)
        if settings is None:
            return None
        effectiveLocale = _nvda_locale_for_language(targetLanguage) or _nvda_locale_for_language(locale) or locale
        return settings, effectiveLocale, targetLanguage
    except Exception:
        log.debugWarning("Could not resolve Google TTS auto-language character settings.", exc_info=True)
        return None


def _single_auto_profile_character_settings() -> dict[str, Any] | None:
    try:
        synth = synthDriverHandler.getSynth()
        if getattr(synth, "name", "") != SYNTH_NAME or not synth._auto_language_detection_enabled():
            return None
        candidates = synth._auto_language_candidates()
        if not candidates:
            return None
        targetLanguage = (
            candidates[0] if len(candidates) == 1 else synth._auto_language_preferred(candidates, synth.voice)
        )
        return _auto_profile_character_settings_for_language(synth, targetLanguage)
    except Exception:
        log.debugWarning("Could not resolve single Google TTS auto-language character profile.", exc_info=True)
        return None


class _VoiceDictionarySynthProxy:
    """Expose a speaker variant to NVDA's voice dictionary loader without changing the live synth."""

    def __init__(self, synth: Any, voice: str, *args: Any, **kwargs: Any) -> None:
        self._synth = synth
        self.name = getattr(synth, "name", "")
        speakerVoiceInfos = getattr(synth, "_speaker_voice_infos", None)
        self.availableVoices = (
            speakerVoiceInfos() if callable(speakerVoiceInfos) else getattr(synth, "availableVoices", {})
        )
        self.voice = voice
        self.variant = voice

    def isSupported(self, setting: str, *args: Any, **kwargs: Any) -> bool:
        if setting == "voice":
            return self.voice in self.availableVoices
        return bool(_call_compat(self._synth.isSupported, setting, *args, **kwargs))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._synth, name)


_activeLoadedVoiceDictVariant: str | None = None
_voiceDictCache: dict[str, tuple[str | None, tuple[int, int] | None, list[Any]]] = {}


def _speech_dict_dictionary(definition: Any) -> Any | None:
    dictionary = getattr(definition, "dictionary", None)
    return dictionary if isinstance(dictionary, list) else None


def _resolve_nvda_voice_speech_dict() -> tuple[Any | None, Any | None]:
    """Return (voiceSpeechDictDefinition_or_None, voiceSpeechDict_or_None) without triggering deprecations."""
    definitions = getattr(speechDictHandler, "definitions", None)
    if definitions is not None:
        getDefinition = getattr(definitions, "getDictionaryDefinition", None)
        if callable(getDefinition):
            dictTypes = getattr(speechDictHandler, "types", None) or sys.modules.get("speechDictHandler.types")
            dictTypeCls = getattr(dictTypes, "DictionaryType", None) if dictTypes is not None else None
            voiceKey = getattr(dictTypeCls, "VOICE", None) if dictTypeCls is not None else None
            for key in (voiceKey, "voice") if voiceKey is not None else ("voice",):
                try:
                    definition = getDefinition(key)
                except Exception:
                    definition = None
                dictionary = _speech_dict_dictionary(definition)
                if dictionary is not None:
                    return definition, dictionary
        defs = getattr(definitions, "_speechDictDefinitions", None)
        if isinstance(defs, list):
            for d in defs:
                if getattr(d, "name", None) == "voice" or str(getattr(d, "source", "")).endswith("VOICE"):
                    dictionary = _speech_dict_dictionary(d)
                    if dictionary is not None:
                        return d, dictionary
    dictionaries = speechDictHandler.__dict__.get("dictionaries")
    if isinstance(dictionaries, dict):
        dictionary = dictionaries.get("voice")
        if isinstance(dictionary, list):
            return None, dictionary
    return None, None


def _file_stat_signature(filePath: str | None) -> tuple[int, int] | None:
    if not filePath:
        return None
    try:
        st = os.stat(filePath)
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _load_voice_dictionary_for_voice(synth: Any, voice: str) -> bool:
    global _activeLoadedVoiceDictVariant
    speakerVoiceInfos = getattr(synth, "_speaker_voice_infos", None)
    availableVoices = speakerVoiceInfos() if callable(speakerVoiceInfos) else getattr(synth, "availableVoices", {})
    if not voice or voice not in availableVoices:
        return False
    with _voiceDictLock:
        voiceDef, voiceDict = _resolve_nvda_voice_speech_dict()
        cached = _voiceDictCache.get(voice)
        if cached is not None and voiceDict is not None:
            cachedFileName, cachedStat, cachedEntries = cached
            currentStat = _file_stat_signature(cachedFileName)
            if currentStat == cachedStat:
                voiceDefPathMismatch = voiceDef is not None and getattr(voiceDef, "path", None) != cachedFileName
                if (
                    _activeLoadedVoiceDictVariant != voice
                    or getattr(voiceDict, "fileName", None) != cachedFileName
                    or voiceDefPathMismatch
                ):
                    voiceDict[:] = cachedEntries
                    voiceDict.fileName = cachedFileName
                    if voiceDef is not None:
                        with contextlib.suppress(Exception):
                            object.__setattr__(voiceDef, "path", cachedFileName)
                    _activeLoadedVoiceDictVariant = voice
                elif voiceDict != cachedEntries:
                    _voiceDictCache[voice] = (
                        cachedFileName,
                        currentStat,
                        list(voiceDict),
                    )
                return True
        elif _activeLoadedVoiceDictVariant == voice:
            return True
        loadVoiceDict = (
            _originalSpeechDictDefinitionsLoadVoiceDict
            or _originalSpeechDictLoadVoiceDict
            or getattr(getattr(speechDictHandler, "definitions", None), "loadVoiceDict", None)
            or getattr(speechDictHandler, "loadVoiceDict", None)
        )
        if not callable(loadVoiceDict):
            return False
        _call_compat(loadVoiceDict, _VoiceDictionarySynthProxy(synth, voice))
        _activeLoadedVoiceDictVariant = voice
        voiceDef, voiceDict = _resolve_nvda_voice_speech_dict()
        if voiceDict is not None:
            loadedFileName = getattr(voiceDict, "fileName", None) or (
                getattr(voiceDef, "path", None) if voiceDef is not None else None
            )
            _voiceDictCache[voice] = (
                loadedFileName,
                _file_stat_signature(loadedFileName),
                list(voiceDict),
            )
        return True


def _current_google_tts_speaker_id(synth: Any) -> str:
    return str(getattr(synth, "variant", "") or getattr(synth, "voice", "") or "")


def _patch_google_tts_voice_dictionary_loading() -> None:
    global _originalSpeechDictLoadVoiceDict, _originalSpeechDictDefinitionsLoadVoiceDict
    global _patchedSpeechDictLoadVoiceDict, _patchedSpeechDictDefinitionsLoadVoiceDict
    global _voiceDictionaryLoadingPatchActive
    if _patchedSpeechDictLoadVoiceDict is not None or _patchedSpeechDictDefinitionsLoadVoiceDict is not None:
        return
    definitions = getattr(speechDictHandler, "definitions", None)
    topLoadVoiceDict = getattr(speechDictHandler, "loadVoiceDict", None)
    defsLoadVoiceDict = getattr(definitions, "loadVoiceDict", None) if definitions is not None else None
    loadVoiceDict = defsLoadVoiceDict or topLoadVoiceDict
    if loadVoiceDict is None:
        log.debugWarning(
            "NVDA speechDictHandler.loadVoiceDict is unavailable; Google TTS voice dictionary patch disabled."
        )
        return
    _originalSpeechDictLoadVoiceDict = topLoadVoiceDict
    _originalSpeechDictDefinitionsLoadVoiceDict = defsLoadVoiceDict
    originalLoadVoiceDict = loadVoiceDict
    patchActive = [True]
    _voiceDictionaryLoadingPatchActive = patchActive

    def _make_load_voice_dict_wrapper(targetLoadVoiceDict: Any) -> Any:
        def wrapped_load_voice_dict(synth: Any, *args: Any, **kwargs: Any) -> None:
            global _activeLoadedVoiceDictVariant
            if not patchActive[0]:
                _call_compat(targetLoadVoiceDict, synth, *args, **kwargs)
                return
            try:
                if getattr(synth, "name", "") == SYNTH_NAME:
                    voice = _current_google_tts_speaker_id(synth)
                    if voice and _load_voice_dictionary_for_voice(synth, voice):
                        return
            except Exception:
                log.debugWarning("Could not load Google TTS voice dictionary for the selected variant.", exc_info=True)
            with _voiceDictLock:
                _activeLoadedVoiceDictVariant = None
            _call_compat(targetLoadVoiceDict, synth, *args, **kwargs)

        return _wrap_nvda_callable(wrapped_load_voice_dict, targetLoadVoiceDict)

    _primaryLoadVoiceDictWrapper = _make_load_voice_dict_wrapper(originalLoadVoiceDict)

    def load_voice_dictionary_for_google_tts_variant(synth: Any, *args: Any, **kwargs: Any) -> None:
        _primaryLoadVoiceDictWrapper(synth, *args, **kwargs)

    _wrap_nvda_callable(load_voice_dictionary_for_google_tts_variant, originalLoadVoiceDict)
    if _originalSpeechDictDefinitionsLoadVoiceDict is not None:
        _patchedSpeechDictDefinitionsLoadVoiceDict = load_voice_dictionary_for_google_tts_variant
        if definitions is not None:
            definitions.loadVoiceDict = _patchedSpeechDictDefinitionsLoadVoiceDict
    if _originalSpeechDictLoadVoiceDict is not None:
        _patchedSpeechDictLoadVoiceDict = (
            load_voice_dictionary_for_google_tts_variant
            if _originalSpeechDictLoadVoiceDict is originalLoadVoiceDict
            else _make_load_voice_dict_wrapper(_originalSpeechDictLoadVoiceDict)
        )
        speechDictHandler.loadVoiceDict = _patchedSpeechDictLoadVoiceDict
    try:
        currentSynth = synthDriverHandler.getSynth()
        if getattr(currentSynth, "name", "") == SYNTH_NAME:
            load_voice_dictionary_for_google_tts_variant(currentSynth)
    except Exception:
        log.debugWarning("Could not load active Google TTS variant voice dictionary on patch init.", exc_info=True)


def _unpatch_google_tts_voice_dictionary_loading() -> None:
    global _originalSpeechDictLoadVoiceDict, _originalSpeechDictDefinitionsLoadVoiceDict
    global _patchedSpeechDictLoadVoiceDict, _patchedSpeechDictDefinitionsLoadVoiceDict
    global _activeLoadedVoiceDictVariant, _voiceDictionaryLoadingPatchActive
    if _patchedSpeechDictLoadVoiceDict is None and _patchedSpeechDictDefinitionsLoadVoiceDict is None:
        return
    if _voiceDictionaryLoadingPatchActive is not None:
        _voiceDictionaryLoadingPatchActive[0] = False
        _voiceDictionaryLoadingPatchActive = None
    _restore_patched_attr(
        speechDictHandler, "loadVoiceDict", _patchedSpeechDictLoadVoiceDict, _originalSpeechDictLoadVoiceDict
    )
    definitions = getattr(speechDictHandler, "definitions", None)
    _restore_patched_attr(
        definitions,
        "loadVoiceDict",
        _patchedSpeechDictDefinitionsLoadVoiceDict,
        _originalSpeechDictDefinitionsLoadVoiceDict,
    )
    _originalSpeechDictLoadVoiceDict = None
    _originalSpeechDictDefinitionsLoadVoiceDict = None
    _patchedSpeechDictLoadVoiceDict = None
    _patchedSpeechDictDefinitionsLoadVoiceDict = None
    with _voiceDictLock:
        _activeLoadedVoiceDictVariant = None
        _voiceDictCache.clear()


def _is_end_utterance_command(item: Any) -> bool:
    return (EndUtteranceCommand is not None and isinstance(item, EndUtteranceCommand)) or type(
        item
    ).__name__ == "EndUtteranceCommand"


def _strip_external_lang_changes_and_coalesce(speechSequence: list[Any]) -> list[Any]:
    normalizedSequence: list[Any] = []
    mergeNextStr = False
    for item in speechSequence:
        if isinstance(item, LangChangeCommand):
            googleLanguage = _google_lang_change_language(item)
            if googleLanguage is _MISSING_GOOGLE_TTS_LANGUAGE:
                if normalizedSequence and isinstance(normalizedSequence[-1], str):
                    mergeNextStr = True
                continue
        if mergeNextStr and isinstance(item, str) and normalizedSequence and isinstance(normalizedSequence[-1], str):
            normalizedSequence[-1] = normalizedSequence[-1] + item
            mergeNextStr = False
            continue
        mergeNextStr = False
        normalizedSequence.append(item)
    return normalizedSequence


def _strip_google_profile_lang_commands(speechSequence: list[Any]) -> list[Any]:
    if any(isinstance(item, _GoogleTtsProfileLangCommand) for item in speechSequence):
        return [item for item in speechSequence if not isinstance(item, _GoogleTtsProfileLangCommand)]
    return speechSequence


def _filter_auto_language_speech_sequence(speechSequence: list[Any], *args: Any, **kwargs: Any) -> list[Any]:
    try:
        synth = synthDriverHandler.getSynth()
    except Exception:
        return _strip_google_profile_lang_commands(speechSequence)
    if getattr(synth, "name", "") != SYNTH_NAME:
        return _strip_google_profile_lang_commands(speechSequence)
    try:
        autoLanguageEnabled = bool(synth._auto_language_detection_enabled())
    except Exception:
        log.debugWarning("Could not read Google TTS automatic language profile state.", exc_info=True)
        autoLanguageEnabled = False
    if not autoLanguageEnabled:
        return _strip_google_profile_lang_commands(speechSequence)
    speechSequence = _strip_external_lang_changes_and_coalesce(speechSequence)
    try:
        candidates = synth._auto_language_candidates()
        preferred = synth._auto_language_preferred(candidates, synth.voice) if candidates else None
    except Exception:
        candidates = []
        preferred = None
    if len(candidates) <= 1:
        singleProfileFiltered: list[Any] = []
        for item in speechSequence:
            if isinstance(item, (LangChangeCommand, _GoogleTtsProfileLangCommand)):
                continue
            if isinstance(item, str) and item:
                singleProfileFiltered.append(language_profiles.normalize_mathematical_alphanumeric(item))
            else:
                singleProfileFiltered.append(item)
        return singleProfileFiltered
    baseLanguage = None
    try:
        baseLanguage = synth.voice
        if baseLanguage not in getattr(synth, "availableVoices", {}):
            baseLanguage = synth.catalog.language_for_voice(synth.voice)
    except Exception:
        log.debugWarning("Could not resolve Google TTS base language for speech filtering.", exc_info=True)
    filtered: list[Any] = []
    currentAutoLanguage: str | None = None
    inCharacterMode = False
    inSpellingSequence = False
    spellingSequenceLanguage: str | None = None
    nonEmptyStrCount = sum(1 for x in speechSequence if isinstance(x, str) and x.strip())
    for idx, item in enumerate(speechSequence):
        if CharacterModeCommand is not None and isinstance(item, CharacterModeCommand):
            inCharacterMode = bool(getattr(item, "state", False))
            filtered.append(item)
            continue
        if SuppressUnicodeNormalizationCommand is not None and isinstance(item, SuppressUnicodeNormalizationCommand):
            if not bool(getattr(item, "state", False)):
                inSpellingSequence = False
                spellingSequenceLanguage = None
            filtered.append(item)
            continue
        if _is_end_utterance_command(item):
            inCharacterMode = False
            filtered.append(item)
            continue
        if isinstance(item, _GoogleTtsProfileLangCommand):
            currentAutoLanguage = item.language if isinstance(item.language, str) else None
            if item.language is None:
                inSpellingSequence = False
                spellingSequenceLanguage = None
            elif item.spelling:
                inSpellingSequence = True
                spellingSequenceLanguage = currentAutoLanguage
            else:
                inSpellingSequence = False
                spellingSequenceLanguage = None
            filtered.append(item)
            continue
        if isinstance(item, LangChangeCommand):
            googleLanguage = _google_lang_change_language(item)
            if googleLanguage is _MISSING_GOOGLE_TTS_LANGUAGE:
                continue
            currentAutoLanguage = googleLanguage if isinstance(googleLanguage, str) else None
            if getattr(item, _GOOGLE_TTS_SPELLING_LANG_ATTR, False):
                inSpellingSequence = True
                spellingSequenceLanguage = currentAutoLanguage
            else:
                inSpellingSequence = False
                spellingSequenceLanguage = None
            filtered.append(item)
            continue
        if isinstance(item, str) and item:
            stripped = item.strip()
            if not stripped:
                filtered.append(item)
                continue
            normalizedItem = language_profiles.normalize_mathematical_alphanumeric(item)
            normalizedStripped = normalizedItem.strip() or stripped
            # Multi-item utterances with CharacterModeCommand (such as UI access key announcements)
            # stay in the active utterance language rather than switching to preferredLanguage.
            if inCharacterMode and not inSpellingSequence and nonEmptyStrCount > 1 and currentAutoLanguage is not None:
                filtered.append(normalizedItem)
                continue
            # Typing, spelling, and character navigation mode:
            # Route directly to preferred language (or matching non-preferred candidate script for a single char).
            isSingleGrapheme = language_profiles.is_single_grapheme_token(normalizedStripped)
            if preferred and (inCharacterMode or inSpellingSequence or (nonEmptyStrCount == 1 and isSingleGrapheme)):
                nonPreferredMatch = (
                    language_detector.resolve_single_grapheme_candidate(normalizedStripped, candidates, preferred)
                    if isSingleGrapheme
                    else None
                )
                if nonPreferredMatch:
                    targetLang = nonPreferredMatch
                elif inSpellingSequence and (spellingSequenceLanguage or currentAutoLanguage):
                    targetLang = spellingSequenceLanguage or currentAutoLanguage
                else:
                    targetLang = preferred or baseLanguage

                if targetLang is not None and not _language_matches(currentAutoLanguage, targetLang):
                    _append_google_lang_change(filtered, targetLang)
                    currentAutoLanguage = targetLang
                filtered.append(normalizedItem)
                continue

            if candidates and preferred:
                defaultLang = currentAutoLanguage
                if defaultLang is None and not language_profiles.has_language_words(item):
                    for nextItem in speechSequence[idx + 1 :]:
                        if isinstance(nextItem, str) and language_profiles.has_language_words(nextItem):
                            try:
                                nextSegments = language_profiles.segment_mixed_text(
                                    nextItem,
                                    candidates,
                                    preferred,
                                )
                                if nextSegments:
                                    defaultLang = nextSegments[0][1]
                            except Exception:
                                pass
                            break
                try:
                    segments = language_profiles.segment_mixed_text(
                        item,
                        candidates,
                        preferred,
                        defaultLanguage=defaultLang,
                    )
                except Exception:
                    log.debugWarning("Could not segment mixed text for Google TTS auto-language.", exc_info=True)
                    segments = [(item, defaultLang or preferred)]

                for segText, segLang in segments:
                    targetLang = segLang or baseLanguage or preferred
                    if targetLang is not None and not _language_matches(currentAutoLanguage, targetLang):
                        _append_google_lang_change(filtered, targetLang)
                        currentAutoLanguage = targetLang
                    filtered.append(segText)
                continue

            try:
                targetLanguage = _auto_detect_language_for_speech_filter(synth, item)
            except Exception:
                log.debugWarning("Could not auto-detect Google TTS speech language.", exc_info=True)
                targetLanguage = None
            if targetLanguage is None and currentAutoLanguage is not None:
                targetLanguage = baseLanguage
            if targetLanguage is not None and not _language_matches(currentAutoLanguage, targetLanguage):
                _append_google_lang_change(filtered, targetLanguage)
                currentAutoLanguage = targetLanguage
            filtered.append(language_profiles.normalize_mathematical_alphanumeric(item))
            continue
        filtered.append(item)
    return filtered


def _speech_filter_extension() -> Any:
    extensions = getattr(speech, "extensions", None)
    return getattr(extensions, "filter_speechSequence", None)


def _register_auto_language_speech_filter() -> None:
    global _autoLanguageSpeechFilterRegistered
    if _autoLanguageSpeechFilterRegistered:
        return
    filterExtension = _speech_filter_extension()
    register = getattr(filterExtension, "register", None)
    if not callable(register):
        log.debug("NVDA speech.extensions.filter_speechSequence is unavailable; using speak() fallback.")
        return
    register(_filter_auto_language_speech_sequence)
    moveToEnd = getattr(filterExtension, "moveToEnd", None)
    if callable(moveToEnd):
        try:
            # Run before NVDA language reporting so profile-enabled names follow Google detection.
            moveToEnd(_filter_auto_language_speech_sequence, last=False)
        except Exception:
            log.debugWarning("Could not prioritize Google TTS speech sequence filter.", exc_info=True)
    _autoLanguageSpeechFilterRegistered = True


def _unregister_auto_language_speech_filter() -> None:
    global _autoLanguageSpeechFilterRegistered
    if not _autoLanguageSpeechFilterRegistered:
        return
    filterExtension = _speech_filter_extension()
    unregister = getattr(filterExtension, "unregister", None)
    if callable(unregister):
        try:
            unregister(_filter_auto_language_speech_sequence)
        except Exception:
            log.debugWarning("Could not unregister Google TTS auto-language speech filter.", exc_info=True)
    _autoLanguageSpeechFilterRegistered = False


_CONFIG_MISSING = object()


def _normalize_text_for_auto_profile(text: str) -> str:
    if not _nvda_unicode_normalization_enabled() or unicodedata.normalize("NFKC", text) == text:
        return language_profiles.normalize_mathematical_alphanumeric(text)
    return text


@contextlib.contextmanager
def _temporary_config_override(section: Any, updates: dict[str, Any]) -> Any:
    if section is None or not updates:
        yield
        return
    cache = getattr(section, "_cache", None)
    if isinstance(cache, dict) and hasattr(section, "profiles"):
        savedCache = {key: cache.get(key, _CONFIG_MISSING) for key in updates}
        cache.update(updates)
        try:
            yield
        finally:
            for key, prevValue in savedCache.items():
                if prevValue is _CONFIG_MISSING:
                    cache.pop(key, None)
                else:
                    cache[key] = prevValue
        return
    savedValues = {key: section.get(key, _CONFIG_MISSING) for key in updates}
    for key, value in updates.items():
        section[key] = value
    try:
        yield
    finally:
        for key, prevValue in savedValues.items():
            if prevValue is _CONFIG_MISSING:
                with contextlib.suppress(Exception):
                    del section[key]
            else:
                with contextlib.suppress(Exception):
                    section[key] = prevValue


def _patch_auto_language_voice_dictionary() -> None:
    global _originalSpeechSpeak, _originalSpeechPackageSpeak, _originalSayAllSpeak
    global _originalSayAllSpeakWithoutPauses, _originalSayAllInitialize
    global _originalSpeechProcessText, _originalSpeechPackageProcessText
    global _originalSpeechGetSpellingSpeech, _originalSpeechPackageGetSpellingSpeech
    global _originalSpeechGetSingleCharDescription, _originalSpeechPackageGetSingleCharDescription
    global _originalShortcutKeysShouldUseSpellingFunctionality
    global _originalLanguageHandlingShouldMakeLangChangeCommand
    global _originalLanguageHandlingShouldSwitchVoice
    global _originalSpeechManagerShouldSwitchVoice
    global _patchedSpeechSpeak, _patchedSpeechPackageSpeak, _patchedSayAllSpeak
    global _patchedSayAllSpeakWithoutPauses, _patchedSayAllInitialize
    global _patchedSpeechProcessText, _patchedSpeechPackageProcessText
    global _patchedSpeechGetSpellingSpeech, _patchedSpeechPackageGetSpellingSpeech
    global _patchedSpeechGetSingleCharDescription, _patchedSpeechPackageGetSingleCharDescription
    global _patchedShortcutKeysShouldUseSpellingFunctionality
    global _patchedLanguageHandlingShouldMakeLangChangeCommand
    global _patchedLanguageHandlingShouldSwitchVoice
    global _patchedSpeechManagerShouldSwitchVoice
    global _autoLanguagePatchActive
    if _originalSpeechProcessText is not None:
        return
    _originalSpeechSpeak = getattr(speechModule, "speak", None)
    _originalSpeechPackageSpeak = getattr(speech, "speak", None)
    _originalSayAllInitialize = getattr(sayAllModule, "initialize", None) if sayAllModule is not None else None
    _originalSpeechProcessText = speechModule.processText
    _originalSpeechPackageProcessText = getattr(speech, "processText", None)
    _originalSpeechGetSpellingSpeech = speechModule.getSpellingSpeech
    _originalSpeechPackageGetSpellingSpeech = getattr(speech, "getSpellingSpeech", None)
    _originalSpeechGetSingleCharDescription = getattr(speechModule, "getSingleCharDescription", None)
    _originalSpeechPackageGetSingleCharDescription = getattr(speech, "getSingleCharDescription", None)
    _originalShortcutKeysShouldUseSpellingFunctionality = getattr(
        shortcutKeysModule,
        "shouldUseSpellingFunctionality",
        None,
    )
    _originalLanguageHandlingShouldMakeLangChangeCommand = (
        getattr(languageHandlingModule, "shouldMakeLangChangeCommand", None)
        if languageHandlingModule is not None
        else None
    )
    _originalLanguageHandlingShouldSwitchVoice = (
        getattr(languageHandlingModule, "shouldSwitchVoice", None) if languageHandlingModule is not None else None
    )
    _originalSpeechManagerShouldSwitchVoice = (
        getattr(speechManagerModule, "shouldSwitchVoice", None) if speechManagerModule is not None else None
    )
    originalSpeak = _originalSpeechSpeak
    originalProcessText = _originalSpeechProcessText
    originalGetSpellingSpeech = _originalSpeechGetSpellingSpeech
    originalGetSingleCharDescription = _originalSpeechGetSingleCharDescription
    originalShouldUseSpellingFunctionality = _originalShortcutKeysShouldUseSpellingFunctionality
    originalShouldMakeLangChangeCommand = _originalLanguageHandlingShouldMakeLangChangeCommand
    originalShouldSwitchVoice = _originalLanguageHandlingShouldSwitchVoice
    originalManagerShouldSwitchVoice = _originalSpeechManagerShouldSwitchVoice
    patchActive = [True]
    _autoLanguagePatchActive = patchActive

    def make_speak_with_auto_profile(targetSpeak: Any) -> Any:
        def wrapped_speak_with_auto_profile(*args: Any, **kwargs: Any) -> Any:
            if targetSpeak is None:
                return None
            if not patchActive[0] or not _google_auto_language_detection_active():
                return _call_compat(targetSpeak, *args, **kwargs)
            multipleProfiles = _google_auto_language_multiple_profiles_active()
            with _speechConfigOverlayLock, contextlib.ExitStack() as stack:
                try:
                    speechConfig = config.conf["speech"]
                    speechUpdates: dict[str, Any] = {}
                    if multipleProfiles and "autoDialectSwitching" in speechConfig:
                        speechUpdates["autoDialectSwitching"] = True
                    if languageHandlingModule is None and "autoLanguageSwitching" in speechConfig:
                        speechUpdates["autoLanguageSwitching"] = multipleProfiles
                    if speechUpdates:
                        stack.enter_context(_temporary_config_override(speechConfig, speechUpdates))
                except Exception:
                    log.debugWarning("Could not apply Google TTS auto-language speech flags.", exc_info=True)
                prevDepth = getattr(_speakPipelineState, "depth", 0)
                _speakPipelineState.depth = prevDepth + 1
                try:
                    effectiveArgs = args
                    effectiveKwargs = kwargs
                    if (
                        not _autoLanguageSpeechFilterRegistered
                        and prevDepth == 0
                        and not callable(getattr(_speech_filter_extension(), "register", None))
                    ):
                        speechSequence = _extract_named_arg(args, kwargs, "speechSequence", 0)
                        if speechSequence is not None:
                            try:
                                filteredSequence = _filter_auto_language_speech_sequence(list(speechSequence))
                                effectiveArgs, effectiveKwargs = _replace_speech_sequence_arg(
                                    args, kwargs, filteredSequence
                                )
                            except Exception:
                                log.debugWarning(
                                    "Could not apply Google TTS auto-language speech filter fallback.",
                                    exc_info=True,
                                )
                    return _call_compat(targetSpeak, *effectiveArgs, **effectiveKwargs)
                finally:
                    _speakPipelineState.depth = max(0, getattr(_speakPipelineState, "depth", 1) - 1)

        return _wrap_nvda_callable(wrapped_speak_with_auto_profile, targetSpeak)

    _defaultSpeakWithAutoProfile = make_speak_with_auto_profile(originalSpeak)

    def speak_with_auto_profile(*args: Any, **kwargs: Any) -> Any:
        return _defaultSpeakWithAutoProfile(*args, **kwargs)

    _wrap_nvda_callable(speak_with_auto_profile, originalSpeak)

    package_speak_with_auto_profile = (
        speak_with_auto_profile
        if _originalSpeechPackageSpeak is originalSpeak
        else make_speak_with_auto_profile(_originalSpeechPackageSpeak)
    )

    def make_speak_without_pauses_with_auto_profile(targetSpeakWithoutPauses: Any) -> Any:
        def wrapped_speak_without_pauses_with_auto_profile(*args: Any, **kwargs: Any) -> bool:
            if targetSpeakWithoutPauses is None:
                return False
            if not patchActive[0]:
                return bool(_call_compat(targetSpeakWithoutPauses, *args, **kwargs))
            speechSequence = _extract_named_arg(args, kwargs, "speechSequence", 0)
            newArgs = args
            newKwargs = kwargs
            if speechSequence is not None and _google_auto_language_detection_active():
                try:
                    coalesced = _strip_external_lang_changes_and_coalesce(list(speechSequence))
                    newArgs, newKwargs = _replace_speech_sequence_arg(args, kwargs, coalesced)
                except Exception:
                    log.debugWarning("Could not coalesce speech sequence for SayAll.", exc_info=True)
            return bool(_call_compat(targetSpeakWithoutPauses, *newArgs, **newKwargs))

        return _wrap_nvda_callable(wrapped_speak_without_pauses_with_auto_profile, targetSpeakWithoutPauses)

    def make_process_text_with_auto_voice_dictionary(targetProcessText: Any) -> Any:
        def wrapped_process_text(*args: Any, **kwargs: Any) -> str:
            if not patchActive[0]:
                return str(_call_compat(targetProcessText, *args, **kwargs))
            locale = _extract_named_arg(args, kwargs, "locale", 0)
            text = _extract_named_arg(args, kwargs, "text", 1)

            def call_original_with_locale(
                effectiveLocale: str | None = None,
                currentArgs: tuple[Any, ...] = args,
                currentKwargs: dict[str, Any] = kwargs,
            ) -> str:
                updatedArgs, updatedKwargs = (
                    _replace_text_locale(
                        currentArgs,
                        currentKwargs,
                        textIndex=1,
                        localeIndex=0,
                        locale=effectiveLocale,
                    )
                    if effectiveLocale is not None
                    else (currentArgs, currentKwargs)
                )
                return str(_call_compat(targetProcessText, *updatedArgs, **updatedKwargs))

            if (locale is not None and not isinstance(locale, str)) or not isinstance(text, str):
                return call_original_with_locale()

            effectiveLocale: str | None = None
            effectiveArgs = args
            effectiveKwargs = kwargs
            synth: Any = None
            targetVariant: str | None = None
            currentVariant = ""
            autoLanguageActive = False
            try:
                synth = synthDriverHandler.getSynth()
                if getattr(synth, "name", "") == SYNTH_NAME:
                    normalizedText = _normalize_text_for_auto_profile(text)
                    if normalizedText != text:
                        text = normalizedText
                        effectiveArgs, effectiveKwargs = _replace_text_locale(
                            args,
                            kwargs,
                            textIndex=1,
                            localeIndex=0,
                            text=normalizedText,
                        )
                    if synth._auto_language_detection_enabled():
                        autoLanguageActive = True
                        targetLanguage = _auto_language_for_process_text(synth, locale, text)
                        effectiveLocale = (
                            _nvda_locale_for_language(targetLanguage) or _nvda_locale_for_language(locale) or locale
                        )
                        targetVariant = _auto_profile_variant_for_language(synth, targetLanguage or effectiveLocale)
                        currentVariant = _current_google_tts_speaker_id(synth)
            except Exception:
                log.debugWarning("Could not apply Google TTS auto-language voice dictionary.", exc_info=True)
                return call_original_with_locale()

            if not autoLanguageActive or synth is None:
                return call_original_with_locale(effectiveLocale, effectiveArgs, effectiveKwargs)

            with _voiceDictLock:
                previousVariant = _activeLoadedVoiceDictVariant or currentVariant
                restoreVoiceDict = False
                if targetVariant and targetVariant != previousVariant:
                    try:
                        restoreVoiceDict = _load_voice_dictionary_for_voice(synth, targetVariant)
                    except Exception:
                        log.debugWarning("Could not apply Google TTS auto-language voice dictionary.", exc_info=True)
                        restoreVoiceDict = False
                try:
                    return call_original_with_locale(effectiveLocale, effectiveArgs, effectiveKwargs)
                finally:
                    if restoreVoiceDict and previousVariant:
                        try:
                            _load_voice_dictionary_for_voice(synth, previousVariant)
                        except Exception:
                            log.debugWarning("Could not restore Google TTS voice dictionary.", exc_info=True)

        return _wrap_nvda_callable(wrapped_process_text, targetProcessText)

    _defaultProcessTextWithAutoVoiceDict = make_process_text_with_auto_voice_dictionary(originalProcessText)

    def process_text_with_auto_voice_dictionary(*args: Any, **kwargs: Any) -> str:
        return str(_defaultProcessTextWithAutoVoiceDict(*args, **kwargs))

    _wrap_nvda_callable(process_text_with_auto_voice_dictionary, originalProcessText)
    package_process_text_with_auto_voice_dictionary = (
        process_text_with_auto_voice_dictionary
        if _originalSpeechPackageProcessText is originalProcessText
        else (
            make_process_text_with_auto_voice_dictionary(_originalSpeechPackageProcessText)
            if _originalSpeechPackageProcessText is not None
            else None
        )
    )

    def _iter_spelling_or_char_desc_with_auto_profile(
        targetFunc: Any,
        logLabel: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if targetFunc is None:
            return
        if not patchActive[0]:
            yield from _call_compat(targetFunc, *args, **kwargs)
            return
        rawText = _extract_named_arg(args, kwargs, "text", 0)
        rawLocale = _extract_named_arg(args, kwargs, "locale", 1)
        text = rawText
        try:
            synth = synthDriverHandler.getSynth()
            if isinstance(text, str) and getattr(synth, "name", "") == SYNTH_NAME:
                text = _normalize_text_for_auto_profile(text)
        except Exception:
            synth = None
        rawArgs, rawKwargs = (
            _replace_text_locale(args, kwargs, textIndex=0, localeIndex=1, text=text)
            if isinstance(text, str) and text != rawText
            else (args, kwargs)
        )
        context = _auto_profile_character_context_with_language(rawLocale, text)
        if not context:
            yield from _call_compat(targetFunc, *rawArgs, **rawKwargs)
            return
        settings, effectiveLocale, targetLanguage = context
        multipleProfiles = _google_auto_language_multiple_profiles_active()
        spellingLanguage = targetLanguage or effectiveLocale
        effectiveArgs, effectiveKwargs = _replace_text_locale(
            rawArgs,
            rawKwargs,
            textIndex=0,
            localeIndex=1,
            locale=effectiveLocale if effectiveLocale != rawLocale else _UNSET,
        )
        items: list[Any] | None = None
        with _speechConfigOverlayLock:
            speechConfig: Any = None
            synthConfig: Any = None
            speechUpdates: dict[str, Any] = {}
            try:
                speechConfig = config.conf["speech"]
                synthConfig = speechConfig[SYNTH_NAME]
                if "autoDialectSwitching" in speechConfig:
                    speechUpdates["autoDialectSwitching"] = True
                if languageHandlingModule is None and "autoLanguageSwitching" in speechConfig:
                    speechUpdates["autoLanguageSwitching"] = multipleProfiles
            except Exception:
                log.debugWarning("Could not apply Google TTS auto-language %s settings.", logLabel, exc_info=True)
            else:
                with (
                    _temporary_config_override(speechConfig, speechUpdates),
                    _temporary_config_override(synthConfig, dict(settings)),
                ):
                    items = list(_call_compat(targetFunc, *effectiveArgs, **effectiveKwargs))
        if items is None:
            yield from _call_compat(targetFunc, *rawArgs, **rawKwargs)
            return

        def _is_post_utterance_reset_command(cmd: Any) -> bool:
            if _is_end_utterance_command(cmd):
                return True
            if CharacterModeCommand is not None and isinstance(cmd, CharacterModeCommand):
                return not bool(getattr(cmd, "state", False))
            if SuppressUnicodeNormalizationCommand is not None and isinstance(cmd, SuppressUnicodeNormalizationCommand):
                return not bool(getattr(cmd, "state", False))
            return False

        trailingAfterUtterance: list[Any] = []
        endUtteranceIndex: int | None = None
        for idx in range(len(items) - 1, -1, -1):
            if _is_end_utterance_command(items[idx]):
                endUtteranceIndex = idx
                break
            if not _is_post_utterance_reset_command(items[idx]):
                break
        if endUtteranceIndex is not None:
            while endUtteranceIndex > 0 and _is_end_utterance_command(items[endUtteranceIndex - 1]):
                endUtteranceIndex -= 1
            trailingAfterUtterance = items[endUtteranceIndex:]
            del items[endUtteranceIndex:]
        emittedLangCommand = False
        if multipleProfiles and spellingLanguage:
            yield _google_lang_change_command(spellingLanguage, spelling=True)
            yield _GoogleTtsProfileLangCommand(spellingLanguage, spelling=True)
            emittedLangCommand = True
        for item in items:
            if isinstance(item, LangChangeCommand):
                continue
            yield item
        if emittedLangCommand:
            yield _google_lang_change_command(None)
            yield _GoogleTtsProfileLangCommand(None)
        yield from trailingAfterUtterance

    def make_spelling_or_char_desc_wrapper(targetFunc: Any, logLabel: str) -> Any:
        def wrapped_spelling_or_char_desc(*args: Any, **kwargs: Any) -> Any:
            yield from _iter_spelling_or_char_desc_with_auto_profile(
                targetFunc,
                logLabel,
                *args,
                **kwargs,
            )

        return _wrap_nvda_callable(wrapped_spelling_or_char_desc, targetFunc)

    def get_spelling_speech_with_auto_profile(*args: Any, **kwargs: Any) -> Any:
        yield from _iter_spelling_or_char_desc_with_auto_profile(
            originalGetSpellingSpeech,
            "spelling",
            *args,
            **kwargs,
        )

    _wrap_nvda_callable(get_spelling_speech_with_auto_profile, originalGetSpellingSpeech)
    package_get_spelling_speech_with_auto_profile = (
        get_spelling_speech_with_auto_profile
        if _originalSpeechPackageGetSpellingSpeech is originalGetSpellingSpeech
        else (
            make_spelling_or_char_desc_wrapper(_originalSpeechPackageGetSpellingSpeech, "spelling")
            if _originalSpeechPackageGetSpellingSpeech is not None
            else None
        )
    )

    def get_single_char_description_with_auto_profile(*args: Any, **kwargs: Any) -> Any:
        yield from _iter_spelling_or_char_desc_with_auto_profile(
            originalGetSingleCharDescription,
            "character description",
            *args,
            **kwargs,
        )

    _wrap_nvda_callable(get_single_char_description_with_auto_profile, originalGetSingleCharDescription)
    package_get_single_char_description_with_auto_profile = (
        get_single_char_description_with_auto_profile
        if _originalSpeechPackageGetSingleCharDescription is originalGetSingleCharDescription
        else (
            make_spelling_or_char_desc_wrapper(
                _originalSpeechPackageGetSingleCharDescription,
                "character description",
            )
            if _originalSpeechPackageGetSingleCharDescription is not None
            else None
        )
    )

    def should_use_spelling_functionality_with_auto_profile(*args: Any, **kwargs: Any) -> bool:
        settings = _single_auto_profile_character_settings() if patchActive[0] else None
        if settings is not None:
            if CharacterModeCommand is not None:
                try:
                    synth = synthDriverHandler.getSynth()
                    supportedCommands = getattr(synth, "supportedCommands", None)
                    if supportedCommands is not None and CharacterModeCommand not in supportedCommands:
                        return False
                except Exception:
                    pass
            return bool(settings.get("useSpellingFunctionality", True))
        if originalShouldUseSpellingFunctionality is not None:
            return bool(_call_compat(originalShouldUseSpellingFunctionality, *args, **kwargs))
        return True

    _wrap_nvda_callable(
        should_use_spelling_functionality_with_auto_profile,
        originalShouldUseSpellingFunctionality,
    )

    def should_make_lang_change_command_with_auto_profile(*args: Any, **kwargs: Any) -> bool:
        if patchActive[0] and _google_auto_language_detection_active():
            return getattr(_speakPipelineState, "depth", 0) > 0 and _google_auto_language_multiple_profiles_active()
        if originalShouldMakeLangChangeCommand is not None:
            return bool(_call_compat(originalShouldMakeLangChangeCommand, *args, **kwargs))
        return False

    _wrap_nvda_callable(
        should_make_lang_change_command_with_auto_profile,
        originalShouldMakeLangChangeCommand,
    )

    def _make_should_switch_voice_wrapper(targetFn: Any, fallbackFn: Any = None) -> Any:
        def should_switch_voice_with_auto_profile(*args: Any, **kwargs: Any) -> bool:
            if patchActive[0] and _google_auto_language_detection_active():
                return _google_auto_language_multiple_profiles_active()
            if targetFn is not None:
                return bool(_call_compat(targetFn, *args, **kwargs))
            if fallbackFn is not None:
                return bool(_call_compat(fallbackFn, *args, **kwargs))
            return False

        return _wrap_nvda_callable(should_switch_voice_with_auto_profile, targetFn or fallbackFn)

    should_switch_voice_with_auto_profile = _make_should_switch_voice_wrapper(
        originalShouldSwitchVoice,
        originalManagerShouldSwitchVoice,
    )
    if originalManagerShouldSwitchVoice is None or originalManagerShouldSwitchVoice is originalShouldSwitchVoice:
        manager_should_switch_voice_with_auto_profile = should_switch_voice_with_auto_profile
    else:
        manager_should_switch_voice_with_auto_profile = _make_should_switch_voice_wrapper(
            originalManagerShouldSwitchVoice
        )

    def _patch_say_all_handler() -> None:
        global _originalSayAllSpeak, _originalSayAllSpeakWithoutPauses
        global _patchedSayAllSpeak, _patchedSayAllSpeakWithoutPauses
        sayAllSpeechWithoutPauses = (
            getattr(getattr(sayAllModule, "SayAllHandler", None), "speechWithoutPausesInstance", None)
            if sayAllModule is not None
            else None
        )
        if sayAllSpeechWithoutPauses is None:
            return
        currentSpeak = getattr(sayAllSpeechWithoutPauses, "speak", None)
        if (
            currentSpeak is not None
            and not _callable_contains_target(currentSpeak, speak_with_auto_profile)
            and (_patchedSayAllSpeak is None or not _callable_contains_target(currentSpeak, _patchedSayAllSpeak))
        ):
            _originalSayAllSpeak = currentSpeak
            _patchedSayAllSpeak = (
                speak_with_auto_profile if currentSpeak is originalSpeak else make_speak_with_auto_profile(currentSpeak)
            )
            sayAllSpeechWithoutPauses.speak = _patchedSayAllSpeak
        currentSwp = getattr(sayAllSpeechWithoutPauses, "speakWithoutPauses", None)
        if currentSwp is not None and (
            _patchedSayAllSpeakWithoutPauses is None
            or not _callable_contains_target(currentSwp, _patchedSayAllSpeakWithoutPauses)
        ):
            _originalSayAllSpeakWithoutPauses = currentSwp
            _patchedSayAllSpeakWithoutPauses = make_speak_without_pauses_with_auto_profile(currentSwp)
            sayAllSpeechWithoutPauses.speakWithoutPauses = _patchedSayAllSpeakWithoutPauses

    _patchedSpeechSpeak = speak_with_auto_profile
    _patchedSpeechPackageSpeak = package_speak_with_auto_profile
    _patch_say_all_handler()
    _patchedSpeechProcessText = process_text_with_auto_voice_dictionary
    _patchedSpeechPackageProcessText = package_process_text_with_auto_voice_dictionary
    _patchedSpeechGetSpellingSpeech = get_spelling_speech_with_auto_profile
    _patchedSpeechPackageGetSpellingSpeech = package_get_spelling_speech_with_auto_profile
    _patchedSpeechGetSingleCharDescription = get_single_char_description_with_auto_profile
    _patchedSpeechPackageGetSingleCharDescription = package_get_single_char_description_with_auto_profile
    _patchedShortcutKeysShouldUseSpellingFunctionality = should_use_spelling_functionality_with_auto_profile
    _patchedLanguageHandlingShouldMakeLangChangeCommand = should_make_lang_change_command_with_auto_profile
    _patchedLanguageHandlingShouldSwitchVoice = should_switch_voice_with_auto_profile
    _patchedSpeechManagerShouldSwitchVoice = manager_should_switch_voice_with_auto_profile
    if originalSpeak is not None:
        speechModule.speak = speak_with_auto_profile
    if _originalSpeechPackageSpeak is not None:
        speech.speak = package_speak_with_auto_profile
    if sayAllModule is not None and _originalSayAllInitialize is not None:
        originalSayAllInitialize = _originalSayAllInitialize

        def initialize_say_all_with_auto_profile(*args: Any, **kwargs: Any) -> Any:
            result = _call_compat(originalSayAllInitialize, *args, **kwargs)
            if patchActive[0]:
                _patch_say_all_handler()
            return result

        _wrap_nvda_callable(initialize_say_all_with_auto_profile, originalSayAllInitialize)
        _patchedSayAllInitialize = initialize_say_all_with_auto_profile
        sayAllModule.initialize = initialize_say_all_with_auto_profile
    speechModule.processText = process_text_with_auto_voice_dictionary
    if _originalSpeechPackageProcessText is not None:
        speech.processText = package_process_text_with_auto_voice_dictionary
    speechModule.getSpellingSpeech = get_spelling_speech_with_auto_profile
    if _originalSpeechPackageGetSpellingSpeech is not None:
        speech.getSpellingSpeech = package_get_spelling_speech_with_auto_profile
    if originalGetSingleCharDescription is not None:
        speechModule.getSingleCharDescription = get_single_char_description_with_auto_profile
    if _originalSpeechPackageGetSingleCharDescription is not None:
        speech.getSingleCharDescription = package_get_single_char_description_with_auto_profile
    if originalShouldUseSpellingFunctionality is not None:
        shortcutKeysModule.shouldUseSpellingFunctionality = should_use_spelling_functionality_with_auto_profile
    if languageHandlingModule is not None:
        if originalShouldMakeLangChangeCommand is not None:
            languageHandlingModule.shouldMakeLangChangeCommand = should_make_lang_change_command_with_auto_profile
        if originalShouldSwitchVoice is not None:
            languageHandlingModule.shouldSwitchVoice = should_switch_voice_with_auto_profile
    if speechManagerModule is not None and originalManagerShouldSwitchVoice is not None:
        speechManagerModule.shouldSwitchVoice = manager_should_switch_voice_with_auto_profile


def _unpatch_auto_language_voice_dictionary() -> None:
    global _originalSpeechSpeak, _originalSpeechPackageSpeak, _originalSayAllSpeak
    global _originalSayAllSpeakWithoutPauses, _originalSayAllInitialize
    global _originalSpeechProcessText, _originalSpeechPackageProcessText
    global _originalSpeechGetSpellingSpeech, _originalSpeechPackageGetSpellingSpeech
    global _originalSpeechGetSingleCharDescription, _originalSpeechPackageGetSingleCharDescription
    global _originalShortcutKeysShouldUseSpellingFunctionality
    global _originalLanguageHandlingShouldMakeLangChangeCommand
    global _originalLanguageHandlingShouldSwitchVoice
    global _originalSpeechManagerShouldSwitchVoice
    global _patchedSpeechSpeak, _patchedSpeechPackageSpeak, _patchedSayAllSpeak
    global _patchedSayAllSpeakWithoutPauses, _patchedSayAllInitialize
    global _patchedSpeechProcessText, _patchedSpeechPackageProcessText
    global _patchedSpeechGetSpellingSpeech, _patchedSpeechPackageGetSpellingSpeech
    global _patchedSpeechGetSingleCharDescription, _patchedSpeechPackageGetSingleCharDescription
    global _patchedShortcutKeysShouldUseSpellingFunctionality
    global _patchedLanguageHandlingShouldMakeLangChangeCommand
    global _patchedLanguageHandlingShouldSwitchVoice
    global _patchedSpeechManagerShouldSwitchVoice
    global _autoLanguagePatchActive
    if _originalSpeechProcessText is None:
        return
    if _autoLanguagePatchActive is not None:
        _autoLanguagePatchActive[0] = False
        _autoLanguagePatchActive = None
    _restore_patched_attr(speechModule, "speak", _patchedSpeechSpeak, _originalSpeechSpeak)
    _restore_patched_attr(speech, "speak", _patchedSpeechPackageSpeak, _originalSpeechPackageSpeak)
    sayAllSpeechWithoutPauses = (
        getattr(getattr(sayAllModule, "SayAllHandler", None), "speechWithoutPausesInstance", None)
        if sayAllModule is not None
        else None
    )
    _restore_patched_attr(sayAllSpeechWithoutPauses, "speak", _patchedSayAllSpeak, _originalSayAllSpeak)
    _restore_patched_attr(
        sayAllSpeechWithoutPauses,
        "speakWithoutPauses",
        _patchedSayAllSpeakWithoutPauses,
        _originalSayAllSpeakWithoutPauses,
    )
    _restore_patched_attr(sayAllModule, "initialize", _patchedSayAllInitialize, _originalSayAllInitialize)
    _restore_patched_attr(speechModule, "processText", _patchedSpeechProcessText, _originalSpeechProcessText)
    _restore_patched_attr(
        speech,
        "processText",
        _patchedSpeechPackageProcessText,
        _originalSpeechPackageProcessText,
    )
    _restore_patched_attr(
        speechModule, "getSpellingSpeech", _patchedSpeechGetSpellingSpeech, _originalSpeechGetSpellingSpeech
    )
    _restore_patched_attr(
        speech,
        "getSpellingSpeech",
        _patchedSpeechPackageGetSpellingSpeech,
        _originalSpeechPackageGetSpellingSpeech,
    )
    _restore_patched_attr(
        speechModule,
        "getSingleCharDescription",
        _patchedSpeechGetSingleCharDescription,
        _originalSpeechGetSingleCharDescription,
    )
    _restore_patched_attr(
        speech,
        "getSingleCharDescription",
        _patchedSpeechPackageGetSingleCharDescription,
        _originalSpeechPackageGetSingleCharDescription,
    )
    _restore_patched_attr(
        shortcutKeysModule,
        "shouldUseSpellingFunctionality",
        _patchedShortcutKeysShouldUseSpellingFunctionality,
        _originalShortcutKeysShouldUseSpellingFunctionality,
    )
    _restore_patched_attr(
        languageHandlingModule,
        "shouldMakeLangChangeCommand",
        _patchedLanguageHandlingShouldMakeLangChangeCommand,
        _originalLanguageHandlingShouldMakeLangChangeCommand,
    )
    _restore_patched_attr(
        languageHandlingModule,
        "shouldSwitchVoice",
        _patchedLanguageHandlingShouldSwitchVoice,
        _originalLanguageHandlingShouldSwitchVoice,
    )
    _restore_patched_attr(
        speechManagerModule,
        "shouldSwitchVoice",
        _patchedSpeechManagerShouldSwitchVoice,
        _originalSpeechManagerShouldSwitchVoice,
    )
    _originalSpeechSpeak = None
    _originalSpeechPackageSpeak = None
    _originalSayAllSpeak = None
    _originalSayAllSpeakWithoutPauses = None
    _originalSayAllInitialize = None
    _originalSpeechProcessText = None
    _originalSpeechPackageProcessText = None
    _originalSpeechGetSpellingSpeech = None
    _originalSpeechPackageGetSpellingSpeech = None
    _originalSpeechGetSingleCharDescription = None
    _originalSpeechPackageGetSingleCharDescription = None
    _originalShortcutKeysShouldUseSpellingFunctionality = None
    _originalLanguageHandlingShouldMakeLangChangeCommand = None
    _originalLanguageHandlingShouldSwitchVoice = None
    _originalSpeechManagerShouldSwitchVoice = None
    _patchedSpeechSpeak = None
    _patchedSpeechPackageSpeak = None
    _patchedSayAllSpeak = None
    _patchedSayAllSpeakWithoutPauses = None
    _patchedSayAllInitialize = None
    _patchedSpeechProcessText = None
    _patchedSpeechPackageProcessText = None
    _patchedSpeechGetSpellingSpeech = None
    _patchedSpeechPackageGetSpellingSpeech = None
    _patchedSpeechGetSingleCharDescription = None
    _patchedSpeechPackageGetSingleCharDescription = None
    _patchedShortcutKeysShouldUseSpellingFunctionality = None
    _patchedLanguageHandlingShouldMakeLangChangeCommand = None
    _patchedLanguageHandlingShouldSwitchVoice = None
    _patchedSpeechManagerShouldSwitchVoice = None


def _close_voice_manager() -> None:
    global _dialog
    if _dialog is None:
        return
    try:
        prepare = getattr(_dialog, "prepare_for_shutdown", None)
        if callable(prepare):
            prepare()
        if window_is_alive(_dialog):
            _dialog.Destroy()
    except RuntimeError:
        pass
    finally:
        _dialog = None


def _open_google_tts_settings() -> None:
    if is_secure_mode():
        return
    mainFrame = getattr(gui, "mainFrame", None)
    settingsDialogCls = getattr(getattr(gui, "settingsDialogs", None), "NVDASettingsDialog", None)
    if (
        mainFrame is not None
        and callable(getattr(mainFrame, "popupSettingsDialog", None))
        and settingsDialogCls is not None
    ):
        mainFrame.popupSettingsDialog(settingsDialogCls, GoogleTtsSettingsPanel)


def _refresh_standby_runtime(reason: str) -> None:
    try:
        if getattr(synthDriverHandler.getSynth(), "name", "") == SYNTH_NAME:
            standby.note_synth_active()
        standby.refresh_async(reason)
    except Exception:
        log.debugWarning("Could not refresh Google TTS standby browser runtime.", exc_info=True)


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    scriptCategory = _("Google TTS For NVDA")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        _call_compat(super().__init__, *args, **kwargs)
        ensure_config_spec()
        self.voiceManagerMenuItem: wx.MenuItem | None = None
        self._startupUpdateCheckRegistered = False
        if not is_secure_mode():
            standby.initialize()
            try:
                if getattr(synthDriverHandler.getSynth(), "name", "") == SYNTH_NAME:
                    standby.note_synth_active()
            except Exception:
                pass
            _patch_synth_selection()
            _patch_read_only_text_setting()
            _patch_voice_dictionary_dialog()
            _patch_google_tts_voice_dictionary_loading()
            _patch_auto_language_voice_dictionary()
            _register_auto_language_speech_filter()
            try:
                updater.cleanup_update_files()
            except Exception:
                log.debugWarning("Could not clean temporary Google TTS For NVDA update files.", exc_info=True)
            try:
                import core

                core.postNvdaStartup.register(self._on_post_nvda_startup)
                self._startupUpdateCheckRegistered = True
            except Exception:
                log.debugWarning("Could not register Google TTS For NVDA automatic update check.", exc_info=True)
            try:
                app = wx.GetApp()
                isMainLoopRunning = getattr(app, "IsMainLoopRunning", None)
                if callable(isMainLoopRunning) and isMainLoopRunning():
                    _refresh_standby_runtime("global plugin reload")
            except Exception:
                log.debugWarning("Could not refresh Google TTS standby runtime on plugin reload.", exc_info=True)
            settingsDialogCls = getattr(getattr(gui, "settingsDialogs", None), "NVDASettingsDialog", None)
            categoryClasses = getattr(settingsDialogCls, "categoryClasses", None)
            if isinstance(categoryClasses, list) and GoogleTtsSettingsPanel not in categoryClasses:
                categoryClasses.append(GoogleTtsSettingsPanel)
            mainFrame = getattr(gui, "mainFrame", None)
            sysTrayIcon = getattr(mainFrame, "sysTrayIcon", None) if mainFrame is not None else None
            toolsMenu = getattr(sysTrayIcon, "toolsMenu", None) if sysTrayIcon is not None else None
            if sysTrayIcon is not None and toolsMenu is not None:
                with contextlib.suppress(RuntimeError, AttributeError, TypeError):
                    self.voiceManagerMenuItem = toolsMenu.Append(
                        wx.ID_ANY,
                        _("Google TTS Voice Manager..."),
                        _("Download or remove Google TTS For NVDA voice packages"),
                    )
                    if self.voiceManagerMenuItem is not None:
                        sysTrayIcon.Bind(wx.EVT_MENU, self.on_open_voice_manager, self.voiceManagerMenuItem)

    def _on_post_nvda_startup(self, *args: Any, **kwargs: Any) -> None:
        try:
            updateGui.start_automatic_update_check()
        except Exception:
            log.debugWarning("Could not start Google TTS For NVDA automatic update check.", exc_info=True)
        _refresh_standby_runtime("NVDA startup")

    def terminate(self, *args: Any, **kwargs: Any) -> None:
        _close_voice_manager()
        with contextlib.suppress(Exception):
            settingsModule.cancel_pending_runtime_change()
        try:
            standby.terminate()
        except Exception:
            log.debugWarning("Could not terminate Google TTS standby browser runtime.", exc_info=True)
        if self._startupUpdateCheckRegistered:
            try:
                import core

                core.postNvdaStartup.unregister(self._on_post_nvda_startup)
            except Exception:
                log.debugWarning("Could not unregister Google TTS For NVDA automatic update check.", exc_info=True)
            self._startupUpdateCheckRegistered = False
        settingsDialogCls = getattr(getattr(gui, "settingsDialogs", None), "NVDASettingsDialog", None)
        categoryClasses = getattr(settingsDialogCls, "categoryClasses", None)
        if isinstance(categoryClasses, list):
            with contextlib.suppress(ValueError):
                categoryClasses.remove(GoogleTtsSettingsPanel)
        if self.voiceManagerMenuItem is not None:
            mainFrame = getattr(gui, "mainFrame", None)
            sysTrayIcon = getattr(mainFrame, "sysTrayIcon", None) if mainFrame is not None else None
            toolsMenu = getattr(sysTrayIcon, "toolsMenu", None) if sysTrayIcon is not None else None
            menuItemId: Any = None
            with contextlib.suppress(RuntimeError, AttributeError, TypeError):
                getId = getattr(self.voiceManagerMenuItem, "GetId", None)
                menuItemId = getId() if callable(getId) else getattr(self.voiceManagerMenuItem, "Id", None)
            if sysTrayIcon is not None:
                with contextlib.suppress(RuntimeError, AttributeError, TypeError):
                    sysTrayIcon.Unbind(wx.EVT_MENU, source=self.voiceManagerMenuItem)
            if menuItemId is not None and toolsMenu is not None:
                with contextlib.suppress(RuntimeError, AttributeError, TypeError):
                    findItem = getattr(toolsMenu, "FindItemById", None)
                    if not callable(findItem) or findItem(menuItemId) is not None:
                        destroyItem = getattr(toolsMenu, "DestroyItem", None)
                        if callable(destroyItem):
                            destroyItem(self.voiceManagerMenuItem)
                        else:
                            toolsMenu.Remove(menuItemId)
            self.voiceManagerMenuItem = None
        _unpatch_synth_selection()
        _unpatch_read_only_text_setting()
        _unpatch_voice_dictionary_dialog()
        _unpatch_google_tts_voice_dictionary_loading()
        _unregister_auto_language_speech_filter()
        _unpatch_auto_language_voice_dictionary()
        _call_compat(super().terminate, *args, **kwargs)

    def on_open_voice_manager(self, evt: Any = None, *args: Any, **kwargs: Any) -> None:
        _open_voice_manager()

    def script_openVoiceManager(self, gesture: Any = None, *args: Any, **kwargs: Any) -> None:
        _open_voice_manager()

    script_openVoiceManager.__doc__ = _("Opens the Google TTS Voice Manager.")

    def script_openSettings(self, gesture: Any = None, *args: Any, **kwargs: Any) -> None:
        _open_google_tts_settings()

    script_openSettings.__doc__ = _("Opens the Google TTS For NVDA settings.")

    __gestures = {
        "kb:NVDA+control+shift+g": "openVoiceManager",
    }
