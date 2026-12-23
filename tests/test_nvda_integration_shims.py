"""Execution tests for real synthDrivers and globalPlugins NVDA integration hooks.

Loads the real addon modules inside an isolated stub-NVDA environment (restoring
sys.modules, sys.path, and builtins._ immediately after import) so runtime behavior
across speech streaming, WavePlayer recovery, fatal fallback, voice dictionaries,
auto-language hooks, SayAll, dialogs, compat shims, and updater integration is
verified directly on production code.
"""

from __future__ import annotations

import builtins
import contextlib
import gc
import importlib.util
import inspect
import logging
import sys
import tempfile
import threading
import time
import unittest
import weakref
from collections import OrderedDict, deque
from collections.abc import Iterator
from enum import Enum, IntEnum
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest import mock

from tests.test_support import ROOT, FailingThread, FakeConf, SyncThread, is_lock_free_from_other_thread

ADDON_ROOT = ROOT / "googleTtsForNvda"


class _NvdaStrictLogger:
    """Logger test double enforcing NVDA's Logger.exception(msg, exc_info=...) signature."""

    def __init__(self) -> None:
        self.exceptions: list[str] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.debugWarnings: list[str] = []
        self.infos: list[str] = []

    def debug(self, *args: Any, **kwargs: Any) -> None:
        pass

    def debugWarning(self, msg: str = "", *args: Any, **kwargs: Any) -> None:
        self.debugWarnings.append(msg % args if args else msg)

    def info(self, msg: str = "", *args: Any, **kwargs: Any) -> None:
        self.infos.append(msg % args if args else msg)

    def warning(self, msg: str = "", *args: Any, **kwargs: Any) -> None:
        self.warnings.append(msg % args if args else msg)

    def error(self, msg: str = "", *args: Any, **kwargs: Any) -> None:
        self.errors.append(msg % args if args else msg)

    def exception(self, msg: str = "", exc_info: Any = True, **kwargs: Any) -> None:
        if not isinstance(exc_info, (bool, tuple, BaseException)):
            raise TypeError(f"Invalid NVDA Logger.exception exc_info: {exc_info!r}")
        self.exceptions.append(msg)


class _FakeDialogType(Enum):
    STANDARD = 1
    WARNING = 2
    ERROR = 3


class _FakeReturnCode(IntEnum):
    OK = 5100
    CANCEL = 5101
    YES = 5103
    NO = 5104
    HELP = 5009


class _FakeMessageButton:
    def __init__(self, label: str, defaultFocus: bool = False) -> None:
        self.label = label
        self.name = label
        self.defaultFocus = defaultFocus

    def _replace(self, *, defaultFocus: bool = False) -> _FakeMessageButton:
        return _FakeMessageButton(self.label, defaultFocus=defaultFocus)


def _make_default_message_buttons(*, yesDefault: bool = False, okDefault: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        OK=_FakeMessageButton("OK", defaultFocus=okDefault),
        YES=_FakeMessageButton("YES", defaultFocus=yesDefault),
        NO=_FakeMessageButton("NO", defaultFocus=False),
        CANCEL=_FakeMessageButton("CANCEL", defaultFocus=False),
        HELP=_FakeMessageButton("HELP", defaultFocus=False),
    )


class _StubConfigProfileTriggerCommand:
    pass


class _StubBaseCallbackCommand:
    pass


class _FakeHandlerRegistrar:
    def __init__(self, *, weak: bool = False) -> None:
        self._weak = weak
        self._handlers: list[Any] = []

    def register(self, handler: Any) -> None:
        if inspect.isfunction(handler):
            sig = inspect.signature(handler)
            if sig.parameters and list(sig.parameters)[0] == "self":
                raise TypeError("Registering unbound instance methods not supported.")
        self._handlers.append(weakref.ref(handler) if self._weak else handler)

    def unregister(self, handler: Any) -> None:
        if self._weak:
            self._handlers = [ref for ref in self._handlers if ref() is not None and ref() is not handler]
        else:
            with contextlib.suppress(ValueError):
                self._handlers.remove(handler)

    def fire(self) -> None:
        for item in list(self._handlers):
            handler = item() if self._weak else item
            if handler is not None:
                handler(futureEventArg="ready")


def _make_stub_nvda_modules() -> dict[str, ModuleType]:
    class _StubWxBase:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    class _FakeExtensionPoint:
        def __init__(self) -> None:
            self._handlers: list[Any] = []

        def register(self, fn: Any) -> None:
            self._handlers.append(fn)

        def unregister(self, fn: Any) -> None:
            with contextlib.suppress(ValueError):
                self._handlers.remove(fn)

        def moveToEnd(self, fn: Any, last: bool = False) -> bool:
            return True

        def notify(self, *args: Any, **kwargs: Any) -> None:
            for handler in list(self._handlers):
                handler(*args, **kwargs)

    class _FakeSpeechCommand:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.args = args
            self.kwargs = kwargs

    class _SynthParamCommand(_FakeSpeechCommand):
        isDefault = False

    class _BreakCommand(_FakeSpeechCommand):
        def __init__(self, time: int = 0) -> None:
            super().__init__(time=time)
            self.time = time

    class _IndexCommand(_FakeSpeechCommand):
        def __init__(self, index: Any = None) -> None:
            super().__init__(index=index)
            self.index = index

    class _LangChangeCommand(_SynthParamCommand):
        def __init__(self, lang: str | None = None) -> None:
            super().__init__(lang)
            self.lang = lang
            self.isDefault = not lang

    class _PhonemeCommand(_FakeSpeechCommand):
        def __init__(self, ipa: str = "", text: str | None = None) -> None:
            super().__init__(ipa, text=text)
            self.ipa = ipa
            self.text = text

    class _ProsodyCommand(_SynthParamCommand):
        def __init__(self, offset: int = 0, multiplier: float = 1) -> None:
            super().__init__(offset=offset, multiplier=multiplier)
            self.offset = offset
            self.multiplier = multiplier
            self.isDefault = offset == 0 and multiplier == 1

    class _RateCommand(_ProsodyCommand):
        pass

    class _PitchCommand(_ProsodyCommand):
        pass

    class _VolumeCommand(_ProsodyCommand):
        pass

    class _CharacterModeCommand(_SynthParamCommand):
        def __init__(self, state: bool = False) -> None:
            super().__init__(state=state)
            self.state = bool(state)
            self.isDefault = not self.state

    class _EndUtteranceCommand(_FakeSpeechCommand):
        pass

    class _SuppressUnicodeNormalizationCommand(_FakeSpeechCommand):
        def __init__(self, state: bool = False) -> None:
            super().__init__(state=state)
            self.state = bool(state)

    class _DriverSetting:
        def __init__(
            self,
            id: str = "",
            displayNameWithAccelerator: str = "",
            availableInSettingsRing: bool = False,
            defaultVal: Any = None,
            useConfig: bool = True,
            **kwargs: Any,
        ) -> None:
            self.id = id
            self.displayNameWithAccelerator = displayNameWithAccelerator
            self.availableInSettingsRing = availableInSettingsRing
            self.defaultVal = defaultVal
            self.useConfig = useConfig

    class _BooleanDriverSetting(_DriverSetting):
        pass

    class _NumericDriverSetting(_DriverSetting):
        pass

    class _StringParameterInfo:
        def __init__(self, id: str, displayName: str) -> None:
            self.id = id
            self.displayName = displayName

    class _VoiceInfo(_StringParameterInfo):
        def __init__(self, id: str, displayName: str, language: str | None = None) -> None:
            super().__init__(id, displayName)
            self.language = language

    class _SynthDriver:
        name = "googleTtsForNvda"

        VoiceSetting = classmethod(lambda cls: _DriverSetting("voice", "&Voice", availableInSettingsRing=True))
        VariantSetting = classmethod(lambda cls: _DriverSetting("variant", "V&ariant", availableInSettingsRing=True))
        RateSetting = classmethod(
            lambda cls: _NumericDriverSetting("rate", "&Rate", availableInSettingsRing=True, defaultVal=50)
        )
        RateBoostSetting = classmethod(
            lambda cls: _BooleanDriverSetting(
                "rateBoost", "Rate &boost", availableInSettingsRing=True, defaultVal=False
            )
        )
        PitchSetting = classmethod(
            lambda cls: _NumericDriverSetting("pitch", "&Pitch", availableInSettingsRing=True, defaultVal=50)
        )
        VolumeSetting = classmethod(
            lambda cls: _NumericDriverSetting("volume", "V&olume", availableInSettingsRing=True, defaultVal=100)
        )

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        @property
        def availableVoices(self) -> Any:
            getter = getattr(self, "_getAvailableVoices", None)
            if callable(getter):
                return getter()
            return getattr(self, "_availableVoices", {})

        @property
        def availableLanguages(self) -> Any:
            getter = getattr(self, "_get_availableLanguages", None)
            if callable(getter):
                return getter()
            return getattr(self, "_availableLanguages", set())

        @property
        def voice(self) -> str:
            return str(self._get_voice())  # type: ignore[attr-defined]

        @voice.setter
        def voice(self, value: str) -> None:
            self._set_voice(value)  # type: ignore[attr-defined]

        @property
        def variant(self) -> str:
            return str(self._get_variant())  # type: ignore[attr-defined]

        @variant.setter
        def variant(self, value: str) -> None:
            self._set_variant(value)  # type: ignore[attr-defined]

        @property
        def language(self) -> str:
            return str(self._get_language())  # type: ignore[attr-defined]

        @property
        def rate(self) -> int:
            return int(self._get_rate())  # type: ignore[attr-defined]

        @rate.setter
        def rate(self, value: int) -> None:
            self._set_rate(value)  # type: ignore[attr-defined]

        @property
        def rateBoost(self) -> bool:
            return bool(self._get_rateBoost())  # type: ignore[attr-defined]

        @rateBoost.setter
        def rateBoost(self, value: bool) -> None:
            self._set_rateBoost(value)  # type: ignore[attr-defined]

        @property
        def pitch(self) -> int:
            return int(self._get_pitch())  # type: ignore[attr-defined]

        @pitch.setter
        def pitch(self, value: int) -> None:
            self._set_pitch(value)  # type: ignore[attr-defined]

        @property
        def volume(self) -> int:
            return int(self._get_volume())  # type: ignore[attr-defined]

        @volume.setter
        def volume(self, value: int) -> None:
            self._set_volume(value)  # type: ignore[attr-defined]

        @property
        def pauseMode(self) -> str:
            return str(self._get_pauseMode())  # type: ignore[attr-defined]

        @pauseMode.setter
        def pauseMode(self, value: str) -> None:
            self._set_pauseMode(value)  # type: ignore[attr-defined]

        @property
        def notice(self) -> str:
            return str(self._get_notice())  # type: ignore[attr-defined]

        @notice.setter
        def notice(self, value: str) -> None:
            self._set_notice(value)  # type: ignore[attr-defined]

        def isSupported(self, settingID: str) -> bool:
            supportedSettings = getattr(self, "supportedSettings", None)
            if supportedSettings is not None:
                return any(getattr(s, "id", None) == settingID for s in supportedSettings)
            return settingID in {"voice", "variant", "rate", "rateBoost", "pitch", "volume", "pauseMode"}

        def loadSettings(self, onlyChanged: bool = False) -> None:
            pass

        def terminate(self) -> None:
            pass

    class _GlobalPlugin:
        def __init__(self) -> None:
            pass

        def terminate(self) -> None:
            pass

    class _AutoSettingsMixin:
        def _getSettingMaker(self, setting: Any, *args: Any, **kwargs: Any) -> Any:
            return lambda *a, **k: None

        def _updateValueForControl(self, setting: Any, settingsStorage: Any = None, *args: Any, **kwargs: Any) -> None:
            pass

        def onDiscard(self, *args: Any, **kwargs: Any) -> None:
            getSettings = getattr(self, "getSettings", None)
            if callable(getSettings):
                settingsInst = getSettings()
                loadSettings = getattr(settingsInst, "loadSettings", None)
                if callable(loadSettings):
                    loadSettings()

        def refreshGui(self, *args: Any, **kwargs: Any) -> None:
            pass

    class _VoiceSettingsPanel(_AutoSettingsMixin):
        def makeSettings(self, settingsSizer: Any, *args: Any, **kwargs: Any) -> None:
            pass

    class _VoiceDictionaryDialog:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    class _SettingsPanel(_StubWxBase):
        title = ""

        def makeSettings(self, settingsSizer: Any) -> None:
            pass

    class _NVDASettingsDialog:
        categoryClasses: list[Any] = []

    class _WavePlayer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    addonHandlerMod = ModuleType("addonHandler")
    addonHandlerMod.initTranslation = lambda: builtins.__dict__.setdefault("_", lambda s: s)  # type: ignore[attr-defined]

    configMod = ModuleType("config")
    configMod.conf = FakeConf()  # type: ignore[attr-defined]
    configMod.isInstalledCopy = lambda: False  # type: ignore[attr-defined]

    globalPluginHandlerMod = ModuleType("globalPluginHandler")
    globalPluginHandlerMod.GlobalPlugin = _GlobalPlugin  # type: ignore[attr-defined]

    globalVarsMod = ModuleType("globalVars")
    globalVarsMod.appArgs = SimpleNamespace(secure=False, configPath=None)  # type: ignore[attr-defined]
    globalVarsMod.appDir = str(ADDON_ROOT)  # type: ignore[attr-defined]

    languageHandlerMod = ModuleType("languageHandler")
    languageHandlerMod.getLanguage = lambda: "en"  # type: ignore[attr-defined]
    languageHandlerMod.normalizeLanguage = lambda lang: str(lang or "").replace("-", "_")  # type: ignore[attr-defined]
    languageHandlerMod.getLanguageDescription = lambda lang: str(lang or "")  # type: ignore[attr-defined]

    logHandlerMod = ModuleType("logHandler")
    logger = logging.getLogger("nvda-shim-test")
    if not any(isinstance(handler, logging.NullHandler) for handler in logger.handlers):
        logger.addHandler(logging.NullHandler())
    logger.propagate = False
    logHandlerMod.log = logger  # type: ignore[attr-defined]

    nvwaveMod = ModuleType("nvwave")
    nvwaveMod.WavePlayer = _WavePlayer  # type: ignore[attr-defined]
    nvwaveMod.AudioPurpose = SimpleNamespace(SPEECH="speech")  # type: ignore[attr-defined]
    nvwaveMod.isInError = lambda: False  # type: ignore[attr-defined]

    wxMod = ModuleType("wx")
    for name in (
        "Panel",
        "Dialog",
        "BoxSizer",
        "StaticBoxSizer",
        "TextCtrl",
        "CheckBox",
        "Choice",
        "Slider",
        "Button",
        "StaticText",
        "ListCtrl",
        "Notebook",
        "Timer",
        "Gauge",
    ):
        setattr(wxMod, name, type(name, (_StubWxBase,), {}))
    wxMod.ID_ANY = -1  # type: ignore[attr-defined]
    wxMod.NOT_FOUND = -1  # type: ignore[attr-defined]
    wxMod.ID_OK = 5100  # type: ignore[attr-defined]
    wxMod.ID_CANCEL = 5101  # type: ignore[attr-defined]
    wxMod.ID_YES = 5103  # type: ignore[attr-defined]
    wxMod.ID_NO = 5104  # type: ignore[attr-defined]
    wxMod.ID_HELP = 5009  # type: ignore[attr-defined]
    wxMod.OK = 4  # type: ignore[attr-defined]
    wxMod.CANCEL = 16  # type: ignore[attr-defined]
    wxMod.YES = 2  # type: ignore[attr-defined]
    wxMod.NO = 8  # type: ignore[attr-defined]
    wxMod.YES_NO = wxMod.YES | wxMod.NO  # type: ignore[attr-defined]
    wxMod.NO_DEFAULT = 128  # type: ignore[attr-defined]
    wxMod.CANCEL_DEFAULT = 0x00010000  # type: ignore[attr-defined]
    wxMod.HELP = 0x8000  # type: ignore[attr-defined]
    wxMod.ICON_NONE = 0  # type: ignore[attr-defined]
    wxMod.ICON_INFORMATION = 256  # type: ignore[attr-defined]
    wxMod.ICON_WARNING = 512  # type: ignore[attr-defined]
    wxMod.ICON_ERROR = 1024  # type: ignore[attr-defined]
    wxMod.ICON_QUESTION = 2048  # type: ignore[attr-defined]
    wxMod.EVT_CHOICE = "EVT_CHOICE"  # type: ignore[attr-defined]
    wxMod.EVT_BUTTON = "EVT_BUTTON"  # type: ignore[attr-defined]
    wxMod.EVT_CHECKBOX = "EVT_CHECKBOX"  # type: ignore[attr-defined]
    wxMod.EVT_CHAR_HOOK = "EVT_CHAR_HOOK"  # type: ignore[attr-defined]
    wxMod.EVT_WINDOW_DESTROY = "EVT_WINDOW_DESTROY"  # type: ignore[attr-defined]
    wxMod.EVT_SLIDER = "EVT_SLIDER"  # type: ignore[attr-defined]
    wxMod.EVT_CLOSE = "EVT_CLOSE"  # type: ignore[attr-defined]
    wxMod.EVT_MENU = "EVT_MENU"  # type: ignore[attr-defined]
    wxMod.EVT_KEY_DOWN = "EVT_KEY_DOWN"  # type: ignore[attr-defined]
    wxMod.EVT_SET_FOCUS = "EVT_SET_FOCUS"  # type: ignore[attr-defined]
    wxMod.WXK_PAGEUP = 366  # type: ignore[attr-defined]
    wxMod.WXK_PAGEDOWN = 367  # type: ignore[attr-defined]
    wxMod.SL_HORIZONTAL = 4  # type: ignore[attr-defined]
    wxMod.VERTICAL = 1  # type: ignore[attr-defined]
    wxMod.HORIZONTAL = 2  # type: ignore[attr-defined]
    wxMod.EXPAND = 4  # type: ignore[attr-defined]
    wxMod.ALL = 8  # type: ignore[attr-defined]
    wxMod.RIGHT = 4096  # type: ignore[attr-defined]
    wxMod.ALIGN_RIGHT = 8192  # type: ignore[attr-defined]
    wxMod.TE_READONLY = 16  # type: ignore[attr-defined]
    wxMod.TE_MULTILINE = 32  # type: ignore[attr-defined]
    wxMod.TE_DONTWRAP = 64  # type: ignore[attr-defined]
    wxMod.TE_PROCESS_ENTER = 128  # type: ignore[attr-defined]
    wxMod.BORDER_NONE = 256  # type: ignore[attr-defined]
    wxMod.TE_WORDWRAP = 512  # type: ignore[attr-defined]
    wxMod.GetApp = lambda: object()  # type: ignore[attr-defined]
    wxMod.GetTopLevelWindows = lambda: []  # type: ignore[attr-defined]
    wxMod.CallLater = lambda delay, fn, *args, **kwargs: None  # type: ignore[attr-defined]
    wxMod.CallAfter = lambda fn, *args, **kwargs: fn(*args, **kwargs)  # type: ignore[attr-defined]
    wxMod.IsMainThread = lambda: True  # type: ignore[attr-defined]

    guiMod = ModuleType("gui")
    guiHelperMod = ModuleType("gui.guiHelper")
    guiHelperMod.BORDER_FOR_DIALOGS = 10  # type: ignore[attr-defined]
    guiHelperMod.BoxSizerHelper = type("BoxSizerHelper", (), {})  # type: ignore[attr-defined]
    guiHelperMod.LabeledControlHelper = type("LabeledControlHelper", (), {})  # type: ignore[attr-defined]
    nvdaControlsMod = ModuleType("gui.nvdaControls")
    nvdaControlsMod.SelectOnFocusSpinCtrl = type("SelectOnFocusSpinCtrl", (), {})  # type: ignore[attr-defined]
    nvdaControlsMod.DPIScaledDialog = _StubWxBase  # type: ignore[attr-defined]
    settingsDialogsMod = ModuleType("gui.settingsDialogs")
    settingsDialogsMod.AutoSettingsMixin = _AutoSettingsMixin  # type: ignore[attr-defined]
    settingsDialogsMod.VoiceSettingsPanel = _VoiceSettingsPanel  # type: ignore[attr-defined]
    settingsDialogsMod.SettingsPanel = _SettingsPanel  # type: ignore[attr-defined]
    settingsDialogsMod.NVDASettingsDialog = _NVDASettingsDialog  # type: ignore[attr-defined]
    settingsDialogsMod.VoiceDictionaryDialog = _VoiceDictionaryDialog  # type: ignore[attr-defined]
    guiMod.guiHelper = guiHelperMod  # type: ignore[attr-defined]
    guiMod.nvdaControls = nvdaControlsMod  # type: ignore[attr-defined]
    guiMod.settingsDialogs = settingsDialogsMod  # type: ignore[attr-defined]
    guiMod.DPIScaledDialog = _StubWxBase  # type: ignore[attr-defined]
    guiMod.messageBox = lambda *a, **k: wxMod.CANCEL  # type: ignore[attr-defined]
    guiMod.mainFrame = SimpleNamespace(  # type: ignore[attr-defined]
        popupSettingsDialog=lambda *a, **k: None,
        prePopup=lambda *a, **k: None,
        postPopup=lambda *a, **k: None,
        sysTrayIcon=SimpleNamespace(
            toolsMenu=SimpleNamespace(Append=lambda *a, **k: None, Remove=lambda *a, **k: None),
            Bind=lambda *a, **k: None,
            Unbind=lambda *a, **k: None,
        ),
    )

    speechPkg = ModuleType("speech")
    speechPkg.__path__ = []  # type: ignore[attr-defined]
    speechExtensionsMod = ModuleType("speech.extensions")
    speechExtensionsMod.filter_speechSequence = _FakeExtensionPoint()  # type: ignore[attr-defined]
    speechShortcutKeysMod = ModuleType("speech.shortcutKeys")
    speechShortcutKeysMod.shouldUseSpellingFunctionality = lambda: False  # type: ignore[attr-defined]
    speechInnerMod = ModuleType("speech.speech")
    speechInnerMod.speak = lambda *a, **k: None  # type: ignore[attr-defined]
    speechInnerMod.processText = lambda *a, **k: ""  # type: ignore[attr-defined]
    speechInnerMod.getSpellingSpeech = lambda *a, **k: iter(())  # type: ignore[attr-defined]
    speechInnerMod.getSingleCharDescription = lambda *a, **k: iter(())  # type: ignore[attr-defined]
    speechCommandsMod = ModuleType("speech.commands")
    for cname, cls in (
        ("BreakCommand", _BreakCommand),
        ("CharacterModeCommand", _CharacterModeCommand),
        ("EndUtteranceCommand", _EndUtteranceCommand),
        ("IndexCommand", _IndexCommand),
        ("LangChangeCommand", _LangChangeCommand),
        ("PhonemeCommand", _PhonemeCommand),
        ("PitchCommand", _PitchCommand),
        ("RateCommand", _RateCommand),
        ("SpeechCommand", _FakeSpeechCommand),
        ("SuppressUnicodeNormalizationCommand", _SuppressUnicodeNormalizationCommand),
        ("SynthParamCommand", _SynthParamCommand),
        ("VolumeCommand", _VolumeCommand),
    ):
        setattr(speechCommandsMod, cname, cls)
    speechSayAllMod = ModuleType("speech.sayAll")
    speechSayAllMod.SayAllHandler = SimpleNamespace(speechWithoutPausesInstance=SimpleNamespace())  # type: ignore[attr-defined]
    speechLangHandlingMod = ModuleType("speech.languageHandling")
    speechLangHandlingMod.shouldMakeLangChangeCommand = lambda: True  # type: ignore[attr-defined]
    speechLangHandlingMod.shouldSwitchVoice = lambda *a, **k: False  # type: ignore[attr-defined]
    speechManagerMod = ModuleType("speech.manager")
    speechManagerMod.shouldSwitchVoice = lambda *a, **k: False  # type: ignore[attr-defined]
    speechPkg.extensions = speechExtensionsMod  # type: ignore[attr-defined]
    speechPkg.shortcutKeys = speechShortcutKeysMod  # type: ignore[attr-defined]
    speechPkg.speech = speechInnerMod  # type: ignore[attr-defined]
    speechPkg.speak = speechInnerMod.speak  # type: ignore[attr-defined]
    speechPkg.processText = speechInnerMod.processText  # type: ignore[attr-defined]
    speechPkg.getSpellingSpeech = speechInnerMod.getSpellingSpeech  # type: ignore[attr-defined]
    speechPkg.getSingleCharDescription = speechInnerMod.getSingleCharDescription  # type: ignore[attr-defined]
    speechPkg.commands = speechCommandsMod  # type: ignore[attr-defined]
    speechPkg.sayAll = speechSayAllMod  # type: ignore[attr-defined]
    speechPkg.languageHandling = speechLangHandlingMod  # type: ignore[attr-defined]
    speechPkg.manager = speechManagerMod  # type: ignore[attr-defined]

    speechDictHandlerMod = ModuleType("speechDictHandler")
    speechDictDefsMod = ModuleType("speechDictHandler.definitions")
    speechDictHandlerMod.definitions = speechDictDefsMod  # type: ignore[attr-defined]
    speechDictHandlerMod.loadVoiceDict = lambda synth: None  # type: ignore[attr-defined]
    speechDictHandlerMod.dictionaries = {}  # type: ignore[attr-defined]
    speechDictDefsMod.loadVoiceDict = speechDictHandlerMod.loadVoiceDict  # type: ignore[attr-defined]

    synthDriverHandlerMod = ModuleType("synthDriverHandler")
    synthDriverHandlerMod.SynthDriver = _SynthDriver  # type: ignore[attr-defined]
    synthDriverHandlerMod.VoiceInfo = _VoiceInfo  # type: ignore[attr-defined]
    synthDriverHandlerMod.synthIndexReached = _FakeExtensionPoint()  # type: ignore[attr-defined]
    synthDriverHandlerMod.synthDoneSpeaking = _FakeExtensionPoint()  # type: ignore[attr-defined]
    synthDriverHandlerMod.getSynth = lambda: None  # type: ignore[attr-defined]
    synthDriverHandlerMod.setSynth = lambda *a, **k: True  # type: ignore[attr-defined]
    synthDriverHandlerMod.findAndSetNextSynth = lambda *a, **k: True  # type: ignore[attr-defined]
    synthDriverHandlerMod.isDebugForSynthDriver = lambda: bool(  # type: ignore[attr-defined]
        getattr(configMod.conf.get("debugLog", {}), "get", lambda *a: False)("synthDriver")
    )

    autoSettingsPkg = ModuleType("autoSettingsUtils")
    autoSettingsPkg.__path__ = []  # type: ignore[attr-defined]
    autoDriverSettingMod = ModuleType("autoSettingsUtils.driverSetting")
    autoDriverSettingMod.DriverSetting = _DriverSetting  # type: ignore[attr-defined]
    autoDriverSettingMod.BooleanDriverSetting = _BooleanDriverSetting  # type: ignore[attr-defined]
    autoDriverSettingMod.NumericDriverSetting = _NumericDriverSetting  # type: ignore[attr-defined]
    autoUtilsMod = ModuleType("autoSettingsUtils.utils")
    autoUtilsMod.StringParameterInfo = _StringParameterInfo  # type: ignore[attr-defined]
    autoSettingsPkg.driverSetting = autoDriverSettingMod  # type: ignore[attr-defined]
    autoSettingsPkg.utils = autoUtilsMod  # type: ignore[attr-defined]

    uiMod = ModuleType("ui")
    uiMod.message = lambda *a, **k: None  # type: ignore[attr-defined]

    return {
        "addonHandler": addonHandlerMod,
        "config": configMod,
        "globalPluginHandler": globalPluginHandlerMod,
        "globalVars": globalVarsMod,
        "languageHandler": languageHandlerMod,
        "logHandler": logHandlerMod,
        "nvwave": nvwaveMod,
        "wx": wxMod,
        "gui": guiMod,
        "gui.guiHelper": guiHelperMod,
        "gui.nvdaControls": nvdaControlsMod,
        "gui.settingsDialogs": settingsDialogsMod,
        "speech": speechPkg,
        "speech.extensions": speechExtensionsMod,
        "speech.shortcutKeys": speechShortcutKeysMod,
        "speech.speech": speechInnerMod,
        "speech.commands": speechCommandsMod,
        "speech.sayAll": speechSayAllMod,
        "speech.languageHandling": speechLangHandlingMod,
        "speech.manager": speechManagerMod,
        "speechDictHandler": speechDictHandlerMod,
        "speechDictHandler.definitions": speechDictDefsMod,
        "synthDriverHandler": synthDriverHandlerMod,
        "autoSettingsUtils": autoSettingsPkg,
        "autoSettingsUtils.driverSetting": autoDriverSettingMod,
        "autoSettingsUtils.utils": autoUtilsMod,
        "ui": uiMod,
    }


def _load_addon_nvda_modules() -> tuple[ModuleType, ModuleType, dict[str, ModuleType], dict[str, ModuleType]]:
    """Import real synthDrivers.googleTtsForNvda and globalPlugins.googleTtsForNvda under stubs."""
    stubs = _make_stub_nvda_modules()
    savedModules = dict(sys.modules)
    savedPath = list(sys.path)
    hadUnderscore = hasattr(builtins, "_")
    savedUnderscore = getattr(builtins, "_", None)

    try:
        sys.modules.update(stubs)
        addonStr = str(ADDON_ROOT)
        if addonStr not in sys.path:
            sys.path.insert(0, addonStr)

        for modName in list(sys.modules):
            if modName == "synthDrivers" or modName.startswith("synthDrivers."):
                sys.modules.pop(modName, None)
            if modName == "globalPlugins" or modName.startswith("globalPlugins."):
                sys.modules.pop(modName, None)

        def _load_pkg_init(pkgName: str, initPath: Path) -> ModuleType:
            spec = importlib.util.spec_from_file_location(
                pkgName,
                initPath,
                submodule_search_locations=[str(initPath.parent)],
            )
            if spec is None or spec.loader is None:
                raise ImportError(f"Cannot load {initPath}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[pkgName] = mod
            spec.loader.exec_module(mod)
            return mod

        synthPkgRoot = ModuleType("synthDrivers")
        synthPkgRoot.__path__ = [str(ADDON_ROOT / "synthDrivers")]  # type: ignore[attr-defined]
        sys.modules["synthDrivers"] = synthPkgRoot

        globalPkgRoot = ModuleType("globalPlugins")
        globalPkgRoot.__path__ = [str(ADDON_ROOT / "globalPlugins")]  # type: ignore[attr-defined]
        sys.modules["globalPlugins"] = globalPkgRoot

        synthMod = _load_pkg_init(
            "synthDrivers.googleTtsForNvda",
            ADDON_ROOT / "synthDrivers" / "googleTtsForNvda" / "__init__.py",
        )
        pluginMod = _load_pkg_init(
            "globalPlugins.googleTtsForNvda",
            ADDON_ROOT / "globalPlugins" / "googleTtsForNvda" / "__init__.py",
        )
        addonModules = {
            modName: mod
            for modName, mod in sys.modules.items()
            if modName == "synthDrivers"
            or modName.startswith("synthDrivers.")
            or modName == "globalPlugins"
            or modName.startswith("globalPlugins.")
        }
        return synthMod, pluginMod, stubs, addonModules
    finally:
        sys.modules.clear()
        sys.modules.update(savedModules)
        sys.path[:] = savedPath
        if hadUnderscore:
            builtins._ = savedUnderscore  # type: ignore[attr-defined]
        else:
            builtins.__dict__.pop("_", None)


class RealNvdaIntegrationShimTests(unittest.TestCase):
    """Verify real production functions in synthDrivers/__init__.py and globalPlugins/__init__.py."""

    synthMod: ModuleType
    pluginMod: ModuleType
    stubs: dict[str, ModuleType]
    _addonModules: dict[str, ModuleType]
    _sysModulesPatcher: Any
    _hadUnderscore: bool
    _savedUnderscore: Any

    @classmethod
    def setUpClass(cls) -> None:
        cls._hadUnderscore = hasattr(builtins, "_")
        cls._savedUnderscore = getattr(builtins, "_", None)
        cls.synthMod, cls.pluginMod, cls.stubs, cls._addonModules = _load_addon_nvda_modules()
        if not hasattr(builtins, "_"):
            builtins._ = lambda text: text  # type: ignore[attr-defined]

    def setUp(self) -> None:
        self._sysModulesPatcher = mock.patch.dict(sys.modules, self._addonModules)
        self._sysModulesPatcher.start()

    def tearDown(self) -> None:
        self._sysModulesPatcher.stop()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._hadUnderscore:
            builtins._ = cls._savedUnderscore  # type: ignore[attr-defined]
        else:
            builtins.__dict__.pop("_", None)

    @staticmethod
    def _default_speech_conf(plugin: Any, **extra_speech: Any) -> dict[str, Any]:
        return {
            **extra_speech,
            plugin.SYNTH_NAME: {
                "capPitchChange": 30,
                "sayCapForCapitals": False,
                "beepForCapitals": False,
                "useSpellingFunctionality": True,
            },
        }

    @staticmethod
    def _make_auto_synth(plugin: Any, *, profile: dict[str, Any] | None = None, **attrs: Any) -> Any:
        fields: dict[str, Any] = {
            "name": plugin.SYNTH_NAME,
            "voice": "en-US",
            "_auto_language_detection_enabled": lambda: True,
            "_auto_language_candidates": lambda: ["en-US"],
            "_auto_language_preferred": lambda candidates, fallback: "en-US",
            "_auto_language_candidate_for_language": lambda lang, candidates: "en-US",
            "_auto_language_profile_for_language": lambda lang: dict(profile or {}),
            "_language_root": lambda lang: str(lang or "").split("-", 1)[0].lower(),
            "_language_matches": lambda a, b: a == b,
        }
        fields.update(attrs)
        return SimpleNamespace(**fields)

    @staticmethod
    def _make_speaker(voice_id: str, name: str, language: str, package_id: str) -> Any:
        return SimpleNamespace(
            id=voice_id,
            speaker=voice_id.split(":", 1)[-1],
            name=name,
            language=language,
            packageId=package_id,
        )

    @staticmethod
    def _make_fake_player(**overrides: Any) -> Any:
        defaults: dict[str, Any] = {
            "feed": lambda _pcm: None,
            "sync": lambda: None,
            "idle": lambda: None,
            "pause": lambda _sw: None,
            "stop": lambda: None,
            "close": lambda: None,
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    @contextlib.contextmanager
    def _patched_conf(self, **sections: Any) -> Iterator[Any]:
        config = self.stubs["config"]
        snapshot = dict(config.conf)
        try:
            for key, value in sections.items():
                if value is None:
                    config.conf.pop(key, None)
                else:
                    config.conf[key] = value
            yield config.conf
        finally:
            config.conf.clear()
            config.conf.update(snapshot)

    def _make_stub_voice_manager(self) -> Any:
        vmMod = self.pluginMod.voiceManager
        vm = vmMod.VoiceManagerDialog.__new__(vmMod.VoiceManagerDialog)
        vm.isBusy = False
        vm._closing = False
        vm._lastProgressAnnouncement = 0
        vm.closeButton = SimpleNamespace(SetFocus=lambda: None)
        vm._refresh_buttons = lambda: None
        vm.set_status = lambda *a, **k: None
        return vm

    def _make_voice_package(
        self,
        pkg_id: str,
        *,
        file_id: str = "fr",
        url: str | None = None,
        sha: str = "0" * 64,
        compressed_size: int = 100,
        speakers: tuple[dict[str, str], ...] = (),
        dependent_voice_id: str | None = None,
    ) -> Any:
        return self.synthMod.catalog.VoicePackage(
            id=pkg_id,
            fileId=file_id,
            url=url or f"https://example.invalid/{file_id}.zvoice",
            sha256Checksum=sha,
            compressedSize=compressed_size,
            remote=True,
            speakers=speakers,
            dependentVoiceId=dependent_voice_id,
        )

    def _make_update_check_fixture(self, mode: Any, *, version: str = "1.1") -> tuple[Any, Any, Any]:
        guiMod = self.stubs["gui"]
        updaterMod = self.pluginMod.updater
        updateGuiMod = self.pluginMod.updateGui
        controller = updateGuiMod._UpdateCheckController(mode, guiMod.mainFrame)
        fakeUpdate = updaterMod.UpdateInfo(
            version=version,
            url="https://example.invalid/addon.nvda-addon",
            size=10,
            sha256="0" * 64,
            minimumNVDAVersion="2024.1",
            lastTestedNVDAVersion="2026.2",
            releaseNotes="",
        )
        checkResult = updaterMod.UpdateCheckResult(
            currentVersion="1.0",
            update=fakeUpdate,
            available=True,
            manifestPath=Path("fake-manifest.json"),
        )
        return controller, fakeUpdate, checkResult

    def _make_real_driver(
        self,
        *,
        speakersByLanguage: dict[str, list[Any]] | None = None,
        bridgeSpeak: Any = None,
        player: Any = None,
        pauseMode: str | None = None,
        rate: int = 50,
    ) -> Any:
        driver = self.synthMod.SynthDriver.__new__(self.synthMod.SynthDriver)
        if speakersByLanguage is None:
            speakersByLanguage = {
                "en-US": [self._make_speaker("en1", "English 1", "en-US", "pkg-en")],
                "vi-VN": [self._make_speaker("vi1", "Vietnamese 1", "vi-VN", "pkg-vi")],
            }
        allSpeakers = [sp for langSpeakers in speakersByLanguage.values() for sp in langSpeakers]
        driver._speakersByLanguage = speakersByLanguage

        def _speaker_for_voice(voiceId: str) -> Any:
            for speaker in allSpeakers:
                if speaker.id == voiceId:
                    return speaker
            raise KeyError(voiceId)

        def _package_for_voice(voiceId: str) -> Any:
            speaker = _speaker_for_voice(voiceId)
            return SimpleNamespace(id=speaker.packageId, dependentVoiceId=None)

        def _language_for_voice(voiceId: str) -> str:
            return str(_speaker_for_voice(voiceId).language)

        driver.catalog = SimpleNamespace(
            speakers=allSpeakers,
            speaker_for_voice=_speaker_for_voice,
            package_for_voice=_package_for_voice,
            language_for_voice=_language_for_voice,
        )
        driver._speakersByPackage = driver._build_speakers_by_package()
        driver._speakerVoiceInfos = driver._build_speaker_voice_infos()
        driver._variantsByLanguage = {}
        driver._availableVoices = driver._build_available_voices()
        driver._store_available_languages(set(speakersByLanguage))
        firstVoice = next(iter(driver._availableVoices), "")
        driver._SynthDriver__voice = firstVoice
        driver._availableVariants = driver._build_available_variants(firstVoice)
        driver._SynthDriver__variant = next(iter(driver._availableVariants), "")
        driver._rate = rate
        driver._rateBoost = False
        driver._pitch = 50
        driver._volume = 100
        driver._pauseMode = pauseMode if pauseMode is not None else self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN
        driver._isPaused = False
        driver._playerOutputDevice = "default"
        driver._player = player or self._make_fake_player()
        driver._bridge = SimpleNamespace(
            speak=bridgeSpeak or (lambda *a, **k: {"success": True, "done": True, "segmentEnds": 0}),
            preload_voice=lambda *a, **k: None,
            ensure_connection=lambda *a, **k: None,
            cancel_current=lambda: None,
            terminate=lambda: None,
            maybe_recycle_runtime=lambda **k: False,
            safe_for_standby_release=lambda: True,
        )
        driver._speechCondition = threading.Condition()
        driver._speechQueue = deque()
        driver._activeCancelEvent = None
        driver._shutdownEvent = threading.Event()
        driver._fallbackTriggered = False
        driver._consecutiveRuntimeErrors = 0
        driver._playerLock = threading.RLock()
        driver._playerFeedLock = threading.RLock()
        driver._cacheLock = threading.RLock()
        driver._shortAudioCache = OrderedDict()
        driver._shortAudioTimepointsCache = OrderedDict()
        driver._shortAudioCacheBytes = 0
        driver._shortAudioCacheHits = 0
        driver._shortAudioCacheMisses = 0
        driver._shortAudioCacheEvictions = 0
        driver._audioChunksSinceDeviceCheck = 0
        driver._warmupThread = None
        driver._warmupCancelEvent = threading.Event()
        return driver

    @contextlib.contextmanager
    def _auto_profile_env(
        self,
        *,
        synth: Any = None,
        speechConf: dict[str, Any] | None = None,
        pluginConf: dict[str, Any] | None = None,
        speakFn: Any = None,
        processTextFn: Any = None,
        getSpellingSpeechFn: Any = None,
        getSingleCharDescriptionFn: Any = None,
        shouldUseSpellingFunctionalityFn: Any = None,
        sayAllSpeakFn: Any = None,
        speakWithoutPausesFn: Any = None,
        shouldMakeLangChangeCommandFn: Any = None,
        shouldSwitchVoiceFn: Any = None,
        managerShouldSwitchVoiceFn: Any = None,
        patchHooks: bool = True,
    ) -> Iterator[None]:
        plugin = self.pluginMod
        config = self.stubs["config"]
        speechPkg = self.stubs["speech"]
        speechModule = self.stubs["speech.speech"]
        shortcutKeys = self.stubs["speech.shortcutKeys"]
        sayAll = self.stubs["speech.sayAll"]
        langHandling = self.stubs["speech.languageHandling"]
        speechManager = self.stubs["speech.manager"]
        synthDriverHandler = self.stubs["synthDriverHandler"]

        originalConfSpeech = config.conf.get("speech")
        originalConfSection = config.conf.get(plugin.CONFIG_SECTION)
        originalGetSynth = synthDriverHandler.getSynth
        originalPkgSpeak = speechPkg.speak
        originalPkgProcessText = speechPkg.processText
        originalPkgSpelling = speechPkg.getSpellingSpeech
        originalPkgSingleChar = getattr(speechPkg, "getSingleCharDescription", None)
        originalSpeak = speechModule.speak
        originalProcessText = speechModule.processText
        originalGetSpelling = speechModule.getSpellingSpeech
        originalGetSingleChar = speechModule.getSingleCharDescription
        originalShouldUseSpelling = shortcutKeys.shouldUseSpellingFunctionality
        sayAllInst = sayAll.SayAllHandler.speechWithoutPausesInstance
        hadSayAllSpeak = hasattr(sayAllInst, "speak")
        originalSayAllSpeak = getattr(sayAllInst, "speak", None)
        hadSayAllWithoutPauses = hasattr(sayAllInst, "speakWithoutPauses")
        originalSayAllWithoutPauses = getattr(sayAllInst, "speakWithoutPauses", None)
        originalShouldMakeLang = langHandling.shouldMakeLangChangeCommand
        originalShouldSwitchVoice = langHandling.shouldSwitchVoice
        originalMgrShouldSwitchVoice = speechManager.shouldSwitchVoice
        try:
            if speechConf is not None:
                config.conf["speech"] = speechConf
            if pluginConf is not None:
                config.conf[plugin.CONFIG_SECTION] = pluginConf
            if synth is not None:
                synthDriverHandler.getSynth = lambda: synth
            if speakFn is not None:
                speechModule.speak = speakFn
                speechPkg.speak = speakFn
            if processTextFn is not None:
                speechModule.processText = processTextFn
                speechPkg.processText = processTextFn
            if getSpellingSpeechFn is not None:
                speechModule.getSpellingSpeech = getSpellingSpeechFn
                speechPkg.getSpellingSpeech = getSpellingSpeechFn
            if getSingleCharDescriptionFn is not None:
                speechModule.getSingleCharDescription = getSingleCharDescriptionFn
                speechPkg.getSingleCharDescription = getSingleCharDescriptionFn
            if shouldUseSpellingFunctionalityFn is not None:
                shortcutKeys.shouldUseSpellingFunctionality = shouldUseSpellingFunctionalityFn
            if sayAllSpeakFn is not None:
                sayAllInst.speak = sayAllSpeakFn
            if speakWithoutPausesFn is not None:
                sayAllInst.speakWithoutPauses = speakWithoutPausesFn
            if shouldMakeLangChangeCommandFn is not None:
                langHandling.shouldMakeLangChangeCommand = shouldMakeLangChangeCommandFn
            if shouldSwitchVoiceFn is not None:
                langHandling.shouldSwitchVoice = shouldSwitchVoiceFn
            if managerShouldSwitchVoiceFn is not None:
                speechManager.shouldSwitchVoice = managerShouldSwitchVoiceFn
            if patchHooks:
                plugin._patch_auto_language_voice_dictionary()
            yield
        finally:
            if patchHooks:
                plugin._unpatch_auto_language_voice_dictionary()
            if originalConfSpeech is None:
                config.conf.pop("speech", None)
            else:
                config.conf["speech"] = originalConfSpeech
            if originalConfSection is None:
                config.conf.pop(plugin.CONFIG_SECTION, None)
            else:
                config.conf[plugin.CONFIG_SECTION] = originalConfSection
            synthDriverHandler.getSynth = originalGetSynth
            speechPkg.speak = originalPkgSpeak
            speechPkg.processText = originalPkgProcessText
            speechPkg.getSpellingSpeech = originalPkgSpelling
            if originalPkgSingleChar is not None:
                speechPkg.getSingleCharDescription = originalPkgSingleChar
            speechModule.speak = originalSpeak
            speechModule.processText = originalProcessText
            speechModule.getSpellingSpeech = originalGetSpelling
            speechModule.getSingleCharDescription = originalGetSingleChar
            shortcutKeys.shouldUseSpellingFunctionality = originalShouldUseSpelling
            if hadSayAllSpeak:
                sayAllInst.speak = originalSayAllSpeak
            elif hasattr(sayAllInst, "speak"):
                delattr(sayAllInst, "speak")
            if hadSayAllWithoutPauses:
                sayAllInst.speakWithoutPauses = originalSayAllWithoutPauses
            elif hasattr(sayAllInst, "speakWithoutPauses"):
                delattr(sayAllInst, "speakWithoutPauses")
            langHandling.shouldMakeLangChangeCommand = originalShouldMakeLang
            langHandling.shouldSwitchVoice = originalShouldSwitchVoice
            speechManager.shouldSwitchVoice = originalMgrShouldSwitchVoice

    def test_synth_driver_set_voice_reloads_voice_dict_and_immediate_audio_error_recovery(self) -> None:
        driver = self.synthMod.SynthDriver.__new__(self.synthMod.SynthDriver)
        driver._SynthDriver__voice = "en-US"
        driver._SynthDriver__variant = "en-a"
        driver._availableVoices = {
            "en-US": self.stubs["synthDriverHandler"].VoiceInfo("en-US", "English", "en-US"),
            "vi-VN": self.stubs["synthDriverHandler"].VoiceInfo("vi-VN", "Vietnamese", "vi-VN"),
        }
        driver._availableVariants = {"en-a": self.stubs["synthDriverHandler"].VoiceInfo("en-a", "A", "en-US")}
        driver._build_available_variants = lambda voice: {
            f"{voice}-1": self.stubs["synthDriverHandler"].VoiceInfo(f"{voice}-1", f"{voice} 1", voice)
        }
        reloadCalls: list[bool] = []
        warmCalls: list[float] = []
        driver._reload_voice_dict = lambda: reloadCalls.append(True)
        driver._warm_current_voice_async = lambda delay=0: warmCalls.append(delay)

        driver._set_voice("vi-VN")
        self.assertEqual([True], reloadCalls)
        self.assertEqual("vi-VN-1", driver._SynthDriver__variant)
        self.assertEqual(1, len(warmCalls))

        # Immediate audio device error recovery in _feed_audio and _feed_silence (before 50 chunks)
        recreateCalls: list[str] = []
        fedPayloads: list[bytes] = []
        fakePlayer = SimpleNamespace(feed=lambda data: fedPayloads.append(data))
        driver._player = fakePlayer
        driver._audioChunksSinceDeviceCheck = 1
        driver._ensure_current_output_device = lambda: None
        driver._audio_device_error = lambda: True
        driver._recreate_wave_player = lambda: recreateCalls.append("recreated")

        driver._feed_audio(b"\x01\x02")
        self.assertEqual(["recreated"], recreateCalls)
        self.assertEqual(0, driver._audioChunksSinceDeviceCheck)
        self.assertEqual([b"\x01\x02"], fedPayloads)

        recreateCalls.clear()
        driver._audioChunksSinceDeviceCheck = 2
        driver._feed_silence(10)
        self.assertEqual(["recreated"], recreateCalls)
        self.assertEqual(0, driver._audioChunksSinceDeviceCheck)
        self.assertEqual(2, len(fedPayloads))

    def test_hide_google_tts_auto_profile_controls_never_hides_other_synth_and_restores_on_switch(self) -> None:
        plugin = self.pluginMod
        config = self.stubs["config"]
        synthDriverHandler = self.stubs["synthDriverHandler"]
        originalGetSynth = synthDriverHandler.getSynth
        originalConfSection = config.conf.get(plugin.CONFIG_SECTION)
        config.conf[plugin.CONFIG_SECTION] = {plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True}
        activeGoogleSynth = SimpleNamespace(
            name=plugin.SYNTH_NAME,
            _auto_language_detection_enabled=lambda: True,
        )
        synthDriverHandler.getSynth = lambda: activeGoogleSynth
        try:

            class _FakeControl:
                def __init__(self, sizer: Any = None) -> None:
                    self.shown = True
                    self.enabled = True
                    self._sizer = sizer

                def GetContainingSizer(self) -> Any:
                    return self._sizer

                def Hide(self) -> None:
                    self.shown = False

                def Show(self) -> None:
                    self.shown = True

                def Enable(self, val: bool = True) -> None:
                    self.enabled = bool(val)

                def Disable(self) -> None:
                    self.enabled = False

            class _FakeSizer:
                def __init__(self, control: _FakeControl) -> None:
                    self.control = control

                def ShowItems(self, show: bool) -> None:
                    self.control.shown = bool(show)

            capControl = _FakeControl()
            capControl._sizer = _FakeSizer(capControl)
            panel = SimpleNamespace(
                driver=SimpleNamespace(name="otherSynth"),
                capPitchChangeEdit=capControl,
                sayCapForCapsCheckBox=_FakeControl(),
                beepForCapsCheckBox=_FakeControl(),
                useSpellingFunctionalityCheckBox=_FakeControl(),
                Layout=lambda: None,
                GetParent=lambda: None,
            )

            # Opening settings for another synth with Google auto-language enabled must leave controls visible/enabled.
            plugin._hide_google_tts_auto_profile_speech_controls(panel)
            self.assertTrue(panel.capPitchChangeEdit.shown)
            self.assertTrue(panel.capPitchChangeEdit.enabled)
            self.assertTrue(panel.sayCapForCapsCheckBox.shown)
            self.assertTrue(panel.useSpellingFunctionalityCheckBox.enabled)

            # Switching panel to Google TTS hides & disables all 4 controls.
            panel.driver = activeGoogleSynth
            plugin._hide_google_tts_auto_profile_speech_controls(panel)
            self.assertFalse(panel.capPitchChangeEdit.shown)
            self.assertFalse(panel.capPitchChangeEdit.enabled)
            self.assertFalse(panel.sayCapForCapsCheckBox.shown)
            self.assertFalse(panel.beepForCapsCheckBox.enabled)
            self.assertFalse(panel.useSpellingFunctionalityCheckBox.shown)

            # Switching panel back to another synth restores & re-enables all 4 controls.
            panel.driver = SimpleNamespace(name="otherSynth")
            plugin._hide_google_tts_auto_profile_speech_controls(panel)
            self.assertTrue(panel.capPitchChangeEdit.shown)
            self.assertTrue(panel.capPitchChangeEdit.enabled)
            self.assertTrue(panel.sayCapForCapsCheckBox.shown)
            self.assertTrue(panel.beepForCapsCheckBox.enabled)
            self.assertTrue(panel.useSpellingFunctionalityCheckBox.shown)
        finally:
            synthDriverHandler.getSynth = originalGetSynth
            if originalConfSection is None:
                config.conf.pop(plugin.CONFIG_SECTION, None)
            else:
                config.conf[plugin.CONFIG_SECTION] = originalConfSection

    def test_on_discard_unbinds_choice_controls_from_sizer_dict(self) -> None:
        plugin = self.pluginMod
        plugin._patch_read_only_text_setting()
        try:
            autoMixin = self.stubs["gui.settingsDialogs"].AutoSettingsMixin

            class _ChoiceControl:
                def __init__(self) -> None:
                    self.unbound: list[Any] = []

                def Unbind(self, event: Any) -> None:
                    self.unbound.append(event)

            variantCtrl = _ChoiceControl()
            extraChoiceCtrl = _ChoiceControl()
            loadCalls: list[bool] = []
            # Extra choice exists in sizerDict (previously visible) even though supportedSettings omits it now.
            panel = SimpleNamespace(
                getSettings=lambda: SimpleNamespace(
                    name=plugin.SYNTH_NAME,
                    supportedSettings=(
                        self.stubs["autoSettingsUtils.driverSetting"].DriverSetting("variant", "Variant"),
                    ),
                    loadSettings=lambda: loadCalls.append(True),
                ),
                sizerDict={"variant": object(), "extraChoice": object()},
                variantList=variantCtrl,
                extraChoiceList=extraChoiceCtrl,
            )
            autoMixin.onDiscard(panel)
            self.assertEqual(["EVT_CHOICE"], variantCtrl.unbound)
            self.assertEqual(["EVT_CHOICE"], extraChoiceCtrl.unbound)
            self.assertEqual([True], loadCalls)

            # refreshGui hides unsupported sizers and calls updateDriverSettings() on live Google TTS settings.
            hiddenSizers: list[str] = []
            updatedDriverSettings: list[bool] = []
            liveSettings = SimpleNamespace(
                name=plugin.SYNTH_NAME,
                supportedSettings=(self.stubs["autoSettingsUtils.driverSetting"].DriverSetting("variant", "Variant"),),
            )
            refreshPanel = SimpleNamespace(
                _currentSettingsRef=lambda: liveSettings,
                getSettings=lambda: liveSettings,
                sizerDict={"variant": "sizer-variant", "rate": "sizer-rate"},
                settingsSizer=SimpleNamespace(Hide=lambda sizer: hiddenSizers.append(sizer)),
                updateDriverSettings=lambda: updatedDriverSettings.append(True),
                Layout=lambda: None,
                GetParent=lambda: None,
            )
            autoMixin.refreshGui(refreshPanel)
            self.assertEqual(["sizer-rate"], hiddenSizers)
            self.assertEqual([True], updatedDriverSettings)

            # When _currentSettingsRef() still points to a stale/different settings instance, refreshGui must NOT
            # mutate controls using the new synth instance before NVDA rebuilds the panel.
            hiddenSizers.clear()
            updatedDriverSettings.clear()
            staleSettings = SimpleNamespace(name=plugin.SYNTH_NAME, supportedSettings=())
            refreshPanel._currentSettingsRef = lambda: staleSettings
            autoMixin.refreshGui(refreshPanel)
            self.assertEqual([], hiddenSizers)
            self.assertEqual([], updatedDriverSettings)
        finally:
            plugin._unpatch_read_only_text_setting()

    def test_voice_dict_variant_resets_when_switching_synth_and_syncs_nvda_2026_def_path(self) -> None:
        plugin = self.pluginMod
        speechDictHandler = self.stubs["speechDictHandler"]
        with tempfile.TemporaryDirectory() as tmpdir:
            dic1 = str(Path(tmpdir) / "g1.dic")
            dic2 = str(Path(tmpdir) / "g2.dic")
            otherDic = str(Path(tmpdir) / "other.dic")
            Path(dic1).write_text("a\tb\t0\t0\n", encoding="utf-8")
            Path(dic2).write_text("c\td\t0\t0\n", encoding="utf-8")
            Path(otherDic).write_text("e\tf\t0\t0\n", encoding="utf-8")

            class _FakeVoiceDict(list[Any]):
                def __init__(self) -> None:
                    super().__init__()
                    self.fileName = ""

            voiceDict = _FakeVoiceDict()
            voiceDef = SimpleNamespace(name="voice", source="VOICE", dictionary=voiceDict, path="")
            hadDefsList = hasattr(speechDictHandler.definitions, "_speechDictDefinitions")
            origDefsList = getattr(speechDictHandler.definitions, "_speechDictDefinitions", None)
            origDicts = getattr(speechDictHandler, "dictionaries", None)
            origLoadVoiceDict = getattr(speechDictHandler, "loadVoiceDict", None)
            origDefLoadVoiceDict = getattr(speechDictHandler.definitions, "loadVoiceDict", None)
            speechDictHandler.definitions._speechDictDefinitions = [voiceDef]
            speechDictHandler.dictionaries = {"voice": voiceDict}

            loadCalls: list[str] = []
            proxyVariants: list[str | None] = []

            def fake_original_load_voice_dict(synth: Any) -> None:
                voiceId = getattr(synth, "voice", "")
                loadCalls.append(voiceId)
                if getattr(synth, "name", "") == plugin.SYNTH_NAME:
                    proxyVariants.append(getattr(synth, "variant", None))
                if voiceId == "v-g1":
                    voiceDict[:] = [("a", "b")]
                    voiceDict.fileName = dic1
                    voiceDef.path = dic1
                elif voiceId == "v-g2":
                    voiceDict[:] = [("c", "d")]
                    voiceDict.fileName = dic2
                    voiceDef.path = dic2
                else:
                    voiceDict[:] = [("e", "f")]
                    voiceDict.fileName = otherDic
                    voiceDef.path = otherDic

            speechDictHandler.loadVoiceDict = fake_original_load_voice_dict
            speechDictHandler.definitions.loadVoiceDict = fake_original_load_voice_dict
            plugin._voiceDictCache.clear()
            plugin._activeLoadedVoiceDictVariant = None

            googleSynth = SimpleNamespace(
                name=plugin.SYNTH_NAME,
                voice="vi-VN",
                variant="v-g1",
                availableVoices={"v-g1": object(), "v-g2": object()},
                _speaker_voice_infos=lambda: {"v-g1": object(), "v-g2": object()},
            )
            otherSynth = SimpleNamespace(name="otherSynth", voice="en")

            plugin._patch_google_tts_voice_dictionary_loading()
            try:
                # 1. Initial load on Google variant v-g1
                speechDictHandler.loadVoiceDict(googleSynth)
                self.assertEqual("v-g1", plugin._activeLoadedVoiceDictVariant)
                self.assertEqual(dic1, voiceDef.path)

                # 2. Switching to non-Google synth clears _activeLoadedVoiceDictVariant
                speechDictHandler.loadVoiceDict(otherSynth)
                self.assertIsNone(plugin._activeLoadedVoiceDictVariant)
                self.assertEqual(otherDic, voiceDef.path)

                # 3. Switching back to Google variant v-g1 hits cache AND updates both fileName & voiceDef.path
                speechDictHandler.loadVoiceDict(googleSynth)
                self.assertEqual("v-g1", plugin._activeLoadedVoiceDictVariant)
                self.assertEqual(dic1, voiceDict.fileName)
                self.assertEqual(dic1, voiceDef.path)
                self.assertEqual([("a", "b")], list(voiceDict))
                self.assertEqual(["v-g1", "en"], loadCalls)

                # 4. Switching to v-g2 loads from disk once, then alternating 5x stays cached with 0 extra disk reads
                googleSynth.variant = "v-g2"
                speechDictHandler.loadVoiceDict(googleSynth)
                self.assertEqual("v-g2", plugin._activeLoadedVoiceDictVariant)
                self.assertEqual(dic2, voiceDef.path)
                self.assertEqual(["v-g1", "en", "v-g2"], loadCalls)
                for _ in range(5):
                    googleSynth.variant = "v-g1"
                    speechDictHandler.loadVoiceDict(googleSynth)
                    self.assertEqual([("a", "b")], list(voiceDict))
                    self.assertEqual(dic1, voiceDict.fileName)
                    googleSynth.variant = "v-g2"
                    speechDictHandler.loadVoiceDict(googleSynth)
                    self.assertEqual([("c", "d")], list(voiceDict))
                    self.assertEqual(dic2, voiceDict.fileName)
                self.assertEqual(["v-g1", "en", "v-g2"], loadCalls)

                # 5. Modifying dic1 on disk invalidates the cached stat signature and triggers a reload
                Path(dic1).write_text("changed\tval\t0\t0\n", encoding="utf-8")
                googleSynth.variant = "v-g1"
                speechDictHandler.loadVoiceDict(googleSynth)
                self.assertEqual(["v-g1", "en", "v-g2", "v-g1"], loadCalls)
                self.assertEqual(["v-g1", "v-g2", "v-g1"], proxyVariants)

                # 6. Legacy NVDA 2024.4.2 without _speechDictDefinitions resolves dictionaries["voice"] directly
                savedDefs = speechDictHandler.definitions._speechDictDefinitions
                delattr(speechDictHandler.definitions, "_speechDictDefinitions")
                try:
                    resolvedDef, resolvedDict = plugin._resolve_nvda_voice_speech_dict()
                    self.assertIsNone(resolvedDef)
                    self.assertIs(voiceDict, resolvedDict)
                finally:
                    speechDictHandler.definitions._speechDictDefinitions = savedDefs
            finally:
                plugin._unpatch_google_tts_voice_dictionary_loading()
                if hadDefsList:
                    speechDictHandler.definitions._speechDictDefinitions = origDefsList
                elif hasattr(speechDictHandler.definitions, "_speechDictDefinitions"):
                    delattr(speechDictHandler.definitions, "_speechDictDefinitions")
                speechDictHandler.dictionaries = origDicts
                speechDictHandler.loadVoiceDict = origLoadVoiceDict
                speechDictHandler.definitions.loadVoiceDict = origDefLoadVoiceDict
                plugin._voiceDictCache.clear()
                plugin._activeLoadedVoiceDictVariant = None

    def test_spelling_overlay_lock_and_config_restored_before_first_yield(self) -> None:
        plugin = self.pluginMod
        config = self.stubs["config"]
        speechModule = self.stubs["speech.speech"]
        speechConf = self._default_speech_conf(plugin)
        pluginConf = {
            plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
            plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"en-US": {"enabled": true, "voice": "en1", "capPitchChange": 50}}',
        }
        fakeSynth = self._make_auto_synth(
            plugin,
            profile={"capPitchChange": 55, "sayCapForCapitals": True},
        )

        def fake_spelling(text: str, locale: str | None = None, useCharacterDescriptions: bool = False) -> Any:
            self.assertEqual(55, config.conf["speech"][plugin.SYNTH_NAME]["capPitchChange"])
            yield "item1"
            yield "item2"

        def fake_single_char(text: str, locale: str | None = None) -> Any:
            self.assertEqual(55, config.conf["speech"][plugin.SYNTH_NAME]["capPitchChange"])
            yield "char1"
            yield "char2"

        with self._auto_profile_env(
            synth=fakeSynth,
            speechConf=speechConf,
            pluginConf=pluginConf,
            getSpellingSpeechFn=fake_spelling,
            getSingleCharDescriptionFn=fake_single_char,
        ):
            gen = speechModule.getSpellingSpeech("A", locale="en-US")
            first = next(gen)
            self.assertEqual("item1", first)
            # Even BEFORE advancing generator to completion, config & lock must ALREADY be restored!
            self.assertEqual(30, config.conf["speech"][plugin.SYNTH_NAME]["capPitchChange"])

            self.assertTrue(is_lock_free_from_other_thread(plugin._speechConfigOverlayLock))

            gen2 = speechModule.getSingleCharDescription("A", locale="en-US")
            self.assertEqual("char1", next(gen2))
            self.assertEqual(30, config.conf["speech"][plugin.SYNTH_NAME]["capPitchChange"])
            self.assertTrue(is_lock_free_from_other_thread(plugin._speechConfigOverlayLock))

    def test_synth_driver_available_properties_and_compat_overrides(self) -> None:
        self.assertTrue(self.synthMod.SynthDriver.check("unexpectedArg", futureFlag=True))

        driver = self.synthMod.SynthDriver.__new__(self.synthMod.SynthDriver)
        driver._speakersByLanguage = {
            "vi-VN": [
                SimpleNamespace(id="vi1", speaker="a", name="Vietnamese 1", language="vi-VN", packageId="pkg-vi")
            ],
            "en-US": [SimpleNamespace(id="en1", speaker="a", name="English 1", language="en-US", packageId="pkg-en")],
            "yue-HK": [
                SimpleNamespace(id="yue1", speaker="a", name="Cantonese 1", language="yue-HK", packageId="pkg-yue")
            ],
        }
        driver.catalog = SimpleNamespace(
            speakers=[
                driver._speakersByLanguage["en-US"][0],
                driver._speakersByLanguage["vi-VN"][0],
                driver._speakersByLanguage["yue-HK"][0],
            ],
            language_for_voice=lambda v: "vi-VN" if v == "vi1" else ("yue-HK" if v == "yue1" else "en-US"),
        )
        driver._variantsByLanguage = {}
        driver._availableVoices = driver._build_available_voices()
        self.assertEqual(["yue-HK", "en-US", "vi-VN"], list(driver._availableVoices))
        self.assertEqual("Cantonese", driver._availableVoices["yue-HK"].displayName)
        self.assertEqual("English (US)", driver._availableVoices["en-US"].displayName)
        self.assertEqual("Vietnamese", driver._availableVoices["vi-VN"].displayName)
        driver._SynthDriver__voice = "en-US"
        driver._SynthDriver__variant = "en1"

        # Base _SynthDriver defines setterless @property availableLanguages; storing must succeed without AttributeError.
        driver._store_available_languages({"en-US", "vi-VN"})
        self.assertEqual({"en-US", "vi-VN"}, driver.availableLanguages)
        self.assertEqual({"en-US", "vi-VN"}, driver._get_availableLanguages("extra", futureKw=1))
        self.assertIn("en-US", driver._getAvailableVoices("extra", futureKw=1))
        self.assertIn("en1", driver._getAvailableVariants("extra", futureKw=1))
        self.assertTrue(driver._get_availableNotices("extra", futureKw=1))
        self.assertIn(self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN, driver._get_availablePausemodes("extra", futureKw=1))
        self.assertTrue(driver.isSupported("voice", extra=1))
        self.assertTrue(driver.isSupported("rate", "extraArg", futureKw=99))
        self.assertFalse(driver.isSupported("unknownSetting", "extraArg", futureKw=99))

        # Test a subclass whose availableLanguages is a normal attribute instead of a setterless property.
        class _PlainAttrDriver(self.synthMod.SynthDriver):
            availableLanguages: Any = set()  # type: ignore[assignment]

        plainDriver = _PlainAttrDriver.__new__(_PlainAttrDriver)
        plainDriver._store_available_languages({"fr-FR"})
        self.assertEqual({"fr-FR"}, plainDriver.availableLanguages)

        # Verify _set_variant reloads voice dict and warms new variant
        reloadCalls: list[bool] = []
        warmCalls: list[float] = []
        driver._reload_voice_dict = lambda: reloadCalls.append(True)
        driver._warm_current_voice_async = lambda delay=0: warmCalls.append(delay)
        driver._set_voice("vi-VN")
        self.assertEqual("vi1", driver._SynthDriver__variant)
        driver._set_variant("vi1")
        self.assertEqual([True, True], reloadCalls)
        self.assertEqual(2, len(warmCalls))

        # Verify supportedSettings, isSupported, languageIsSupported under auto-language ON and OFF
        with self._patched_conf() as conf:
            conf[self.pluginMod.CONFIG_SECTION] = {self.pluginMod.CONFIG_AUTO_LANGUAGE_DETECTION: False}
            self.assertIn("voice", [s.id for s in driver.supportedSettings])
            self.assertIn("rate", [s.id for s in driver.supportedSettings])
            self.assertTrue(driver.isSupported("voice"))
            self.assertFalse(driver.isSupported("notice"))
            self.assertTrue(driver.languageIsSupported(None))
            self.assertTrue(driver.languageIsSupported("en-US"))
            self.assertFalse(driver.languageIsSupported("fr-FR"))

            conf[self.pluginMod.CONFIG_SECTION] = {
                self.pluginMod.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                self.pluginMod.CONFIG_AUTO_LANGUAGE_PROFILES: '{"vi-VN": {"enabled": true, "voice": "vi1"}}',
            }
            self.assertEqual(["notice", "pauseMode"], [s.id for s in driver.supportedSettings])
            self.assertTrue(driver.isSupported("voice"))
            self.assertTrue(driver.isSupported("notice"))
            self.assertTrue(driver.isSupported("pauseMode"))
            self.assertFalse(driver.isSupported("rate"))
            self.assertFalse(driver.isSupported("pitch"))
            self.assertTrue(driver.languageIsSupported(None))
            self.assertTrue(driver.languageIsSupported("vi-VN"))
            self.assertFalse(driver.languageIsSupported("en-US"))

            # Verify real _ensure_config_compat injects missing defaults without clobbering custom values
            conf["speech"] = {driver.name: {"voice": "en-US", "variant": "en1", "rate": 40, "pitch": 50, "volume": 100}}
            driver._ensure_config_compat()
            self.assertFalse(conf["speech"][driver.name]["rateBoost"])
            self.assertEqual(self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN, conf["speech"][driver.name]["pauseMode"])
            self.assertEqual(40, conf["speech"][driver.name]["rate"])

            conf["speech"] = {
                driver.name: {
                    "voice": "en-US",
                    "variant": "en1",
                    "rate": 70,
                    "rateBoost": True,
                    "pitch": 60,
                    "volume": 80,
                    "pauseMode": self.synthMod._PAUSE_MODE_SHORTEN_ALL,
                }
            }
            driver._ensure_config_compat()
            self.assertTrue(conf["speech"][driver.name]["rateBoost"])
            self.assertEqual(self.synthMod._PAUSE_MODE_SHORTEN_ALL, conf["speech"][driver.name]["pauseMode"])
            self.assertEqual(70, conf["speech"][driver.name]["rate"])

        # Verify loadSettings compatibility with both zero-arg and single-arg base SynthDriver.loadSettings.
        baseCls = self.stubs["synthDriverHandler"].SynthDriver
        originalBaseLoad = baseCls.loadSettings
        calls: list[Any] = []
        try:

            def load_zero_arg(self_arg: Any) -> None:
                calls.append(("zero", self_arg is driver))

            baseCls.loadSettings = load_zero_arg
            driver.loadSettings(True, "extra", futureKw=1)
            self.assertEqual([("zero", True)], calls)

            calls.clear()

            def load_one_arg(self_arg: Any, onlyChanged: bool = False) -> None:
                calls.append(("one", onlyChanged))

            baseCls.loadSettings = load_one_arg
            driver.loadSettings(onlyChanged=True, futureKw=1)
            self.assertEqual([("one", True)], calls)
        finally:
            baseCls.loadSettings = originalBaseLoad

    def test_schedule_ui_callback_retains_strong_ref_and_complies_with_handler_registrar(self) -> None:
        wxMod = self.stubs["wx"]
        originalGetApp = wxMod.GetApp
        wxMod.GetApp = lambda: None

        fakeCore = ModuleType("core")
        fakeCore.postNvdaStartup = _FakeHandlerRegistrar(weak=True)  # type: ignore[attr-defined]
        received: list[tuple[Any, ...]] = []
        self.synthMod._PENDING_POST_STARTUP_HANDLERS.clear()
        try:
            with mock.patch.dict(sys.modules, {"core": fakeCore}):
                self.synthMod.SynthDriver._schedule_ui_callback(
                    lambda *a, **k: received.append((a, k)),
                    "hello",
                    flag=True,
                )
            gc.collect()
            gc.collect()
            self.assertEqual(1, len(self.synthMod._PENDING_POST_STARTUP_HANDLERS))
            self.assertEqual(1, len(fakeCore.postNvdaStartup._handlers))  # type: ignore[attr-defined]
            self.assertIsNotNone(fakeCore.postNvdaStartup._handlers[0]())  # type: ignore[attr-defined]

            fakeCore.postNvdaStartup.fire()  # type: ignore[attr-defined]
            self.assertEqual([(("hello",), {"flag": True})], received)
            self.assertEqual(0, len(self.synthMod._PENDING_POST_STARTUP_HANDLERS))
        finally:
            self.synthMod._PENDING_POST_STARTUP_HANDLERS.clear()
            wxMod.GetApp = originalGetApp

    def test_create_wave_player_compat_fallback(self) -> None:
        driver = self.synthMod.SynthDriver.__new__(self.synthMod.SynthDriver)
        originalWavePlayer = self.synthMod.WavePlayer
        try:
            modernCalls: list[dict[str, Any]] = []

            class _ModernWavePlayer:
                def __init__(
                    self,
                    channels: int,
                    samplesPerSec: int,
                    bitsPerSample: int,
                    outputDevice: str = "default",
                    wantDucking: bool = True,
                ) -> None:
                    modernCalls.append(
                        {
                            "channels": channels,
                            "samplesPerSec": samplesPerSec,
                            "bitsPerSample": bitsPerSample,
                            "outputDevice": outputDevice,
                        }
                    )

            self.synthMod.WavePlayer = _ModernWavePlayer
            driver._create_wave_player("speaker-1")
            self.assertEqual("speaker-1", modernCalls[0]["outputDevice"])

            legacyCalls: list[tuple[int, int, int]] = []

            class _LegacyWavePlayer:
                def __init__(self, channels: int, samplesPerSec: int, bitsPerSample: int) -> None:
                    legacyCalls.append((channels, samplesPerSec, bitsPerSample))

            self.synthMod.WavePlayer = _LegacyWavePlayer
            driver._create_wave_player("speaker-1")
            self.assertEqual([(1, self.synthMod.SAMPLE_RATE, 16)], legacyCalls)

            strictCalls: list[tuple[int, int, int]] = []

            def strict_positional_factory(channels: int, samplesPerSec: int, bitsPerSample: int, /) -> Any:
                strictCalls.append((channels, samplesPerSec, bitsPerSample))
                return SimpleNamespace()

            self.synthMod.WavePlayer = strict_positional_factory
            driver._create_wave_player("speaker-1")
            self.assertEqual([(1, self.synthMod.SAMPLE_RATE, 16)], strictCalls)

            noKwargCalls: list[tuple[Any, ...]] = []

            def no_kwarg_factory(*args: Any, **kwargs: Any) -> Any:
                if kwargs:
                    raise TypeError("keyword arguments rejected")
                noKwargCalls.append(args)
                return SimpleNamespace()

            self.synthMod.WavePlayer = no_kwarg_factory
            driver._create_wave_player("speaker-1")
            self.assertEqual([(1, self.synthMod.SAMPLE_RATE, 16)], noKwargCalls)
        finally:
            self.synthMod.WavePlayer = originalWavePlayer

    def test_wave_player_missing_audio_device_recovery_without_fatal_fallback(self) -> None:
        cmds = self.stubs["speech.commands"]
        doneEvents: list[Any] = []
        indexEvents: list[int] = []
        originalDoneNotify = self.synthMod.synthDoneSpeaking.notify
        originalIndexNotify = self.synthMod.synthIndexReached.notify
        originalWavePlayer = self.synthMod.WavePlayer
        audioAvailable = [False]
        createdPlayers: list[Any] = []
        closedPlayers: list[Any] = []
        pauseCalls: list[tuple[Any, bool]] = []
        fedAudio: list[bytes] = []

        def fake_wave_player_factory(*args: Any, **kwargs: Any) -> Any:
            if not audioAvailable[0]:
                raise OSError("No audio output device available")
            playerObj: Any = None

            def _feed(data: bytes, onDone: Any = None) -> None:
                fedAudio.append(data)
                if callable(onDone):
                    onDone()

            playerObj = SimpleNamespace(
                feed=_feed,
                sync=lambda: None,
                idle=lambda: None,
                stop=lambda: None,
                pause=lambda sw: pauseCalls.append((playerObj, bool(sw))),
                close=lambda: closedPlayers.append(playerObj),
            )
            createdPlayers.append(playerObj)
            return playerObj

        try:
            self.synthMod.WavePlayer = fake_wave_player_factory
            self.synthMod.synthDoneSpeaking.notify = lambda **kw: doneEvents.append(kw.get("synth"))
            self.synthMod.synthIndexReached.notify = lambda **kw: indexEvents.append(kw.get("index"))

            # 1. Real SynthDriver.__init__() with missing audio device keeps _player=None without crashing.
            baseCatalog = self._make_real_driver().catalog
            fakePkg = SimpleNamespace(id="en-us-pkg", speakers=baseCatalog.speakers)
            sampleCatalog = SimpleNamespace(
                packages=[fakePkg],
                speakers=baseCatalog.speakers,
                speaker_for_voice=baseCatalog.speaker_for_voice,
                package_for_voice=baseCatalog.package_for_voice,
                language_for_voice=baseCatalog.language_for_voice,
                voices_by_language=lambda: {"en-US": list(baseCatalog.speakers)},
            )

            class _FakeVoiceCatalog:
                @staticmethod
                def load() -> Any:
                    return sampleCatalog

                def __new__(cls, packages: Any) -> Any:
                    return sampleCatalog

            fakeStandbyBridge = SimpleNamespace(
                speak=lambda *a, **k: {"success": True, "done": True, "segmentEnds": 0},
                preload_voice=lambda *a, **k: None,
                ensure_connection=lambda *a, **k: None,
                cancel_current=lambda: None,
                terminate=lambda: None,
                maybe_recycle_runtime=lambda **k: False,
                safe_for_standby_release=lambda: False,
            )
            initDriver: Any = None
            with (
                mock.patch.object(self.synthMod, "VoiceCatalog", _FakeVoiceCatalog),
                mock.patch.object(
                    self.synthMod.voice_store,
                    "installed_packages",
                    lambda catalog: [
                        SimpleNamespace(
                            id="en-us-pkg",
                            speakers=sampleCatalog.speakers,
                        )
                    ],
                ),
                mock.patch.object(self.synthMod, "edge_webview2_blocks_effective_runtime", lambda: False),
                mock.patch.object(
                    self.synthMod.ChromeTtsBridge, "find_browser", classmethod(lambda cls: "C:/chrome.exe")
                ),
                mock.patch.object(self.synthMod.standby, "claim_bridge", lambda catalog: fakeStandbyBridge),
                mock.patch.object(self.synthMod.SynthDriver, "_warm_current_voice_async", lambda self, delay=0.0: None),
            ):
                initDriver = self.synthMod.SynthDriver()
            try:
                self.assertIsNone(initDriver._current_player())
            finally:
                initDriver.terminate()

            driver = self._make_real_driver()
            driver._player = driver._open_wave_player("default")
            self.assertIsNone(driver._player)

            # 2. Repeated speech while audio device stays absent never triggers fatal fallback or Chromium synthesis.
            bridgeCalls: list[str] = []
            fallbacks: list[str] = []
            driver._audio_device_error = lambda: False
            driver._trigger_fatal_fallback = fallbacks.append

            def _bridge_speak(text: str, options: Any, onAudio: Any, cancelEvent: Any, **kwargs: Any) -> dict[str, Any]:
                bridgeCalls.append(text)
                onAudio(b"\x10\x20" * 64)
                return {"success": True, "done": True, "segmentEnds": 0}

            driver._bridge.speak = _bridge_speak

            for _ in range(3):
                driver._speak_worker(
                    ["Hello", cmds.IndexCommand(7)],
                    "en1",
                    50,
                    False,
                    50,
                    100,
                    self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN,
                    threading.Event(),
                )
            self.assertEqual([], bridgeCalls)
            self.assertEqual([], fallbacks)
            self.assertEqual(0, driver._consecutiveRuntimeErrors)
            self.assertEqual([7, 7, 7], indexEvents)
            self.assertEqual(3, len(doneEvents))
            self.assertIsNone(driver._current_player())

            # 3. Mid-utterance feed/drain failures when device stays gone close stale player without raising.
            failingFeedPlayer: Any = None
            failingFeedPlayer = SimpleNamespace(
                feed=lambda data, onDone=None: (_ for _ in ()).throw(OSError("device lost")),
                sync=lambda: (_ for _ in ()).throw(OSError("device lost")),
                idle=lambda: None,
                close=lambda: closedPlayers.append(failingFeedPlayer),
            )
            driver._player = failingFeedPlayer
            self.assertFalse(driver._write_pcm_to_player(b"\x01\x02"))
            self.assertIsNone(driver._current_player())
            self.assertIn(failingFeedPlayer, closedPlayers)

            failingDrainPlayer: Any = None
            failingDrainPlayer = SimpleNamespace(
                sync=lambda: (_ for _ in ()).throw(OSError("device lost")),
                idle=lambda: None,
                close=lambda: closedPlayers.append(failingDrainPlayer),
            )
            driver._player = failingDrainPlayer
            driver._sync_player()
            self.assertIsNone(driver._current_player())
            self.assertIn(failingDrainPlayer, closedPlayers)

            # 4. When audio device returns, _ensure_current_output_device recreates WavePlayer (preserving pause) and resumes speech.
            audioAvailable[0] = True
            driver._isPaused = True
            driver._ensure_current_output_device()
            self.assertEqual(1, len(createdPlayers))
            self.assertIs(createdPlayers[0], driver._current_player())
            self.assertEqual([(createdPlayers[0], True)], pauseCalls)

            driver._isPaused = False
            driver._speak_worker(
                ["Recovered."],
                "en1",
                50,
                False,
                50,
                100,
                self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN,
                threading.Event(),
            )
            self.assertEqual(["Recovered."], bridgeCalls)
            self.assertTrue(len(fedAudio) >= 1)
            self.assertEqual([], fallbacks)
            self.assertEqual(4, len(doneEvents))
        finally:
            self.synthMod.WavePlayer = originalWavePlayer
            self.synthMod.synthDoneSpeaking.notify = originalDoneNotify
            self.synthMod.synthIndexReached.notify = originalIndexNotify

    def test_set_synth_wrapper_compat_and_unpatch_restores_metadata(self) -> None:
        plugin = self.pluginMod
        synthDriverHandler = self.stubs["synthDriverHandler"]
        originalSetSynth = synthDriverHandler.setSynth
        originalWrapperName = plugin._set_synth_with_google_tts_voice_prompt.__name__
        try:
            # 1. NVDA 2026+ signature with keyword-only _leftToTry and unknown future kwargs filtered out.
            nvda2026Calls: list[tuple[Any, bool, Any]] = []

            def nvda_2026_set_synth(name: str, isFallback: bool = False, *, _leftToTry: Any = None) -> bool:
                """Set synth 2026 doc."""
                nvda2026Calls.append((name, isFallback, _leftToTry))
                return True

            synthDriverHandler.setSynth = nvda_2026_set_synth
            plugin._patch_synth_selection()
            self.assertIs(nvda_2026_set_synth, getattr(synthDriverHandler.setSynth, "__wrapped__", None))
            self.assertEqual("nvda_2026_set_synth", synthDriverHandler.setSynth.__name__)

            synthDriverHandler.setSynth("otherSynth", True, _leftToTry=["fallbackSynthA"])
            synthDriverHandler.setSynth(synthName="otherSynth", unknownFutureKw="ignored")
            self.assertEqual(
                [
                    ("otherSynth", True, ["fallbackSynthA"]),
                    ("otherSynth", False, None),
                ],
                nvda2026Calls,
            )
            plugin._unpatch_synth_selection()
            self.assertIs(nvda_2026_set_synth, synthDriverHandler.setSynth)
            self.assertEqual(originalWrapperName, plugin._set_synth_with_google_tts_voice_prompt.__name__)
            self.assertFalse(hasattr(plugin._set_synth_with_google_tts_voice_prompt, "__wrapped__"))

            # 2. Legacy NVDA 2024 signature without _leftToTry.
            nvda2024Calls: list[tuple[Any, bool]] = []

            def nvda_2024_set_synth(name: str, isFallback: bool = False) -> bool:
                nvda2024Calls.append((name, isFallback))
                return True

            synthDriverHandler.setSynth = nvda_2024_set_synth
            plugin._patch_synth_selection()
            synthDriverHandler.setSynth("fallbackSynthB", True, _leftToTry=["silentSynth"])
            self.assertEqual([("fallbackSynthB", True)], nvda2024Calls)
            plugin._unpatch_synth_selection()

            # 3. Cooperating foreign *args, **kwargs wrapper must not receive synthesized optional defaults.
            foreignCalls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

            def foreign_wrapper(*args: Any, **kwargs: Any) -> bool:
                foreignCalls.append((args, dict(kwargs)))
                return True

            synthDriverHandler.setSynth = foreign_wrapper
            plugin._patch_synth_selection()
            synthDriverHandler.setSynth("otherSynth")
            synthDriverHandler.setSynth("otherSynth", False, _leftToTry=["fallbackSynthB"])
            self.assertEqual(
                [
                    (("otherSynth",), {}),
                    (("otherSynth",), {"isFallback": False, "_leftToTry": ["fallbackSynthB"]}),
                ],
                foreignCalls,
            )
        finally:
            plugin._unpatch_synth_selection()
            synthDriverHandler.setSynth = originalSetSynth

    def test_auto_profile_wrappers_filter_kwargs_and_preserve_metadata(self) -> None:
        plugin = self.pluginMod
        speechModule = self.stubs["speech.speech"]
        shortcutKeys = self.stubs["speech.shortcutKeys"]
        sayAll = self.stubs["speech.sayAll"]
        charModeCls = self.stubs["speech.commands"].CharacterModeCommand
        fakeSynth = self._make_auto_synth(
            plugin,
            profile={"useSpellingFunctionality": True},
            supportedCommands=set(),  # CharacterModeCommand omitted -> shouldUseSpellingFunctionality must be False!
        )
        speakCalls: list[tuple[Any, Any]] = []

        def nvda_2024_speak(speechSequence: Any, symbolLevel: Any = None) -> None:
            """Original NVDA speak."""
            speakCalls.append((speechSequence, symbolLevel))

        def nvda_process_text(locale: str, text: str) -> str:
            return f"{locale}:{text}"

        def nvda_spelling(text: str, locale: str | None = None, useCharacterDescriptions: bool = False) -> Any:
            yield f"{locale}:{text}:{useCharacterDescriptions}"

        def nvda_speak_without_pauses(speechSequence: Any) -> bool:
            return bool(speechSequence)

        self.assertNotEqual(
            "self",
            next(iter(inspect.signature(plugin._filter_auto_language_speech_sequence).parameters)),
        )

        with self._auto_profile_env(
            synth=fakeSynth,
            speechConf=self._default_speech_conf(plugin),
            pluginConf={
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"en-US": {"enabled": true, "voice": "en1", "useSpellingFunctionality": true}}',
            },
            speakFn=nvda_2024_speak,
            processTextFn=nvda_process_text,
            getSpellingSpeechFn=nvda_spelling,
            speakWithoutPausesFn=nvda_speak_without_pauses,
            shouldUseSpellingFunctionalityFn=lambda: True,
        ):
            self.assertIs(nvda_2024_speak, getattr(speechModule.speak, "__wrapped__", None))
            self.assertEqual("nvda_2024_speak", speechModule.speak.__name__)
            self.assertIs(nvda_process_text, getattr(speechModule.processText, "__wrapped__", None))
            self.assertIs(nvda_spelling, getattr(speechModule.getSpellingSpeech, "__wrapped__", None))

            # Unsupported NVDA 2026+ kwargs like endsUtterance/futurePriority must be dropped.
            speechModule.speak(["hi"], symbolLevel=10, priority=2, endsUtterance=False)
            self.assertEqual([(["hi"], 10)], speakCalls)

            # CharacterModeCommand absent in synth.supportedCommands (NVDA 2027.1-dev rule).
            self.assertFalse(shortcutKeys.shouldUseSpellingFunctionality())
            fakeSynth.supportedCommands = {charModeCls}
            self.assertTrue(shortcutKeys.shouldUseSpellingFunctionality())

            # Omitted optional locale arg in getSpellingSpeech works without TypeError.
            self.assertEqual(["en:A:False"], list(speechModule.getSpellingSpeech("A")))
            self.assertTrue(sayAll.SayAllHandler.speechWithoutPausesInstance.speakWithoutPauses(["line"]))

        # Verify trailing EndUtteranceCommand remains at the very end of getSpellingSpeech / getSingleCharDescription
        # and speech.getSingleCharDescription is patched on the package level as well.
        endUtteranceCls = self.stubs["speech.commands"].EndUtteranceCommand
        speechPkg = self.stubs["speech"]

        def nvda_spelling_with_end_utterance(
            text: str, locale: str | None = None, useCharacterDescriptions: bool = False
        ) -> Any:
            yield f"{locale}:{text}"
            yield endUtteranceCls()

        def nvda_single_char_desc(char: str, locale: str | None = None) -> Any:
            yield f"desc:{locale}:{char}"
            yield endUtteranceCls()

        with self._auto_profile_env(
            synth=SimpleNamespace(
                **{
                    **fakeSynth.__dict__,
                    "_auto_language_candidates": lambda: ["en-US", "vi-VN"],
                }
            ),
            speechConf=self._default_speech_conf(plugin, autoLanguageSwitching=False),
            pluginConf={
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"en-US": {"enabled": true, "voice": "en1"}, "vi-VN": {"enabled": true, "voice": "vi1"}}',
            },
            getSpellingSpeechFn=nvda_spelling_with_end_utterance,
            getSingleCharDescriptionFn=nvda_single_char_desc,
        ):
            self.assertIs(speechModule.getSingleCharDescription, speechPkg.getSingleCharDescription)
            spelledItems = list(speechPkg.getSpellingSpeech("A"))
            self.assertIsInstance(spelledItems[-1], endUtteranceCls)
            self.assertIsInstance(spelledItems[-2], plugin._GoogleTtsProfileLangCommand)
            self.assertIsNone(spelledItems[-2].language)

            charDescItems = list(speechPkg.getSingleCharDescription("A"))
            self.assertIsInstance(charDescItems[-1], endUtteranceCls)
            self.assertIsInstance(charDescItems[-2], plugin._GoogleTtsProfileLangCommand)
            self.assertIsNone(charDescItems[-2].language)

            # Verify _google_lang_change_command(None) resets inSpellingSequence in _filter_auto_language_speech_sequence.
            filteredSeq = plugin._filter_auto_language_speech_sequence(
                [
                    plugin._google_lang_change_command("vi-VN", spelling=True),
                    "A",
                    plugin._google_lang_change_command(None),
                    "Hello world",
                ]
            )
            self.assertIn("Hello world", [item for item in filteredSeq if isinstance(item, str)])

        # Verify SynthDriver._feed_silence disables WASAPI leading-silence trimming before feeding silence bytes.
        trimCalls: list[tuple[str, Any]] = []
        fakePlayer = self._make_fake_player(
            startTrimmingLeadingSilence=lambda trim: trimCalls.append(("trim", trim)),
            feed=lambda data: trimCalls.append(("feed", len(data))),
        )
        driver = self._make_real_driver(player=fakePlayer)
        driver._feed_silence(50)
        self.assertEqual("trim", trimCalls[0][0])
        self.assertIs(False, trimCalls[0][1])
        self.assertEqual("feed", trimCalls[1][0])

    def test_global_plugin_terminate_compat_and_post_nvda_startup_compat(self) -> None:
        plugin = self.pluginMod
        basePluginCls = self.stubs["globalPluginHandler"].GlobalPlugin
        startupRegistrar = _FakeHandlerRegistrar(weak=False)
        registeredHandlers = startupRegistrar._handlers
        fakeCore = ModuleType("core")
        fakeCore.postNvdaStartup = startupRegistrar  # type: ignore[attr-defined]
        fakeStandby = SimpleNamespace(
            initialize=lambda: None,
            terminate=lambda: None,
            note_synth_active=lambda: None,
            refresh_async=lambda *a, **k: None,
        )
        fakeUpdater = SimpleNamespace(cleanup_update_files=lambda: None)
        fakeUpdateGui = SimpleNamespace(start_automatic_update_check=lambda: None)
        terminateCalls: list[str] = []
        originalBaseTerminate = basePluginCls.terminate
        try:
            basePluginCls.terminate = lambda self_arg: terminateCalls.append("zero_arg_terminate")  # type: ignore[method-assign]
            with (
                mock.patch.dict(sys.modules, {"core": fakeCore}),
                mock.patch.object(plugin, "standby", fakeStandby),
                mock.patch.object(plugin, "updater", fakeUpdater),
                mock.patch.object(plugin, "updateGui", fakeUpdateGui),
            ):
                gp = None
                try:
                    gp = plugin.GlobalPlugin()
                    self.assertEqual([gp._on_post_nvda_startup], registeredHandlers)
                    gp._on_post_nvda_startup("extraArg", futureFlag=True)
                finally:
                    if gp is not None:
                        gp.terminate("unexpectedArg", futureKw=1)
                    else:
                        plugin._unpatch_synth_selection()
                        plugin._unpatch_read_only_text_setting()
                        plugin._unpatch_voice_dictionary_dialog()
                        plugin._unpatch_google_tts_voice_dictionary_loading()
                        plugin._unregister_auto_language_speech_filter()
                        plugin._unpatch_auto_language_voice_dictionary()
                self.assertEqual(["zero_arg_terminate"], terminateCalls)
                self.assertEqual([], registeredHandlers)
        finally:
            basePluginCls.terminate = originalBaseTerminate  # type: ignore[method-assign]

    def test_settings_panel_compat_and_missing_layout_event_fallback(self) -> None:
        settingsMod = self.pluginMod.settings
        config = self.stubs["config"]
        synthDriverHandler = self.stubs["synthDriverHandler"]
        globalVars = self.stubs["globalVars"]
        panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        focused = []
        panel.runtimeChoice = SimpleNamespace(SetFocus=lambda: focused.append("focused"))
        panel.postInit("extraArg", futureKw=True)
        self.assertEqual(["focused"], focused)

        layoutCalls: list[str] = []
        panel._settingsSizer = SimpleNamespace(Layout=lambda: layoutCalls.append("sizer"))
        panel.Layout = lambda: layoutCalls.append("panel")
        # Removing _sendLayoutUpdatedEvent simulates legacy or stripped SettingsPanel implementations.
        if hasattr(panel, "_sendLayoutUpdatedEvent"):
            delattr(panel, "_sendLayoutUpdatedEvent")
        panel._refresh_settings_layout()
        self.assertEqual(["sizer", "panel"], layoutCalls)

        statusValues: list[str] = []
        buttonEnabled: list[bool] = []
        panel.autoUpdateCheck = SimpleNamespace(GetValue=lambda: True)
        panel.updateFeatureStatusText = SimpleNamespace(
            SetValue=statusValues.append,
            HasFocus=lambda: False,
            SetFocus=lambda: None,
        )
        panel.checkUpdatesButton = SimpleNamespace(
            HasFocus=lambda: False,
            Enable=buttonEnabled.append,
            IsEnabled=lambda: True,
            IsShown=lambda: True,
            SetFocus=lambda: None,
        )
        panel._restoreFocusAfterUpdateCheck = False
        with mock.patch.object(settingsMod, "resize_read_only_text_for_content"):
            panel._refresh_update_controls("unexpectedArg", futureKw=True)
        self.assertTrue(statusValues)
        self.assertTrue(buttonEnabled)

        # Verify _refresh_synth_settings_ring handles both zero-arg and one-arg loadSettings.
        originalGetSynth = synthDriverHandler.getSynth
        originalRing = getattr(globalVars, "settingsRing", None)
        loadCalls: list[Any] = []
        ringCalls: list[Any] = []
        fakeSynth = SimpleNamespace(
            name=self.pluginMod.SYNTH_NAME,
            loadSettings=lambda: loadCalls.append("zero"),
            _reload_voice_dict=lambda: loadCalls.append("reloaded_dict"),
            _warm_current_voice_async=lambda: None,
        )
        synthDriverHandler.getSynth = lambda: fakeSynth
        globalVars.settingsRing = SimpleNamespace(updateSupportedSettings=lambda s: ringCalls.append(s))
        originalConfSection = config.conf.get(self.pluginMod.CONFIG_SECTION)
        try:
            config.conf[self.pluginMod.CONFIG_SECTION] = {}
            panel._refresh_synth_settings_ring(reloadSpeechSettings=True)
            self.assertEqual(["zero", "reloaded_dict"], loadCalls)
            self.assertEqual([fakeSynth], ringCalls)

            loadCalls.clear()
            fakeSynth.loadSettings = lambda onlyChanged=False: loadCalls.append(("one", onlyChanged))
            panel._refresh_synth_settings_ring(reloadSpeechSettings=True)
            self.assertEqual([("one", True), "reloaded_dict"], loadCalls)
        finally:
            synthDriverHandler.getSynth = originalGetSynth
            globalVars.settingsRing = originalRing
            if originalConfSection is None:
                config.conf.pop(self.pluginMod.CONFIG_SECTION, None)
            else:
                config.conf[self.pluginMod.CONFIG_SECTION] = originalConfSection

    def test_donate_button_and_dialog_behavior(self) -> None:
        settingsMod = self.pluginMod.settings
        uiUtils = self.pluginMod.uiUtils
        wxMod = self.stubs["wx"]
        guiMod = self.stubs["gui"]
        globalVars = self.stubs["globalVars"]

        # 1. GoogleTtsSettingsPanel.makeSettings adds donateButton wired to on_donate,
        # and on_donate forwards extra NVDA args to show_donate_dialog(panel).
        class _FakeControl:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.args = args
                self.kwargs = kwargs
                self.label = str(kwargs.get("label", ""))
                self.value = kwargs.get("value", kwargs.get("initial", 0))
                self.bindings: dict[Any, Any] = {}
                self.enabled = True
                self.focused = False
                self.selection = -1
                self.choices = list(kwargs.get("choices", []))
                self.name = ""

            def Bind(self, event: Any, handler: Any) -> None:
                self.bindings[event] = handler

            def SetName(self, name: str) -> None:
                self.name = name

            def SetSelection(self, idx: int) -> None:
                self.selection = idx

            def GetSelection(self) -> int:
                return self.selection

            def SetValue(self, val: Any) -> None:
                self.value = val

            def GetValue(self) -> Any:
                return self.value

            def Clear(self) -> None:
                self.choices.clear()

            def Append(self, item: str) -> None:
                self.choices.append(item)

            def Enable(self, enabled: bool = True) -> None:
                self.enabled = bool(enabled)

            def HasFocus(self) -> bool:
                return self.focused

            def SetFocus(self) -> None:
                self.focused = True

            def GetContainingSizer(self) -> None:
                return None

            def GetMin(self) -> int:
                return int(self.kwargs.get("minValue", 0))

            def GetMax(self) -> int:
                return int(self.kwargs.get("maxValue", 100))

            def InvalidateBestSize(self) -> None:
                pass

            def SetMinSize(self, _size: Any) -> None:
                pass

            def GetTextExtent(self, text: str) -> tuple[int, int]:
                return (len(text) * 8, 16)

            def GetCharHeight(self) -> int:
                return 16

        class _FakeSizer:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.items: list[Any] = []
                self.box = _FakeControl(label=str(kwargs.get("label", "")))

            def GetStaticBox(self) -> Any:
                return self.box

            def Add(self, item: Any, *args: Any, **kwargs: Any) -> None:
                self.items.append(item)

            def Show(self, *args: Any, **kwargs: Any) -> None:
                pass

            def Layout(self) -> None:
                pass

            def Fit(self, _win: Any) -> None:
                pass

        class _FakeBoxSizerHelper:
            def __init__(self, parent: Any, sizer: Any = None) -> None:
                self.parent = parent
                self.sizer = sizer
                self.controls: list[Any] = []

            def addItem(self, item: Any, **kwargs: Any) -> Any:
                self.controls.append(item)
                return item

            def addLabeledControl(self, labelText: str, wxCtrlClass: Any, **kwargs: Any) -> Any:
                ctrl = wxCtrlClass(self.parent, **kwargs)
                self.controls.append((labelText, ctrl))
                return ctrl

        panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        panel.Layout = lambda: None
        panel.Bind = lambda *a, **k: None
        panel._installed_speakers_by_language = lambda: OrderedDict()
        panel._current_speech_defaults = lambda: {
            "voice": "",
            "rate": 50,
            "rateBoost": False,
            "pitch": 50,
            "volume": 100,
            "capPitchChange": 30,
            "sayCapForCapitals": False,
            "beepForCapitals": False,
            "useSpellingFunctionality": True,
        }
        donateCalls: list[Any] = []
        with (
            mock.patch.object(
                settingsMod.browserBridge,
                "browser_runtime_snapshot",
                return_value={
                    "selectedRuntime": "edge",
                    "availability": {"edge": True, "chrome": False, "brave": False},
                    "executableAvailability": {"edge": True, "chrome": False, "brave": False},
                    "edgeWebView2Available": True,
                    "effectiveRuntime": "edge",
                },
            ),
            mock.patch.object(wxMod, "BoxSizer", _FakeSizer, create=True),
            mock.patch.object(wxMod, "StaticBoxSizer", _FakeSizer, create=True),
            mock.patch.object(wxMod, "Choice", _FakeControl, create=True),
            mock.patch.object(wxMod, "TextCtrl", _FakeControl, create=True),
            mock.patch.object(wxMod, "CheckBox", _FakeControl, create=True),
            mock.patch.object(wxMod, "Slider", _FakeControl, create=True),
            mock.patch.object(wxMod, "Button", _FakeControl, create=True),
            mock.patch.object(settingsMod.guiHelper, "BoxSizerHelper", _FakeBoxSizerHelper, create=True),
            mock.patch.object(settingsMod.nvdaControls, "SelectOnFocusSpinCtrl", _FakeControl, create=True),
            mock.patch.object(settingsMod, "show_donate_dialog", side_effect=lambda p: donateCalls.append(p)),
        ):
            try:
                panel.makeSettings(_FakeSizer())
                self.assertEqual("&Donate...", panel.donateButton.label)
                self.assertIn(wxMod.EVT_BUTTON, panel.donateButton.bindings)
                panel.donateButton.bindings[wxMod.EVT_BUTTON](None)
                panel.on_donate("extraArg", futureFlag=True)
            finally:
                panel._on_destroy(SimpleNamespace(GetEventObject=lambda: panel, Skip=lambda: None))
        self.assertEqual([panel, panel], donateCalls)

        # 2. Test show_donate_dialog UI structure, clipboard copy, open link, re-entrancy, and secure mode.
        createdDialogs: list[Any] = []

        showModalHandlers: list[Any] = [lambda _dlg: None]

        class _FakeDialog:
            def __init__(self, parent: Any = None, title: str = "", *args: Any, **kwargs: Any) -> None:
                self.parent = parent
                self.title = title
                self.texts: list[Any] = []
                self.buttons: list[Any] = []
                self.escapeId: int | None = None
                self.modalResult: int | None = None
                self.destroyed = False
                createdDialogs.append(self)

            def SetSizerAndFit(self, sizer: Any) -> None:
                self.sizer = sizer

            def SetEscapeId(self, escapeId: int) -> None:
                self.escapeId = escapeId

            def FromDIP(self, value: int) -> int:
                return value

            def EndModal(self, code: int) -> None:
                self.modalResult = code

            def ShowModal(self) -> int:
                showModalHandlers[0](self)
                return wxMod.ID_CANCEL if self.modalResult is None else self.modalResult

            def Destroy(self) -> None:
                self.destroyed = True

        class _FakeStaticText:
            def __init__(self, parent: Any, label: str = "", *args: Any, **kwargs: Any) -> None:
                self.parent = parent
                self.label = label
                self.wrappedAt: int | None = None
                if hasattr(parent, "texts"):
                    parent.texts.append(self)

            def Wrap(self, width: int) -> None:
                self.wrappedAt = width

        class _FakeButton:
            def __init__(self, parent: Any, id: int = -1, label: str = "", *args: Any, **kwargs: Any) -> None:
                self.parent = parent
                self.id = id
                self.label = label
                self.defaulted = False
                self.bindings: dict[Any, Any] = {}
                if hasattr(parent, "buttons"):
                    parent.buttons.append(self)

            def SetDefault(self) -> None:
                self.defaulted = True

            def Bind(self, event: Any, handler: Any) -> None:
                self.bindings[event] = handler

        class _FakeTextDataObject:
            def __init__(self, text: str) -> None:
                self.text = text

        class _FakeClipboard:
            def __init__(self) -> None:
                self.openShouldSucceed = True
                self.copied: str | None = None
                self.closed = False
                self.flushed = False

            def Open(self) -> bool:
                self.closed = False
                return self.openShouldSucceed

            def SetData(self, dataObj: _FakeTextDataObject) -> bool:
                self.copied = dataObj.text
                return True

            def Flush(self) -> None:
                self.flushed = True

            def Close(self) -> None:
                self.closed = True

        fakeClipboard = _FakeClipboard()
        openedUrls: list[tuple[str, int]] = []
        popupLog: list[str] = []
        msgBoxes: list[tuple[str, str, int, Any]] = []
        fakeMainFrame = SimpleNamespace(
            IsBeingDeleted=lambda: False,
            GetId=lambda: 1,
            prePopup=lambda: popupLog.append("pre"),
            postPopup=lambda: popupLog.append("post"),
        )
        fakeSettingsDialog = SimpleNamespace(IsBeingDeleted=lambda: False, GetId=lambda: 2)
        fakePanelParent = SimpleNamespace(
            IsBeingDeleted=lambda: False,
            GetId=lambda: 3,
            GetTopLevelParent=lambda: fakeSettingsDialog,
        )

        def _record_open_url(url: str, new: int = 0) -> bool:
            openedUrls.append((url, new))
            return True

        def _record_msg_box(msg: str, cap: str, style: int, parent: Any) -> int:
            msgBoxes.append((msg, cap, style, parent))
            return int(wxMod.OK)

        origPrePopup = guiMod.mainFrame.prePopup
        origPostPopup = guiMod.mainFrame.postPopup
        origMainFrame = guiMod.mainFrame
        try:
            guiMod.mainFrame = fakeMainFrame  # type: ignore[attr-defined]

            with (
                mock.patch.object(wxMod, "Dialog", _FakeDialog, create=True),
                mock.patch.object(wxMod, "BoxSizer", _FakeSizer, create=True),
                mock.patch.object(wxMod, "StaticText", _FakeStaticText, create=True),
                mock.patch.object(wxMod, "TextCtrl", _FakeControl, create=True),
                mock.patch.object(wxMod, "Button", _FakeButton, create=True),
                mock.patch.object(wxMod, "TheClipboard", fakeClipboard, create=True),
                mock.patch.object(wxMod, "TextDataObject", _FakeTextDataObject, create=True),
                mock.patch.object(uiUtils.webbrowser, "open", side_effect=_record_open_url),
                mock.patch.object(uiUtils, "show_message_box", side_effect=_record_msg_box),
            ):
                # Secure mode blocks dialog display completely.
                globalVars.appArgs.secure = True  # type: ignore[attr-defined]
                uiUtils.show_donate_dialog(fakePanelParent)
                self.assertEqual([], createdDialogs)
                globalVars.appArgs.secure = False  # type: ignore[attr-defined]

                # Open PayPal button opens PAYPAL_DONATE_URL after closing dialog,
                # skips mainFrame prePopup/postPopup under SettingsDialog, and blocks re-entrant calls.
                reentrantAttempted = False

                def _open_paypal_and_check_reentrancy(dlg: _FakeDialog) -> None:
                    nonlocal reentrantAttempted
                    uiUtils.show_donate_dialog(fakePanelParent)
                    reentrantAttempted = True
                    dlg.buttons[0].bindings[wxMod.EVT_BUTTON](None)

                showModalHandlers[0] = _open_paypal_and_check_reentrancy
                uiUtils.show_donate_dialog(fakePanelParent)
                self.assertTrue(reentrantAttempted)
                self.assertEqual(1, len(createdDialogs))
                dlg1 = createdDialogs[0]
                self.assertIs(fakeSettingsDialog, dlg1.parent)
                self.assertEqual([], popupLog)
                self.assertEqual("Donate to Google TTS For NVDA", dlg1.title)
                self.assertEqual(wxMod.ID_CANCEL, dlg1.escapeId)
                self.assertIn("PayPal", dlg1.texts[0].label)
                self.assertIn(uiUtils.DONATE_TRANSFER_MEMO, dlg1.texts[0].label)
                self.assertEqual(520, dlg1.texts[0].wrappedAt)
                self.assertEqual(
                    ["Open &PayPal link", "&View payment methods", "&Close"],
                    [b.label for b in dlg1.buttons],
                )
                self.assertTrue(dlg1.buttons[0].defaulted)
                self.assertEqual(wxMod.ID_CANCEL, dlg1.buttons[2].id)
                self.assertTrue(dlg1.destroyed)
                self.assertEqual([(uiUtils.PAYPAL_DONATE_URL, 2)], openedUrls)
                self.assertEqual([], msgBoxes)

                # Standalone call wraps mainFrame with prePopup/postPopup; Cancel does not open any URL.
                openedUrls.clear()
                createdDialogs.clear()
                showModalHandlers[0] = lambda dlg: dlg.buttons[2].bindings[wxMod.EVT_BUTTON](None)
                uiUtils.show_donate_dialog()
                self.assertEqual(["pre", "post"], popupLog)
                self.assertIs(fakeMainFrame, createdDialogs[0].parent)
                self.assertTrue(createdDialogs[0].destroyed)
                self.assertEqual([], openedUrls)

                # Clicking Open payment methods page closes modal then opens DONATE.md URL.
                createdDialogs.clear()
                popupLog.clear()
                showModalHandlers[0] = lambda dlg: dlg.buttons[1].bindings[wxMod.EVT_BUTTON](None)
                uiUtils.show_donate_dialog()
                self.assertEqual(["pre", "post"], popupLog)
                self.assertTrue(createdDialogs[0].destroyed)
                self.assertEqual([(uiUtils.DONATE_DOC_URL, 2)], openedUrls)

                # If webbrowser.open returns False, open_web_url falls back to manual URL dialog
                # and delegates from plugin._open_web_url.
                openedUrls.clear()
                createdDialogs.clear()
                fakeClipboard.openShouldSucceed = True
                fakeClipboard.copied = None
                msgBoxes.clear()

                def _copy_and_close_manual_url(dlg: _FakeDialog) -> None:
                    dlg.buttons[0].bindings[wxMod.EVT_BUTTON](None)
                    self.assertTrue(fakeClipboard.closed)
                    dlg.buttons[1].bindings[wxMod.EVT_BUTTON](None)

                showModalHandlers[0] = _copy_and_close_manual_url
                with (
                    mock.patch.object(uiUtils.webbrowser, "open", return_value=False),
                    mock.patch.object(guiMod.guiHelper, "BoxSizerHelper", _FakeBoxSizerHelper, create=True),
                ):
                    self.pluginMod._open_web_url(uiUtils.DONATE_DOC_URL)
                self.assertEqual(1, len(createdDialogs))
                self.assertEqual(uiUtils.DONATE_DOC_URL, fakeClipboard.copied)
                self.assertEqual(1, len(msgBoxes))
        finally:
            guiMod.mainFrame = origMainFrame  # type: ignore[attr-defined]
            guiMod.mainFrame.prePopup = origPrePopup  # type: ignore[attr-defined]
            guiMod.mainFrame.postPopup = origPostPopup  # type: ignore[attr-defined]
            globalVars.appArgs.secure = False  # type: ignore[attr-defined]
            uiUtils._donateDialogActive = False

    def test_voice_manager_confirm_dialogs_accept_yes_and_id_yes(self) -> None:
        voiceManagerMod = self.pluginMod.voiceManager
        wxMod = self.stubs["wx"]
        guiMod = self.stubs["gui"]
        originalMsgBox = guiMod.messageBox
        dialog = voiceManagerMod.VoiceManagerDialog.__new__(voiceManagerMod.VoiceManagerDialog)
        dialog._package_list_text = lambda pkgs: "English (US)"
        pkg = SimpleNamespace(id="en-us")
        try:
            with mock.patch.dict(sys.modules, {"gui": guiMod}):
                for returnVal, expected in ((wxMod.YES, True), (wxMod.ID_YES, True), (wxMod.NO, False)):
                    guiMod.messageBox = lambda *a, _rv=returnVal, **k: _rv
                    self.assertEqual(expected, dialog._confirm_remove_last_inactive_voice([pkg]))
                    self.assertEqual(expected, dialog._confirm_remove_last_active_voice([pkg]))
        finally:
            guiMod.messageBox = originalMsgBox

    def test_show_message_box_nvda_2024_through_main_and_thread_marshalling(self) -> None:
        uiUtils = self.pluginMod.uiUtils
        wxMod = self.stubs["wx"]
        guiMod = self.stubs["gui"]

        _FakeDefaultButton = _make_default_message_buttons()
        dialogCalls: list[dict[str, Any]] = []
        legacyMsgBoxCalls: list[tuple[Any, ...]] = []

        class _FakeMessageDialog:
            modalResult = _FakeReturnCode.YES

            def __init__(self, parent: Any, message: str, *, title: str, dialogType: Any, buttons: Any) -> None:
                dialogCalls.append(
                    {
                        "onMain": wxMod.IsMainThread(),
                        "parent": parent,
                        "message": message,
                        "title": title,
                        "dialogType": dialogType,
                        "buttons": buttons,
                    }
                )

            def ShowModal(self) -> Any:
                return self.modalResult

        originalIsMainThread = wxMod.IsMainThread
        originalGuiMessage = getattr(guiMod, "message", None)
        originalGuiMessageBox = guiMod.messageBox
        originalWxCallOnMainHelper = getattr(guiMod.guiHelper, "wxCallOnMain", None)
        originalMainFrame = guiMod.mainFrame
        fakeCore = ModuleType("core")
        fakeCore._hasShutdownBeenTriggered = False  # type: ignore[attr-defined]
        try:
            with mock.patch.dict(sys.modules, {"gui": guiMod, "core": fakeCore}):
                # 1. NVDA 2025.3+ on main thread with dead preferred parent -> falls back to live mainFrame.
                messageMod = ModuleType("gui.message")
                messageMod.MessageDialog = _FakeMessageDialog  # type: ignore[attr-defined]
                messageMod.DialogType = _FakeDialogType  # type: ignore[attr-defined]
                messageMod.DefaultButton = _FakeDefaultButton  # type: ignore[attr-defined]
                messageMod.ReturnCode = _FakeReturnCode  # type: ignore[attr-defined]

                def _legacy_message_box(*args: Any, **kwargs: Any) -> int:
                    legacyMsgBoxCalls.append(args)
                    return int(wxMod.CANCEL)

                messageMod.messageBox = _legacy_message_box  # type: ignore[attr-defined]
                marshalledViaMessage: list[str] = []

                def _marshal_via_message(fn: Any) -> Any:
                    marshalledViaMessage.append("message")
                    return fn()

                messageMod.wxCallOnMain = _marshal_via_message  # type: ignore[attr-defined]
                guiMod.message = messageMod  # type: ignore[attr-defined]
                guiMod.messageBox = messageMod.messageBox  # type: ignore[attr-defined]

                deadParent = SimpleNamespace(IsBeingDeleted=lambda: True)
                liveMainFrame = SimpleNamespace(IsBeingDeleted=lambda: False, GetId=lambda: 1)
                guiMod.mainFrame = liveMainFrame  # type: ignore[attr-defined]

                wxMod.IsMainThread = lambda: True  # type: ignore[attr-defined]
                res = uiUtils.show_message_box(
                    "Question?",
                    "Caption",
                    wxMod.YES_NO | wxMod.NO_DEFAULT | wxMod.CANCEL | wxMod.HELP | wxMod.ICON_WARNING,
                    parent=deadParent,
                )
                self.assertEqual(wxMod.YES, res)
                self.assertEqual(1, len(dialogCalls))
                self.assertIs(liveMainFrame, dialogCalls[0]["parent"])
                self.assertEqual(_FakeDialogType.WARNING, dialogCalls[0]["dialogType"])
                self.assertTrue(any(b.label == "NO" and b.defaultFocus for b in dialogCalls[0]["buttons"]))
                self.assertTrue(any(b.label == "HELP" for b in dialogCalls[0]["buttons"]))

                # 2. Off-main thread marshals through gui.message.wxCallOnMain.
                wxMod.IsMainThread = lambda: False  # type: ignore[attr-defined]
                _FakeMessageDialog.modalResult = _FakeReturnCode.CANCEL
                res2 = uiUtils.show_message_box("Worker msg", "Caption", wxMod.OK)
                self.assertEqual(wxMod.CANCEL, res2)
                self.assertEqual(["message"], marshalledViaMessage)

                # 3. Off-main thread falls back to gui.guiHelper.wxCallOnMain if gui.message lacks it.
                marshalledViaHelper: list[str] = []
                delattr(messageMod, "wxCallOnMain")

                def _marshal_via_helper(fn: Any) -> Any:
                    marshalledViaHelper.append("helper")
                    return fn()

                guiMod.guiHelper.wxCallOnMain = _marshal_via_helper  # type: ignore[attr-defined]
                _FakeMessageDialog.modalResult = _FakeReturnCode.NO
                res3 = uiUtils.show_message_box("Worker msg 2", "Caption", wxMod.YES_NO)
                self.assertEqual(wxMod.NO, res3)
                self.assertEqual(["helper"], marshalledViaHelper)

                # 4. Off-main thread without any wxCallOnMain falls back to gui.messageBox rather than MessageDialog.
                delattr(guiMod.guiHelper, "wxCallOnMain")
                dialogCalls.clear()
                legacyMsgBoxCalls.clear()
                res4 = uiUtils.show_message_box("No marshal", "Caption", wxMod.OK)
                self.assertEqual(wxMod.CANCEL, res4)
                self.assertEqual([], dialogCalls)
                self.assertEqual(1, len(legacyMsgBoxCalls))

                # 5. Legacy NVDA 2024 without MessageDialog uses gui.messageBox directly.
                wxMod.IsMainThread = lambda: True  # type: ignore[attr-defined]
                delattr(guiMod, "message")
                legacyMsgBoxCalls.clear()
                res5 = uiUtils.show_message_box("Legacy", "Caption", wxMod.OK)
                self.assertEqual(wxMod.CANCEL, res5)
                self.assertEqual(1, len(legacyMsgBoxCalls))

                # 6. Shutdown triggered short-circuits to wx.CANCEL without displaying any dialog.
                fakeCore._hasShutdownBeenTriggered = True  # type: ignore[attr-defined]
                legacyMsgBoxCalls.clear()
                self.assertEqual(wxMod.CANCEL, uiUtils.show_message_box("Shutting down", "Caption", wxMod.OK))
                self.assertEqual([], legacyMsgBoxCalls)

                # 7. synthDrivers._show_message_box fallback obeys the same off-main-thread marshalling & fallback rules.
                fakeCore._hasShutdownBeenTriggered = False  # type: ignore[attr-defined]
                guiMod.message = messageMod  # type: ignore[attr-defined]
                with mock.patch.dict(sys.modules, {"globalPlugins.googleTtsForNvda.uiUtils": None}):
                    wxMod.IsMainThread = lambda: False  # type: ignore[attr-defined]
                    legacyMsgBoxCalls.clear()
                    dialogCalls.clear()
                    self.assertEqual(
                        wxMod.CANCEL, self.synthMod._show_message_box("Driver no marshal", "Cap", wxMod.OK)
                    )
                    self.assertEqual(1, len(legacyMsgBoxCalls))

                    helperCalls: list[str] = []

                    def _driver_marshal_via_helper(fn: Any) -> Any:
                        helperCalls.append("driverHelper")
                        return fn()

                    guiMod.guiHelper.wxCallOnMain = _driver_marshal_via_helper  # type: ignore[attr-defined]
                    _FakeMessageDialog.modalResult = _FakeReturnCode.YES
                    resDriver = self.synthMod._show_message_box(
                        "Driver marshalled",
                        "Cap",
                        wxMod.YES_NO | wxMod.HELP,
                        parent=SimpleNamespace(GetId=lambda: (_ for _ in ()).throw(RuntimeError("deleted"))),
                    )
                    self.assertEqual(wxMod.YES, resDriver)
                    self.assertEqual(["driverHelper"], helperCalls)
                    self.assertIs(liveMainFrame, dialogCalls[0]["parent"])
        finally:
            wxMod.IsMainThread = originalIsMainThread
            guiMod.messageBox = originalGuiMessageBox
            guiMod.mainFrame = originalMainFrame
            if originalGuiMessage is None:
                with contextlib.suppress(AttributeError):
                    delattr(guiMod, "message")
            else:
                guiMod.message = originalGuiMessage  # type: ignore[attr-defined]
            if originalWxCallOnMainHelper is None:
                with contextlib.suppress(AttributeError):
                    delattr(guiMod.guiHelper, "wxCallOnMain")
            else:
                guiMod.guiHelper.wxCallOnMain = originalWxCallOnMainHelper  # type: ignore[attr-defined]

    def test_is_windows_store_nvda_handles_missing_is_appx_attribute(self) -> None:
        config = self.stubs["config"]
        hadAttr = hasattr(config, "isAppX")
        prevVal = getattr(config, "isAppX", None)
        try:
            with contextlib.suppress(AttributeError):
                delattr(config, "isAppX")
            with mock.patch.dict(sys.modules, {"config": config}):
                self.assertFalse(self.pluginMod.uiUtils.is_windows_store_nvda())
                config.isAppX = True  # type: ignore[attr-defined]
                self.assertTrue(self.pluginMod.uiUtils.is_windows_store_nvda())
        finally:
            if hadAttr:
                config.isAppX = prevVal  # type: ignore[attr-defined]
            else:
                with contextlib.suppress(AttributeError):
                    delattr(config, "isAppX")

    def test_load_settings_reloads_voice_dict_and_voice_for_language_empty_catalog(self) -> None:
        driver = self.synthMod.SynthDriver.__new__(self.synthMod.SynthDriver)
        driver._speakersByLanguage = {}
        driver._variantsByLanguage = {}
        driver._availableVoices = {}
        driver._availableLanguages = set()
        driver.catalog = SimpleNamespace(
            speakers=[],
            speaker_for_voice=lambda v: (_ for _ in ()).throw(KeyError(v)),
            language_for_voice=lambda v: (_ for _ in ()).throw(KeyError(v)),
        )
        driver._SynthDriver__voice = ""
        driver._SynthDriver__variant = ""

        # Empty catalog and missing fallback must return "" rather than raising KeyError.
        self.assertEqual("", driver._voice_for_language("fr-FR", "missing-voice"))

        reloadCalls: list[bool] = []
        driver._reload_voice_dict = lambda: reloadCalls.append(True)
        driver._ensure_config_compat = lambda: None
        driver.loadSettings(onlyChanged=True)
        self.assertEqual([True], reloadCalls)

    def test_open_voice_manager_and_settings_respect_secure_mode_and_dead_dialog(self) -> None:
        plugin = self.pluginMod
        globalVars = self.stubs["globalVars"]
        guiMod = self.stubs["gui"]
        originalSecure = globalVars.appArgs.secure
        originalPopup = guiMod.mainFrame.popupSettingsDialog
        originalDialogRef = plugin._dialog
        popupCalls: list[Any] = []
        createdDialogs: list[Any] = []

        class _FakeVoiceManagerDialog:
            def __init__(self, parent: Any, onDestroy: Any, initialPage: str = "installed") -> None:
                self.parent = parent
                self.onDestroy = onDestroy
                self.initialPage = initialPage
                self.shown = False
                createdDialogs.append(self)

            def Show(self) -> None:
                self.shown = True

            def Destroy(self) -> None:
                self.shown = False

        try:
            guiMod.mainFrame.popupSettingsDialog = lambda *a, **k: popupCalls.append(a)
            with mock.patch.object(plugin, "VoiceManagerDialog", _FakeVoiceManagerDialog):
                globalVars.appArgs.secure = True
                plugin._open_voice_manager()
                plugin._open_google_tts_settings()
                self.assertEqual([], createdDialogs)
                self.assertEqual([], popupCalls)

                # Dead dialog reference in normal mode must be cleared and replaced by a new live instance.
                globalVars.appArgs.secure = False
                plugin._dialog = SimpleNamespace(IsBeingDeleted=lambda: True)
                plugin._open_voice_manager(initialPage="download")
                self.assertEqual(1, len(createdDialogs))
                self.assertEqual("download", createdDialogs[0].initialPage)
                self.assertTrue(createdDialogs[0].shown)

                plugin._open_google_tts_settings()
                self.assertEqual(1, len(popupCalls))
        finally:
            plugin._close_voice_manager()
            plugin._dialog = originalDialogRef
            globalVars.appArgs.secure = originalSecure
            guiMod.mainFrame.popupSettingsDialog = originalPopup

    def test_spelling_overlay_partial_config_and_nvda_2026_five_arg_signature(self) -> None:
        plugin = self.pluginMod
        config = self.stubs["config"]
        speechModule = self.stubs["speech.speech"]
        fakeSynth = self._make_auto_synth(plugin, profile={"capPitchChange": 60})
        seenConfigs: list[dict[str, Any]] = []
        spellingKwargs: list[tuple[bool, bool]] = []

        def nvda_2026_spelling(
            text: str,
            locale: str | None = None,
            useCharacterDescriptions: bool = False,
            endsUtterance: bool = True,
            useCharMode: bool = True,
        ) -> Any:
            seenConfigs.append(dict(config.conf["speech"][plugin.SYNTH_NAME]))
            spellingKwargs.append((endsUtterance, useCharMode))
            yield f"{text}:{endsUtterance}:{useCharMode}"

        def nvda_single_char(text: str, locale: str | None = None) -> Any:
            seenConfigs.append(dict(config.conf["speech"][plugin.SYNTH_NAME]))
            yield text

        # Partial config missing optional character keys (sayCapForCapitals, beepForCapitals, useSpellingFunctionality).
        with self._auto_profile_env(
            synth=fakeSynth,
            speechConf={plugin.SYNTH_NAME: {"capPitchChange": 25}},
            pluginConf={
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"en-US": {"enabled": true, "voice": "en1", "capPitchChange": 60}}',
            },
            getSpellingSpeechFn=nvda_2026_spelling,
            getSingleCharDescriptionFn=nvda_single_char,
        ):
            gen = speechModule.getSpellingSpeech("A", locale="en-US", endsUtterance=False, useCharMode=False)
            self.assertEqual(["A:False:False"], list(gen))
            self.assertEqual([(False, False)], spellingKwargs)
            self.assertEqual(60, seenConfigs[0]["capPitchChange"])
            self.assertFalse(seenConfigs[0]["sayCapForCapitals"])
            self.assertEqual({"capPitchChange": 25}, config.conf["speech"][plugin.SYNTH_NAME])

            genChar = speechModule.getSingleCharDescription("B", locale="en-US")
            self.assertEqual(["B"], list(genChar))
            self.assertEqual({"capPitchChange": 25}, config.conf["speech"][plugin.SYNTH_NAME])

    def test_voice_manager_user_friendly_error_handles_http_exception(self) -> None:
        import http.client

        dialog = self.pluginMod.voiceManager.VoiceManagerDialog.__new__(self.pluginMod.voiceManager.VoiceManagerDialog)
        message = dialog._user_friendly_error_message(http.client.IncompleteRead(b"part"))
        self.assertIn("internet connection", message.lower())
        voicePackageErrorCls = self.pluginMod.voice_store.VoicePackageError
        self.assertEqual(
            "Translated package error",
            dialog._user_friendly_error_message(voicePackageErrorCls("Translated package error")),
        )
        self.assertEqual(
            "An unexpected error occurred while managing voice packages.",
            dialog._user_friendly_error_message(ValueError("raw internal trace")),
        )
        self.assertEqual(
            "An unexpected error occurred while managing voice packages.",
            dialog._user_friendly_error_message(RuntimeError("raw internal bug")),
        )

    def test_fatal_fallback_extraction_debounce_and_speech_loop_resilience(self) -> None:
        synthDriverHandler = self.stubs["synthDriverHandler"]
        uiUtils = self.pluginMod.uiUtils

        # 1. Real _trigger_fatal_fallback debounces duplicate calls, clears queue, cancels, switches synth, shows dialog once.
        driver = self._make_real_driver()
        driver._speechQueue.append((["hi"], "en1", 50, False, 50, 100, "0", threading.Event()))
        cancelCalls: list[bool] = []
        driver.cancel = lambda *a, **k: cancelCalls.append(True)
        fallbackCalls: list[str] = []
        dialogCalls: list[tuple[Any, ...]] = []
        fallbackLog = _NvdaStrictLogger()
        with (
            mock.patch.object(self.synthMod, "log", fallbackLog),
            mock.patch.dict(
                sys.modules,
                {
                    "synthDriverHandler": synthDriverHandler,
                    "globalPlugins.googleTtsForNvda.uiUtils": uiUtils,
                },
            ),
            mock.patch.object(synthDriverHandler, "findAndSetNextSynth", side_effect=fallbackCalls.append),
            mock.patch.object(
                uiUtils,
                "show_runtime_error_dialog",
                side_effect=lambda *a, **k: dialogCalls.append((a, k)),
            ),
        ):
            driver._trigger_fatal_fallback("Fatal error 1")
            driver._trigger_fatal_fallback("Fatal error 2")

        self.assertTrue(driver._fallbackTriggered)
        self.assertEqual([True], cancelCalls)
        self.assertEqual(0, len(driver._speechQueue))
        self.assertEqual(["googleTtsForNvda"], fallbackCalls)
        self.assertEqual(1, len(dialogCalls))
        self.assertEqual({"message": "Fatal error 1", "delayMs": 150}, dialogCalls[0][1])

        # 2. Real _speak_worker error message extraction & NVDA strict logger.exception(msg, exc_info=True) signature.

        cdpErr = self.synthMod.bridge.CdpError(
            "The Chromium browser runtime connection closed unexpectedly.",
            "WebSocket closed abruptly",
        )
        defaultMsg = "Google TTS For NVDA could not start speech in the Chromium browser runtime."
        for excToRaise, expectedMsg, expectedLogSubstr in (
            (cdpErr, "The Chromium browser runtime connection closed unexpectedly.", "WebSocket closed abruptly"),
            (RuntimeError(""), defaultMsg, "Google TTS speech failed."),
            (RuntimeError("raw socket failure"), defaultMsg, "Google TTS speech failed."),
        ):
            wDriver = self._make_real_driver(bridgeSpeak=lambda *a, _e=excToRaise, **k: (_ for _ in ()).throw(_e))
            seenFallback: list[str] = []
            wDriver._trigger_fatal_fallback = seenFallback.append
            strictLog = _NvdaStrictLogger()
            with (
                mock.patch.object(self.synthMod, "log", strictLog),
                mock.patch.object(
                    self.synthMod.ChromeTtsBridge,
                    "browser_runtime_available",
                    classmethod(lambda cls: False),
                ),
            ):
                wDriver._speak_worker(["Hello."], "en1", 50, False, 50, 100, "0", threading.Event())
            self.assertEqual([expectedMsg], seenFallback)
            self.assertTrue(any(expectedLogSubstr in entry for entry in strictLog.exceptions))

        # 3. Real _speech_loop catches unexpected worker AttributeError, triggers fallback, exits, and clears state.
        loopDriver = self._make_real_driver()
        loopFallbacks: list[str] = []

        def _trigger_loop_fallback(msg: str) -> None:
            loopFallbacks.append(msg)
            loopDriver._shutdownEvent.set()

        loopDriver._speak_worker = lambda *a, **k: (_ for _ in ()).throw(AttributeError("worker crash"))
        loopDriver._trigger_fatal_fallback = _trigger_loop_fallback
        cancelEvent = threading.Event()
        loopDriver._speechQueue.append((["hi"], "en1", 50, False, 50, 100, "0", cancelEvent))

        loopLogger = _NvdaStrictLogger()
        with mock.patch.object(self.synthMod, "log", loopLogger):
            t = threading.Thread(target=loopDriver._speech_loop)
            t.start()
            try:
                t.join(timeout=2.0)
            finally:
                loopDriver._shutdownEvent.set()
                t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertEqual([defaultMsg], loopFallbacks)
        self.assertEqual(["Unexpected exception in speech loop worker."], loopLogger.exceptions)
        self.assertIsNone(loopDriver._activeCancelEvent)

    def test_auto_language_speech_filter_coalescing_access_keys_and_speak_depth(self) -> None:
        plugin = self.pluginMod
        speechModule = self.stubs["speech.speech"]
        langHandling = self.stubs["speech.languageHandling"]
        speechManager = self.stubs["speech.manager"]
        cmds = self.stubs["speech.commands"]
        driver = self._make_real_driver()

        uiaSplitSentence = [
            cmds.LangChangeCommand("en_US"),
            "Đây là máy tính model th",
            cmds.LangChangeCommand("vi_VN"),
            "ế",
            cmds.LangChangeCommand("en_US"),
            " h",
            cmds.LangChangeCommand("vi_VN"),
            "ệ",
            cmds.LangChangeCommand("en_US"),
            " 11",
        ]
        uiaSplitWord = [
            cmds.LangChangeCommand("en_US"),
            "th",
            cmds.LangChangeCommand("vi_VN"),
            "ế",
            cmds.LangChangeCommand("en_US"),
            " ",
        ]
        uiShortcutSeq = [
            "Use automatic language profiles",
            "check box",
            "not checked",
            "Key+",
            cmds.CharacterModeCommand(True),
            "u",
            cmds.CharacterModeCommand(False),
        ]

        # 1. Single active profile: UIA-split & NFD coalesce with NO LangChangeCommand and speak gating returns False.
        inside1Profile: list[bool] = []
        with self._auto_profile_env(
            synth=driver,
            speechConf={"autoDialectSwitching": False, "autoLanguageSwitching": False},
            pluginConf={
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"vi-VN": {"enabled": true, "voice": "vi1"}}',
            },
            speakFn=lambda seq, **kw: inside1Profile.append(langHandling.shouldMakeLangChangeCommand()),
            shouldMakeLangChangeCommandFn=lambda: False,
        ):
            self.assertFalse(langHandling.shouldMakeLangChangeCommand())
            self.assertEqual(
                ["Đây là máy tính model thế hệ 11"],
                plugin._filter_auto_language_speech_sequence(uiaSplitSentence),
            )
            self.assertEqual(
                ["Đây là máy tính model thế hệ 11"],
                plugin._filter_auto_language_speech_sequence(
                    ["Đây la\u0300 ma\u0301y ti\u0301nh model thê\u0301 hê\u0323 11"]
                ),
            )
            speechModule.speak(["hi"])
            self.assertEqual([False], inside1Profile)
            self.assertFalse(langHandling.shouldSwitchVoice())
            self.assertFalse(speechManager.shouldSwitchVoice())

        # 2. Two active profiles: UIA coalescing, UI shortcut char-mode, SuppressUnicodeNormalization, speak depth gating.
        inside2Profiles: list[bool] = []
        with self._auto_profile_env(
            synth=driver,
            speechConf={"autoDialectSwitching": False, "autoLanguageSwitching": False},
            pluginConf={
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: (
                    '{"en-US": {"enabled": true, "voice": "en1"}, "vi-VN": {"enabled": true, "voice": "vi1"}}'
                ),
                plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "vi-VN",
            },
            speakFn=lambda seq, **kw: inside2Profiles.append(langHandling.shouldMakeLangChangeCommand()),
            shouldMakeLangChangeCommandFn=lambda: False,
        ):
            multiResult = plugin._filter_auto_language_speech_sequence(uiaSplitSentence)
            self.assertEqual(2, len(multiResult))
            self.assertIsInstance(multiResult[0], cmds.LangChangeCommand)
            self.assertEqual("vi_VN", multiResult[0].lang)
            self.assertEqual("Đây là máy tính model thế hệ 11", multiResult[1])

            wordResult = plugin._filter_auto_language_speech_sequence(uiaSplitWord)
            self.assertEqual(2, len(wordResult))
            self.assertEqual("vi_VN", wordResult[0].lang)
            self.assertEqual("thế ", wordResult[1])

            shortcutResult = plugin._filter_auto_language_speech_sequence(uiShortcutSeq)
            shortcutLangChanges = [x for x in shortcutResult if isinstance(x, cmds.LangChangeCommand)]
            self.assertEqual(1, len(shortcutLangChanges))
            self.assertEqual("en_US", shortcutLangChanges[0].lang)

            suppressSeq = [
                plugin._google_lang_change_command("en-US", spelling=True),
                cmds.SuppressUnicodeNormalizationCommand(True),
                "a",
                cmds.SuppressUnicodeNormalizationCommand(False),
                "Use automatic language profiles",
                cmds.CharacterModeCommand(True),
                "u",
                cmds.CharacterModeCommand(False),
            ]
            suppressResult = plugin._filter_auto_language_speech_sequence(suppressSeq)
            suppressLangChanges = [x for x in suppressResult if isinstance(x, cmds.LangChangeCommand)]
            self.assertEqual(["en_US"], [c.lang for c in suppressLangChanges])

            self.assertFalse(langHandling.shouldMakeLangChangeCommand())
            speechModule.speak(["hi"])
            self.assertEqual([True], inside2Profiles)
            self.assertFalse(langHandling.shouldMakeLangChangeCommand())
            self.assertTrue(langHandling.shouldSwitchVoice())
            self.assertTrue(speechManager.shouldSwitchVoice())

    def test_synth_get_language_process_text_spelling_and_auto_voice_dict(self) -> None:
        plugin = self.pluginMod
        speechModule = self.stubs["speech.speech"]
        speechDictHandler = self.stubs["speechDictHandler"]
        driver = self._make_real_driver(
            speakersByLanguage={
                "en-US": [self._make_speaker("en1", "English 1", "en-US", "p1")],
                "vi-VN": [self._make_speaker("vi1", "Vietnamese 1", "vi-VN", "p2")],
                "cmn-CN": [self._make_speaker("cmn1", "Chinese 1", "cmn-CN", "p3")],
            }
        )

        # 1. SynthDriver._get_language() under auto ON (1 & 2 profiles) and OFF.
        with mock.patch.object(
            self.synthMod.language_utils,
            "nvda_locale_exists",
            side_effect=lambda loc: loc in {"en_US", "vi_VN"},
        ):
            with self._auto_profile_env(
                synth=driver,
                pluginConf={
                    plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                    plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"vi-VN": {"enabled": true, "voice": "vi1"}}',
                },
                patchHooks=False,
            ):
                self.assertEqual("vi_VN", driver._get_language())

            with self._auto_profile_env(
                synth=driver,
                pluginConf={
                    plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                    plugin.CONFIG_AUTO_LANGUAGE_PROFILES: (
                        '{"en-US": {"enabled": true, "voice": "en1"}, "vi-VN": {"enabled": true, "voice": "vi1"}}'
                    ),
                    plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "vi-VN",
                },
                patchHooks=False,
            ):
                self.assertEqual("vi_VN", driver._get_language())

            with self._auto_profile_env(
                synth=driver,
                pluginConf={
                    plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                    plugin.CONFIG_AUTO_LANGUAGE_PROFILES: (
                        '{"en-US": {"enabled": true, "voice": "en1"}, "vi-VN": {"enabled": true, "voice": "vi1"}}'
                    ),
                    plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "en-US",
                },
                patchHooks=False,
            ):
                self.assertEqual("vi-VN", plugin._auto_language_for_spelling_text(driver, "đ"))
                self.assertEqual("en-US", plugin._auto_language_for_spelling_text(driver, "a"))

            driver2 = self._make_real_driver(
                speakersByLanguage={
                    "en-US": driver._speakersByLanguage["en-US"],
                    "cmn-CN": driver._speakersByLanguage["cmn-CN"],
                }
            )
            with self._auto_profile_env(
                synth=driver2,
                pluginConf={
                    plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                    plugin.CONFIG_AUTO_LANGUAGE_PROFILES: (
                        '{"en-US": {"enabled": true, "voice": "en1"}, "cmn-CN": {"enabled": true, "voice": "cmn1"}}'
                    ),
                    plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "en-US",
                },
                patchHooks=False,
            ):
                self.assertEqual("cmn-CN", plugin._auto_language_for_spelling_text(driver2, "你"))
                self.assertEqual("cmn-CN", plugin._auto_language_for_spelling_text(driver2, "中文"))
                self.assertEqual("en-US", plugin._auto_language_for_spelling_text(driver2, "a"))

            with self._auto_profile_env(
                synth=driver,
                pluginConf={plugin.CONFIG_AUTO_LANGUAGE_DETECTION: False},
                patchHooks=False,
            ):
                self.assertEqual("en_US", driver._get_language())

        # 2. Real processText normalization & temporary auto-profile voice dict switching + restore.
        loadedVariants: list[str] = []
        originalLoadVoiceDict = speechDictHandler.loadVoiceDict
        originalDefsLoadVoiceDict = speechDictHandler.definitions.loadVoiceDict
        try:

            def fake_dict_loader(synthArg: Any) -> None:
                loadedVariants.append(getattr(synthArg, "voice", ""))

            speechDictHandler.loadVoiceDict = fake_dict_loader
            speechDictHandler.definitions.loadVoiceDict = fake_dict_loader
            plugin._voiceDictCache.clear()
            plugin._activeLoadedVoiceDictVariant = "en1"

            seenProcessCalls: list[tuple[str, str, str | None]] = []

            def orig_process_text(locale: str, text: str) -> str:
                seenProcessCalls.append((locale, text, plugin._activeLoadedVoiceDictVariant))
                return text

            with mock.patch.object(
                self.synthMod.language_utils,
                "nvda_locale_exists",
                side_effect=lambda loc: loc in {"en_US", "vi_VN"},
            ):
                # Auto OFF still normalizes NFD and math bold characters.
                with self._auto_profile_env(
                    synth=driver,
                    speechConf={"unicodeNormalization": False, plugin.SYNTH_NAME: {}},
                    pluginConf={plugin.CONFIG_AUTO_LANGUAGE_DETECTION: False},
                    processTextFn=orig_process_text,
                ):
                    self.assertEqual("thế hệ", speechModule.processText("en_US", "thê\u0301 hê\u0323"))
                    self.assertEqual(
                        "Hello",
                        speechModule.processText("en_US", "\U0001d407\U0001d41e\U0001d425\U0001d425\U0001d428"),
                    )

                # Auto ON temporarily swaps voice dict to vi1 during processText and restores en1 afterward.
                seenProcessCalls.clear()
                loadedVariants.clear()
                with self._auto_profile_env(
                    synth=driver,
                    speechConf={"unicodeNormalization": False, plugin.SYNTH_NAME: {}},
                    pluginConf={
                        plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                        plugin.CONFIG_AUTO_LANGUAGE_PROFILES: (
                            '{"en-US": {"enabled": true, "voice": "en1"}, "vi-VN": {"enabled": true, "voice": "vi1"}}'
                        ),
                        plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "en-US",
                    },
                    processTextFn=orig_process_text,
                ):
                    out = speechModule.processText("en_US", "Đây là tiếng Việt")
                    self.assertEqual("Đây là tiếng Việt", out)
                    self.assertEqual([("vi_VN", "Đây là tiếng Việt", "vi1")], seenProcessCalls)
                    self.assertEqual(["vi1", "en1"], loadedVariants)
                    self.assertEqual("en1", plugin._activeLoadedVoiceDictVariant)
        finally:
            speechDictHandler.loadVoiceDict = originalLoadVoiceDict
            speechDictHandler.definitions.loadVoiceDict = originalDefsLoadVoiceDict
            plugin._voiceDictCache.clear()
            plugin._activeLoadedVoiceDictVariant = None

        # 3. Real getSpellingSpeech respects NVDA unicodeNormalization while always normalizing UCD symbols.
        def orig_spelling(text: str, locale: str | None = None, useCharacterDescriptions: bool = False) -> Any:
            yield text

        for normEnabled, rawInput, expectedText in (
            (False, "e\u0302\u0301", "ế"),
            (True, "e\u0302\u0301", "e\u0302\u0301"),
            (True, "\U0001f150", "A"),
            (False, "\U0001f150", "A"),
        ):
            with self._auto_profile_env(
                synth=driver,
                speechConf={"unicodeNormalization": normEnabled, plugin.SYNTH_NAME: {}},
                pluginConf={plugin.CONFIG_AUTO_LANGUAGE_DETECTION: False},
                getSpellingSpeechFn=orig_spelling,
            ):
                self.assertEqual([expectedText], list(speechModule.getSpellingSpeech(rawInput, "en_US")))

    def test_iter_speech_chunks_pause_modes_flush_threshold_char_indexes_and_zero_rate(self) -> None:
        cmds = self.stubs["speech.commands"]
        driver = self._make_real_driver()
        mode0 = self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN
        mode1 = self.synthMod._PAUSE_MODE_SHORTEN_END_ONLY
        mode2 = self.synthMod._PAUSE_MODE_SHORTEN_ALL

        with self._patched_conf(
            **{self.pluginMod.CONFIG_SECTION: {self.pluginMod.CONFIG_AUTO_LANGUAGE_DETECTION: False}}
        ):
            # 1. Pause mode resolution: mode 1 never shortens punctuated utterances or breaks.
            for mode, text, expectShortMode in (
                (mode0, "OK button", mode0),
                (mode0, "Hello world.", mode0),
                (mode1, "OK button", mode1),
                (mode1, 'He said "Hello"', mode1),
                (mode1, "Hello world.", mode0),
                (mode1, 'He said "Hello."', mode0),
                (mode1, "Downloads (5)", mode0),
                (mode2, "OK button", mode2),
                (mode2, "Hello world.", mode2),
            ):
                chunks = list(driver._iter_speech_chunks([text], "en1", 50, False, 50, 100, mode, threading.Event()))
                textChunks = [c for c in chunks if c[0] == "text"]
                endPauses = [c for c in chunks if c[0] == "end_pause"]
                self.assertEqual(expectShortMode, textChunks[-1][1][4], msg=(mode, text))
                self.assertEqual([], endPauses, msg=(mode, text))

            # Unpunctuated text before BreakCommand trims artificial WASM EOU padding in modes 0/1
            # so BreakCommand adds no extra EOU gap, while punctuated text before
            # BreakCommand keeps its punctuation pause intact in modes 0/1.
            for mode, expectedMid in ((mode0, mode1), (mode1, mode1), (mode2, mode2)):
                brkChunks = list(
                    driver._iter_speech_chunks(
                        ["Hello", cmds.BreakCommand(100), "world."],
                        "en1",
                        50,
                        False,
                        50,
                        100,
                        mode,
                        threading.Event(),
                    )
                )
                brkText = [c for c in brkChunks if c[0] == "text"]
                self.assertEqual(expectedMid, brkText[0][1][4], msg=("unpunct_break", mode))

            for mode, expectedMid in ((mode0, mode0), (mode1, mode0), (mode2, mode2)):
                punctBrkChunks = list(
                    driver._iter_speech_chunks(
                        ["Hello.", cmds.BreakCommand(100), "world."],
                        "en1",
                        50,
                        False,
                        50,
                        100,
                        mode,
                        threading.Event(),
                    )
                )
                punctBrkText = [c for c in punctBrkChunks if c[0] == "text"]
                self.assertEqual(expectedMid, punctBrkText[0][1][4], msg=("punct_break", mode))

            # Zero-duration BreakCommand(0) is ignored and must not split text or block mode-1 utterance-end shortening.
            zeroBrkChunks = list(
                driver._iter_speech_chunks(
                    ["Hello", cmds.BreakCommand(0)],
                    "en1",
                    50,
                    False,
                    50,
                    100,
                    mode1,
                    threading.Event(),
                )
            )
            self.assertEqual([], [c for c in zeroBrkChunks if c[0] == "break"])
            self.assertEqual(1, len(zeroBrkChunks))
            self.assertEqual(mode1, zeroBrkChunks[0][1][4])

            # Inline non-break prosody/lang switches still trim unpunctuated WASM padding in mode 0/1,
            # while punctuated boundaries stay unshortened in mode 0/1.
            inlineChunks = list(
                driver._iter_speech_chunks(
                    ["Hello", cmds.PitchCommand(20), "world."],
                    "en1",
                    50,
                    False,
                    50,
                    100,
                    mode0,
                    threading.Event(),
                )
            )
            inlineText = [c for c in inlineChunks if c[0] == "text"]
            self.assertEqual([mode1, mode0], [c[1][4] for c in inlineText])
            punctInlineChunks = list(
                driver._iter_speech_chunks(
                    ["Hello.", cmds.RateCommand(70), "World."],
                    "en1",
                    50,
                    False,
                    50,
                    100,
                    mode1,
                    threading.Event(),
                )
            )
            punctInlineText = [c for c in punctInlineChunks if c[0] == "text"]
            self.assertEqual([mode0, mode0], [c[1][4] for c in punctInlineText])

            # Consecutive sentences group into one text batch without inter-sentence BreakCommand
            # or cold Chromium restarts when auto-language switching is off.
            multiChunks = list(
                driver._iter_speech_chunks(
                    ["First sentence is clearly long enough. Second sentence follows."],
                    "en1",
                    50,
                    False,
                    50,
                    100,
                    mode1,
                    threading.Event(),
                )
            )
            self.assertEqual([], [c for c in multiChunks if c[0] == "break"])
            self.assertEqual(1, len(multiChunks))
            self.assertEqual("First sentence is clearly long enough. Second sentence follows.", multiChunks[0][1][0])
            self.assertEqual(
                ["First sentence is clearly long enough. ", "Second sentence follows."],
                multiChunks[0][1][3],
            )
            self.assertEqual(mode0, multiChunks[0][1][4])

            multiShort = list(
                driver._iter_speech_chunks(
                    ["First sentence is clearly long enough. Second sentence follows."],
                    "en1",
                    50,
                    False,
                    50,
                    100,
                    mode2,
                    threading.Event(),
                )
            )
            self.assertEqual([], [c for c in multiShort if c[0] == "break"])
            self.assertEqual(1, len(multiShort))
            self.assertEqual(
                ["First sentence is clearly long enough. ", "Second sentence follows."],
                multiShort[0][1][3],
            )
            self.assertEqual(mode2, multiShort[0][1][4])

            # With auto-language detection enabled and no explicit LangChangeCommand, consecutive sentences
            # flush into separate text chunks (without synthetic break silences) for per-sentence voice detection.
            with self._patched_conf(
                **{self.pluginMod.CONFIG_SECTION: {self.pluginMod.CONFIG_AUTO_LANGUAGE_DETECTION: True}}
            ):
                autoChunks = list(
                    driver._iter_speech_chunks(
                        ["First sentence is clearly long enough. Second sentence follows."],
                        "en1",
                        50,
                        False,
                        50,
                        100,
                        mode2,
                        threading.Event(),
                    )
                )
            self.assertEqual(2, len(autoChunks))
            self.assertEqual(
                ["First sentence is clearly long enough.", "Second sentence follows."],
                [c[1][0] for c in autoChunks],
            )

            # 2. CharacterModeCommand spacing keeps IndexCommand offset aligned after CharacterModeCommand(False).
            charSeq = [
                "Key+",
                cmds.CharacterModeCommand(True),
                "u",
                "v",
                cmds.CharacterModeCommand(False),
                cmds.IndexCommand(1),
                "button",
            ]
            charChunks = list(driver._iter_speech_chunks(charSeq, "en1", 50, False, 50, 100, mode0, threading.Event()))
            self.assertEqual(1, len(charChunks))
            spokenText, _opts, idxList, _hidden, _psm = charChunks[0][1]
            self.assertEqual("Key+ u v button", spokenText)
            self.assertEqual([(1, 8)], idxList)
            self.assertEqual(" button", spokenText[idxList[0][1] :])

            # 3. Multi-clause sentences and multi-sentence batches group up to SHORT_CACHE_MAX_HIDDEN_SEGMENTS.
            longSentence = (
                "First clause has plenty of readable words right here, "
                "and the second clause keeps adding descriptive detail across many phrases so it exceeds "
                "one hundred fifty characters cleanly before pausing right here, "
                "while the third clause concludes with enough trailing content to require another segment later cleanly."
            )
            longInAll = list(
                driver._iter_speech_chunks([longSentence], "en1", 50, False, 50, 100, mode2, threading.Event())
            )
            self.assertEqual(1, sum(1 for k, _p in longInAll if k == "text"))
            self.assertEqual([], [c for c in longInAll if c[0] == "break"])
            self.assertGreaterEqual(len(longInAll[0][1][3] or []), 2)

            longInDoNot = list(
                driver._iter_speech_chunks([longSentence], "en1", 50, False, 50, 100, mode0, threading.Event())
            )
            self.assertEqual(1, sum(1 for k, _p in longInDoNot if k == "text"))

            manySentences: list[Any] = []
            for idx in range(26):
                manySentences.append(
                    f"Sentence number {idx:02d} keeps adding plenty of descriptive words until it clearly exceeds "
                    "one hundred twenty characters in total right here."
                )
                if idx < 25:
                    manySentences.append(cmds.IndexCommand(idx + 1))
            batchedChunks = list(
                driver._iter_speech_chunks(manySentences, "en1", 50, False, 50, 100, mode2, threading.Event())
            )
            self.assertEqual(2, len(batchedChunks))
            self.assertEqual(24, len(batchedChunks[0][1][3] or []))
            self.assertEqual(2, len(batchedChunks[1][1][3] or []))
            self.assertEqual(list(range(1, 26)), [idx for c in batchedChunks for idx, _off in c[1][2]])

            # 4. Zero percent rate (rate=0) applies break & EOU scaling before _finish_request_audio().
            workerEvents: list[tuple[str, Any]] = []
            zDriver = self._make_real_driver(rate=0)
            zDriver._speak_text = lambda *a, **k: workerEvents.append(("speak", a[0]))
            zDriver._feed_silence = lambda ms: workerEvents.append(("silence", ms))
            zDriver._finish_request_audio = lambda: workerEvents.append(("finish", None))
            zDriver._speak_worker(
                [cmds.BreakCommand(100), "Hello."], "en1", 0, False, 50, 100, mode1, threading.Event()
            )
            # rate=0 -> break factor 1.8 (100*1.8=180ms) before "Hello." (mode 1 keeps period pause unchanged).
            self.assertEqual(
                [("silence", 180), ("speak", "Hello."), ("finish", None)],
                workerEvents,
            )

    def test_speak_text_pre_cancel_unpunctuated_boundary_terminate_cache_and_pause(self) -> None:
        mode0 = self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN
        fedChunks: list[bytes] = []
        playerCalls: list[tuple[str, Any]] = []
        fakePlayer = self._make_fake_player(
            feed=lambda pcm: fedChunks.append(pcm),
            pause=lambda sw: playerCalls.append(("pause", sw)),
            stop=lambda: playerCalls.append(("stop", None)),
        )
        segmentEndReturnedCount = [0]
        audible0 = b"\x10\x20" * 1920  # 3840 bytes = exact LIVE_MULTI_SEGMENT_LEAD_MS (80ms) at 24kHz
        audible1 = b"\x11\x21" * 1920
        silence = b"\x00\x00" * 24000  # 48000 bytes = 1000ms at 24kHz

        def fake_bridge_speak(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            *,
            onSegmentEnd: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            onAudio(audible0)
            onAudio(silence)
            if onSegmentEnd is not None:
                onSegmentEnd()
            segmentEndReturnedCount[0] += 1
            onAudio(audible1)
            onAudio(silence)
            return {"success": True, "done": True, "segmentEnds": 1}

        driver = self._make_real_driver(bridgeSpeak=fake_bridge_speak, player=fakePlayer)
        opts = driver._speech_options(50, 50, 100, "en1", False)

        # 1. Pre-cancelled event skips _bridge.speak entirely.
        cancelled = threading.Event()
        cancelled.set()
        driver._speak_text("Hello.", opts, cancelled)
        self.assertEqual([], fedChunks)

        # 2. Unpunctuated hidden boundary shortens mid-phrase silence (<5000B) yet preserves final 1000ms silence (48000B).
        driver._speak_text(
            "Part one part two.",
            opts,
            threading.Event(),
            hiddenSegments=["Part one ", "part two."],
            pauseShorteningMode=mode0,
        )
        self.assertEqual(1, segmentEndReturnedCount[0])
        seg1AudibleIdx = fedChunks.index(audible1)
        midPhraseSilenceBytes = sum(len(chunk) for chunk in fedChunks[:seg1AudibleIdx]) - len(audible0)
        finalTrailingSilenceBytes = sum(len(chunk) for chunk in fedChunks[seg1AudibleIdx + 1 :])
        self.assertGreater(midPhraseSilenceBytes, 0)
        self.assertLess(midPhraseSilenceBytes, 5000)
        self.assertEqual(48000, finalTrailingSilenceBytes)

        # Unpunctuated hidden boundary also trims the following segment's artificial WASM leading silence
        # so the seam keeps only keepSilenceMs instead of keepSilenceMs + leading padding.
        fedChunks.clear()
        driver._shortAudioCache.clear()
        driver._shortAudioCacheBytes = 0
        leadPadding = b"\x00\x00" * 1200  # 50ms of leading silence at 24kHz

        def fake_bridge_with_lead(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            *,
            onSegmentEnd: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            onAudio(audible0)
            onAudio(silence)
            if onSegmentEnd is not None:
                onSegmentEnd()
            onAudio(leadPadding)
            onAudio(audible1)
            onAudio(silence)
            return {"success": True, "done": True, "segmentEnds": 1}

        driver._bridge.speak = fake_bridge_with_lead
        driver._speak_text(
            "Part one part two.",
            opts,
            threading.Event(),
            hiddenSegments=["Part one ", "part two."],
            pauseShorteningMode=mode0,
        )
        seamBytes = sum(len(chunk) for chunk in fedChunks) - len(audible0) - len(audible1) - len(silence)
        self.assertEqual(midPhraseSilenceBytes, seamBytes)
        driver._bridge.speak = fake_bridge_speak

        # terminate() clears _shortAudioCache and acquires _warmup_lock.
        termDriver = self._make_real_driver()
        termDriver._shortAudioCache[("dummy-key",)] = b"\x01\x00" * 100
        termDriver._shortAudioCacheBytes = 200
        termDriver.terminate()
        self.assertEqual(0, len(termDriver._shortAudioCache))
        self.assertEqual(0, termDriver._shortAudioCacheBytes)

        # 3. pause(True/False) updates _isPaused and forwards to player.
        driver.pause(True)
        self.assertTrue(driver._isPaused)
        driver.pause(False)
        self.assertFalse(driver._isPaused)
        self.assertEqual([("pause", True), ("pause", False)], playerCalls)

        # 4. Multi-sentence hiddenSegments advance SayAll IndexCommands at segment boundaries on segmentEnd.
        idxEvents: list[Any] = []
        seg0IndexReached = threading.Event()
        driver._shortAudioCache.clear()
        driver._shortAudioCacheBytes = 0

        def _record_index(**kw: Any) -> None:
            idxEvents.append(("index", kw["index"]))
            if kw["index"] == 7:
                seg0IndexReached.set()

        with mock.patch.object(
            self.stubs["synthDriverHandler"].synthIndexReached,
            "notify",
            side_effect=_record_index,
        ):

            def _multi_sentence_speak(
                text: str,
                options: dict[str, Any],
                onAudio: Any,
                cancelEvent: threading.Event,
                *,
                onSegmentEnd: Any = None,
                **kwargs: Any,
            ) -> dict[str, Any]:
                onAudio(audible0)
                if onSegmentEnd is not None:
                    onSegmentEnd()
                self.assertTrue(seg0IndexReached.wait(timeout=2.0))
                idxEvents.append(("before_seg1_audio", None))
                onAudio(audible1)
                return {"success": True, "done": True, "segmentEnds": 1}

            driver._bridge.speak = _multi_sentence_speak
            driver._speak_text(
                "First sentence. Second sentence.",
                opts,
                threading.Event(),
                indexes=[(7, 15), (8, 32)],
                hiddenSegments=["First sentence. ", "Second sentence."],
                pauseShorteningMode=mode0,
            )
        self.assertEqual([("index", 7), ("before_seg1_audio", None), ("index", 8)], idxEvents)

        # 5. SeaNet PAUSE_MODE_SHORTEN_ALL keeps brief consonant closures (< minPauseTriggerMs) unclipped
        # while trimming higher-noise-floor neural pauses (>= minPauseTriggerMs).
        seaChunks: list[bytes] = []
        stopClosure = (90).to_bytes(2, "little", signed=True) * 480  # 20ms at ±90 (< 45ms minPauseTriggerMs)
        neuralPause = (95).to_bytes(2, "little", signed=True) * 2880  # 120ms at ±95 (<= 110 SeaNet floor)

        def _seanet_speak(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            **kwargs: Any,
        ) -> dict[str, Any]:
            onAudio(audible0)
            onAudio(stopClosure)
            onAudio(audible1)
            onAudio(neuralPause)
            onAudio(audible0)
            return {"success": True, "done": True, "segmentEnds": 0}

        seaDriver = self._make_real_driver(
            bridgeSpeak=_seanet_speak,
            player=self._make_fake_player(feed=lambda pcm: seaChunks.append(pcm)),
        )
        seaDriver.catalog.package_for_voice = lambda _vid: SimpleNamespace(id="en-us-x-multi-seanet")
        seaOpts = dict(opts, outputGain=1.70, rate=1.0)
        seaDriver._speak_text(
            "First clause, second clause.",
            seaOpts,
            threading.Event(),
            pauseShorteningMode=self.synthMod._PAUSE_MODE_SHORTEN_ALL,
        )
        totalSeaBytes = sum(len(chunk) for chunk in seaChunks)
        expectedBase = len(audible0) + len(stopClosure) + len(audible1) + len(audible0)
        trimmedPauseBytes = totalSeaBytes - expectedBase
        self.assertGreater(trimmedPauseBytes, 0)
        self.assertLessEqual(trimmedPauseBytes, 1000)

        # 6. Punctuation-guided Mode 2 with WASM timepoints preserves long non-punctuation stop closures
        # while shortening comma pauses, skips onMark on punctuation-free text, and stays cache-exact.
        mode2 = self.synthMod._PAUSE_MODE_SHORTEN_ALL
        mode1 = self.synthMod._PAUSE_MODE_SHORTEN_END_ONLY
        longClosure = b"\x00\x00" * 2400  # 100ms non-punctuation stop closure
        commaPause = b"\x00\x00" * 4800  # 200ms comma pause
        lead45ms = b"\x00\x00" * 1080  # 45ms leading silence
        trail150ms = b"\x00\x00" * 3600  # 150ms trailing silence
        seenOnMark: list[bool] = []
        pgChunks: list[bytes] = []

        def _punct_guided_speak(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            *,
            onMark: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            seenOnMark.append(onMark is not None)
            if "," in text and onMark is not None:
                # "Alpha beta, gamma delta." -> ',' is at charIndex 10; commaPause spans samples 7320..12120.
                onMark(0, 1080)
                onMark(5, 3000)
                onMark(6, 5400)
                onMark(10, 7320)
                onMark(12, 12120)
            onAudio(lead45ms)
            onAudio(audible0)
            onAudio(longClosure)
            onAudio(audible1)
            if "," in text:
                onAudio(commaPause)
                onAudio(audible0)
            onAudio(trail150ms)
            return {"success": True, "done": True, "segmentEnds": 0}

        pgDriver = self._make_real_driver(
            bridgeSpeak=_punct_guided_speak,
            player=self._make_fake_player(feed=lambda pcm: pgChunks.append(pcm)),
        )
        pgOpts = driver._speech_options(50, 50, 100, "en1", False)
        # 6a. Punctuation-free text skips onMark, keeps full 100ms stop closure, trims lead/trail to 10ms (480B each).
        pgDriver._speak_text("Alpha beta", pgOpts, threading.Event(), pauseShorteningMode=mode2)
        self.assertEqual([False], seenOnMark)
        unpunctPcm = b"".join(pgChunks)
        self.assertEqual(480 + len(audible0) + len(longClosure) + len(audible1) + 480, len(unpunctPcm))

        # 6b. Punctuated text enables onMark, keeps 100ms stop closure, trims 200ms comma pause to 10ms, matches cache.
        pgChunks.clear()
        pgDriver._speak_text("Alpha beta, gamma delta.", pgOpts, threading.Event(), pauseShorteningMode=mode2)
        self.assertEqual([False, True], seenOnMark)
        punctUncached = b"".join(pgChunks)
        self.assertEqual(
            480 + len(audible0) + len(longClosure) + len(audible1) + 480 + len(audible0) + 480,
            len(punctUncached),
        )
        pgChunks.clear()
        pgDriver._speak_text("Alpha beta, gamma delta.", pgOpts, threading.Event(), pauseShorteningMode=mode2)
        self.assertEqual(punctUncached, b"".join(pgChunks))

        # 6c. Mode 1 caps leading silence on unpunctuated utterances at keepSilenceMs (20ms = 960B) while
        # preserving leading silence on subsequent segments after punctuated boundaries across cold and partial cache.
        pgChunks.clear()
        pgDriver._speak_text("Alpha beta", pgOpts, threading.Event(), pauseShorteningMode=mode1)
        m1Pcm = b"".join(pgChunks)
        self.assertEqual(960 + len(audible0) + len(longClosure) + len(audible1) + 960, len(m1Pcm))

        # 6d. Pure SeaNet neural noise below SeaNet noiseFloor (162) must NOT be stored in cache.
        noiseOnly = (120).to_bytes(2, "little", signed=True) * 1200  # 50ms at 120 (>48, <=162 SeaNet floor)
        seaDriver._clear_short_audio_cache()
        seaDriver._bridge.speak = lambda _t, _o, onAudio, _c, **_kw: (
            onAudio(noiseOnly),
            {"success": True, "done": True, "segmentEnds": 0},
        )[-1]
        seaDriver._speak_text(" ", seaOpts, threading.Event(), pauseShorteningMode=mode0)
        self.assertEqual(0, len(seaDriver._shortAudioCache))

    def test_sayall_wrapper_and_live_catalog_refresh(self) -> None:
        plugin = self.pluginMod
        driver = self._make_real_driver(
            speakersByLanguage={
                "en-US": [self._make_speaker("en1", "English 1", "en-US", "pkg-en")],
                "fr-FR": [self._make_speaker("fr1", "French 1", "fr-FR", "pkg-fr")],
            }
        )
        cmds = self.stubs["speech.commands"]
        sayAll = self.stubs["speech.sayAll"].SayAllHandler.speechWithoutPausesInstance
        sayAllSeen: list[tuple[str, list[Any]]] = []

        def _record_sayall_speak(seq: Any, **k: Any) -> None:
            sayAllSeen.append(("speak", list(seq)))

        def _record_sayall_without_pauses(seq: Any, **k: Any) -> bool:
            sayAllSeen.append(("withoutPauses", list(seq)))
            return True

        uiaSplit = [cmds.LangChangeCommand("en_US"), "caf", cmds.LangChangeCommand("fr_FR"), "é"]
        with self._auto_profile_env(
            synth=driver,
            pluginConf={
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"fr-FR": {"enabled": true, "voice": "fr1"}}',
            },
            sayAllSpeakFn=_record_sayall_speak,
            speakWithoutPausesFn=_record_sayall_without_pauses,
        ):
            sayAll.speak(uiaSplit)
            self.assertTrue(sayAll.speakWithoutPauses(uiaSplit))
        self.assertEqual([("speak", uiaSplit), ("withoutPauses", ["café"])], sayAllSeen)

        globalVars = self.stubs["globalVars"]
        synthDriverHandler = self.stubs["synthDriverHandler"]
        originalGetSynth = synthDriverHandler.getSynth
        originalRing = getattr(globalVars, "settingsRing", None)
        ringUpdates: list[Any] = []
        dictReloads: list[bool] = []
        driver._reload_voice_dict = lambda: dictReloads.append(True)
        newFrenchPkg = self._make_voice_package(
            "fr-fr-x-multi",
            speakers=({"speaker": "fr1", "name": "French 1", "gender": "female"},),
        )
        newFullCatalog = self.synthMod.VoiceCatalog([newFrenchPkg])
        vmDialog = plugin.voiceManager.VoiceManagerDialog.__new__(plugin.voiceManager.VoiceManagerDialog)
        try:
            synthDriverHandler.getSynth = lambda: driver
            globalVars.settingsRing = SimpleNamespace(updateSupportedSettings=lambda s: ringUpdates.append(s))
            with (
                mock.patch.object(self.synthMod.VoiceCatalog, "load", return_value=newFullCatalog),
                mock.patch.object(self.synthMod.voice_store, "installed_packages", return_value=[newFrenchPkg]),
            ):
                self.assertTrue(vmDialog._refresh_current_google_synth_catalog())
            self.assertIn("fr-FR", driver.availableVoices)
            self.assertEqual("fr-FR", driver._SynthDriver__voice)
            self.assertEqual("fr-fr-x-multi:fr1", driver._SynthDriver__variant)
            self.assertEqual([driver], ringUpdates)
            self.assertEqual([True], dictReloads)
        finally:
            synthDriverHandler.getSynth = originalGetSynth
            globalVars.settingsRing = originalRing

    def test_updater_finish_download_prepopup_and_postpopup_flow(self) -> None:
        plugin = self.pluginMod
        guiMod = self.stubs["gui"]
        updaterMod = plugin.updater
        updateGuiMod = plugin.updateGui
        popupEvents: list[str] = []
        origPre = guiMod.mainFrame.prePopup
        origPost = guiMod.mainFrame.postPopup
        origMainIsBeingDeleted = getattr(guiMod.mainFrame, "IsBeingDeleted", None)
        origMainGetId = getattr(guiMod.mainFrame, "GetId", None)
        hadGuiAddon = hasattr(guiMod, "addonGui")
        origGuiAddon = getattr(guiMod, "addonGui", None)
        try:
            with self._patched_conf(**{plugin.CONFIG_SECTION: {updateGuiMod.CONFIG_AUTO_UPDATE_CHECK: "yes"}}) as conf:
                self.assertTrue(updateGuiMod.automatic_update_check_enabled())
                conf[plugin.CONFIG_SECTION][updateGuiMod.CONFIG_AUTO_UPDATE_CHECK] = "off"
                self.assertFalse(updateGuiMod.automatic_update_check_enabled())

                guiMod.mainFrame.IsBeingDeleted = lambda: False
                guiMod.mainFrame.GetId = lambda: 1
                guiMod.mainFrame.prePopup = lambda: popupEvents.append("prePopup")
                guiMod.mainFrame.postPopup = lambda: popupEvents.append("postPopup")
                fakeAddonGui = ModuleType("gui.addonGui")

                def _install_fake_addon(parent: Any, path: Path) -> bool:
                    popupEvents.append(f"install:{path}")
                    return True

                fakeAddonGui.installAddon = _install_fake_addon  # type: ignore[attr-defined]
                fakeAddonGui.promptUserForRestart = lambda: popupEvents.append("restart")  # type: ignore[attr-defined]
                guiMod.addonGui = fakeAddonGui  # type: ignore[attr-defined]

                controller, fakeUpdate, fakeCheckResult = self._make_update_check_fixture(
                    updateGuiMod._CHECK_MODE_MANUAL, version="1.1"
                )
                fakeDownloaded = updaterMod.DownloadedUpdate(update=fakeUpdate, path=Path("fake.nvda-addon"))
                with (
                    mock.patch.dict(sys.modules, {"gui": guiMod, "gui.addonGui": fakeAddonGui}),
                    mock.patch.object(updaterMod, "remove_update_manifest"),
                    mock.patch.object(updaterMod, "remove_downloaded_update"),
                ):
                    controller._finish_download(fakeDownloaded, fakeCheckResult, guiMod.mainFrame)
                self.assertEqual(["prePopup", "install:fake.nvda-addon", "postPopup", "restart"], popupEvents)
        finally:
            guiMod.mainFrame.prePopup = origPre
            guiMod.mainFrame.postPopup = origPost
            if origMainIsBeingDeleted is None:
                with contextlib.suppress(AttributeError):
                    delattr(guiMod.mainFrame, "IsBeingDeleted")
            else:
                guiMod.mainFrame.IsBeingDeleted = origMainIsBeingDeleted
            if origMainGetId is None:
                with contextlib.suppress(AttributeError):
                    delattr(guiMod.mainFrame, "GetId")
            else:
                guiMod.mainFrame.GetId = origMainGetId
            if hadGuiAddon:
                guiMod.addonGui = origGuiAddon  # type: ignore[attr-defined]
            elif hasattr(guiMod, "addonGui"):
                delattr(guiMod, "addonGui")

    def test_auto_profile_lang_command_notice_ring_and_pending_remove_reset(self) -> None:
        plugin = self.pluginMod
        wxMod = self.stubs["wx"]
        driver = self._make_real_driver(
            speakersByLanguage={
                "en-US": [self._make_speaker("en1", "English 1", "en-US", "pkg-en")],
                "vi-VN": [self._make_speaker("vi1", "Vietnamese 1", "vi-VN", "pkg-vi")],
                "fr-FR": [self._make_speaker("fr-fr-x-multi:fr1", "French 1", "fr-FR", "fr-fr-x-multi")],
            }
        )
        newFrenchPkg = self._make_voice_package(
            "fr-fr-x-multi",
            speakers=({"speaker": "fr1", "name": "French 1", "gender": "female"},),
        )
        langDetectorMod = self.synthMod.language_detector
        profileCmd = langDetectorMod.GoogleTtsProfileLangCommand("vi-VN")
        self.assertIsInstance(profileCmd, langDetectorMod.GoogleTtsProfileLangCommand)
        self.assertEqual("vi-VN", profileCmd.language)

        origAutoEnabled = driver._auto_language_detection_enabled
        origVoiceForLang = driver._voice_for_language
        origAutoDetect = driver._auto_detect_profile_for_text
        try:
            driver._auto_language_detection_enabled = lambda: True
            driver._voice_for_language = lambda lang, base: "fr-fr-x-multi:fr1" if lang == "vi-VN" else base
            driver._auto_detect_profile_for_text = (
                lambda text, activeVoice, activeLanguage, baseVoice, rate, rateBoost, pitch, volume: {
                    "voice": activeVoice,
                    "rate": rate,
                    "rateBoost": rateBoost,
                    "pitch": pitch,
                    "volume": volume,
                }
            )
            chunks = list(
                driver._iter_speech_chunks(
                    [profileCmd, "Xin chào"],
                    "en-us-x-multi:tpc",
                    50,
                    False,
                    50,
                    100,
                    "doNotShorten",
                    threading.Event(),
                )
            )
            textPayloads = [payload for kind, payload in chunks if kind == "text"]
            self.assertEqual(1, len(textPayloads))
            self.assertEqual("French 1", textPayloads[0][1]["voiceName"])
        finally:
            driver._auto_language_detection_enabled = origAutoEnabled
            driver._voice_for_language = origVoiceForLang
            driver._auto_detect_profile_for_text = origAutoDetect

        self.assertFalse(self.synthMod.SynthDriver._AUTO_LANGUAGE_NOTICE_SETTING.availableInSettingsRing)

        vmDialog2 = plugin.voiceManager.VoiceManagerDialog.__new__(plugin.voiceManager.VoiceManagerDialog)
        vmDialog2._pendingRemoveAfterSynthSwitch = [newFrenchPkg]
        vmDialog2.installedList = None
        vmDialog2.installedPackages = []
        vmDialog2._is_google_synth_current = lambda: True
        vmDialog2._checked_packages = lambda lst, pkgs: []
        vmDialog2.set_status = lambda *a, **k: None
        vmDialog2.on_remove_selected(None)  # type: ignore[arg-type]
        self.assertIsNone(vmDialog2._pendingRemoveAfterSynthSwitch)

        vmReset = plugin.voiceManager.VoiceManagerDialog.__new__(plugin.voiceManager.VoiceManagerDialog)
        vmReset._allUsableInstalledPackages = [newFrenchPkg]
        with self._patched_conf(
            speech={plugin.SYNTH_NAME: {"voice": "en-US", "variant": "en-us-x-multi:stale"}}
        ) as conf:
            resetVariant = vmReset._reset_configured_voice_if_removed({"other-pkg"})
            self.assertEqual("fr-fr-x-multi:fr1", resetVariant)
            self.assertEqual("fr-fr-x-multi:fr1", conf["speech"][plugin.SYNTH_NAME]["variant"])
            self.assertEqual("fr-FR", conf["speech"][plugin.SYNTH_NAME]["voice"])

            conf[plugin.CONFIG_SECTION] = {
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: "false",
                plugin.CONFIG_AUTO_LANGUAGE_CANDIDATES: "",
                plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "",
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: "{}",
            }
            self.assertFalse(vmReset._reset_auto_language_profile_variants_if_removed({"other-pkg"}))

        busyPkgs = [newFrenchPkg]
        vmBusy = plugin.voiceManager.VoiceManagerDialog.__new__(plugin.voiceManager.VoiceManagerDialog)
        vmBusy._pendingRemoveAfterSynthSwitch = busyPkgs
        vmBusy._closing = False
        vmBusy.IsBeingDeleted = lambda: False
        vmBusy.GetId = lambda: 1
        vmBusy.IsShown = lambda: True
        vmBusy._is_google_synth_current = lambda: False
        vmBusy.isBusy = True
        removedBatches: list[list[Any]] = []
        callLaterDelays: list[int] = []
        vmBusy._remove_packages = lambda pkgs: removedBatches.append(list(pkgs))
        origCallLater = wxMod.CallLater
        try:
            wxMod.CallLater = lambda delay, fn, *a, **k: callLaterDelays.append(delay)
            vmBusy._remove_after_synth_switch(busyPkgs, 2)
            self.assertEqual([500], callLaterDelays)
            self.assertIs(busyPkgs, vmBusy._pendingRemoveAfterSynthSwitch)
            self.assertEqual([], removedBatches)
            vmBusy.isBusy = False
            vmBusy._remove_after_synth_switch(busyPkgs, 2)
            self.assertIsNone(vmBusy._pendingRemoveAfterSynthSwitch)
            self.assertEqual([busyPkgs], removedBatches)
        finally:
            wxMod.CallLater = origCallLater

    def test_settings_bounded_int_empty_save_runtime_error_marshal_and_modal_dialog_checks(self) -> None:
        plugin = self.pluginMod
        wxMod = self.stubs["wx"]
        driver = self._make_real_driver()
        settingsMod = plugin.settingsModule
        self.assertEqual(51, settingsMod._bounded_profile_int("50.6", 50))
        self.assertEqual(50, settingsMod._bounded_profile_int(float("nan"), 50))
        self.assertEqual(50, settingsMod._bounded_profile_int(float("inf"), 50))
        self.assertEqual(50, settingsMod._bounded_profile_int(True, 50))
        self.assertEqual(-30, settingsMod._bounded_profile_int("-30.2", 30, -100, 100))

        panelEmpty = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        panelEmpty._languageValues = []
        panelEmpty._savedAutoLanguageDetection = True
        ringRefreshCalls: list[bool] = []
        panelEmpty._configured_auto_language_detection = lambda: True
        panelEmpty._refresh_synth_settings_ring = lambda reloadSpeechSettings=False: ringRefreshCalls.append(
            reloadSpeechSettings
        )
        with self._patched_conf(**{plugin.CONFIG_SECTION: {plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True}}) as conf:
            panelEmpty._save_auto_language_settings()
            self.assertFalse(conf[plugin.CONFIG_SECTION][plugin.CONFIG_AUTO_LANGUAGE_DETECTION])
            self.assertFalse(panelEmpty._savedAutoLanguageDetection)
            self.assertEqual([True], ringRefreshCalls)

        origIsMainThread = getattr(wxMod, "IsMainThread", None)
        origCallAfter = getattr(wxMod, "CallAfter", None)
        msgBoxCalls: list[str] = []
        try:
            wxMod.IsMainThread = lambda: False

            def _failing_call_after(*_a: Any, **_k: Any) -> None:
                raise RuntimeError("wx app shutting down")

            wxMod.CallAfter = _failing_call_after
            with mock.patch.object(
                plugin.uiUtils, "show_message_box", side_effect=lambda m, *a, **k: msgBoxCalls.append(m)
            ):
                plugin.uiUtils.show_runtime_error_dialog("Background error")
            self.assertEqual([], msgBoxCalls)
        finally:
            wxMod.IsMainThread = origIsMainThread
            wxMod.CallAfter = origCallAfter

        class SynthesizerSelectionDialog(wxMod.Dialog):
            def IsShown(self) -> bool:
                return True

            def IsModal(self) -> bool:
                return True

        origTopWindows = wxMod.GetTopLevelWindows
        try:
            wxMod.GetTopLevelWindows = lambda: [SynthesizerSelectionDialog()]
            self.assertFalse(driver._has_blocking_modal_dialog())
        finally:
            wxMod.GetTopLevelWindows = origTopWindows

    def test_synth_driver_empty_suffix_index_flush_and_paused_prefix(self) -> None:
        driver = self._make_real_driver()
        opts = driver._speech_options(50, 50, 100, "en1", False)
        mode0 = self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN
        seg0Key = driver._segment_cache_key(
            "Hello",
            opts,
            mode0,
            hasPreviousSegment=False,
            hasNextSegment=True,
        )
        self.assertIsNotNone(seg0Key)
        driver._put_cached_audio(seg0Key, b"\x10\x20" * 64)

        notifiedIndexes: list[int] = []
        with mock.patch.object(
            self.stubs["synthDriverHandler"].synthIndexReached,
            "notify",
            side_effect=lambda **kw: notifiedIndexes.append(kw["index"]),
        ):
            # seg1 ("") cannot be cached, so cachedPrefix="Hello" (5 chars) leaves text="" with index (77, 6).
            driver._speak_text(
                "Hello",
                opts,
                threading.Event(),
                indexes=[(77, 6)],
                hiddenSegments=["Hello", ""],
                pauseShorteningMode=mode0,
            )
        self.assertEqual([77], notifiedIndexes)

        # Paused prefix: calling pause(True) before the first PCM chunk blocks _write_pcm_to_player until pause(False).
        fedChunks: list[bytes] = []
        pauseDriver = self._make_real_driver(player=self._make_fake_player(feed=fedChunks.append))
        pauseDriver.pause(True)
        writeDone = threading.Event()

        def write_worker() -> None:
            pauseDriver._write_pcm_to_player(b"\x01\x02" * 32)
            writeDone.set()

        tPause = threading.Thread(target=write_worker, daemon=True)
        tPause.start()
        try:
            self.assertFalse(writeDone.wait(timeout=0.05))
            self.assertEqual([], fedChunks)
            pauseDriver.pause(False)
            self.assertTrue(writeDone.wait(timeout=1.0))
            self.assertEqual(1, len(fedChunks))
        finally:
            pauseDriver.pause(False)
            tPause.join(timeout=1.0)

    def test_ui_utils_update_gui_voice_manager_settings_and_auto_spelling_integration(self) -> None:
        plugin = self.pluginMod
        guiMod = self.stubs["gui"]

        # 1. open_synthesizer_dialog calls popupSettingsDialog even when modal blocks, returning False.
        popupCalls: list[Any] = []
        origPopup = getattr(guiMod.mainFrame, "popupSettingsDialog", None)
        fakeDialogCls = type("SynthesizerSelectionDialog", (), {})
        origSynthDlg = getattr(guiMod.settingsDialogs, "SynthesizerSelectionDialog", None)
        try:
            guiMod.mainFrame.popupSettingsDialog = lambda cls: popupCalls.append(cls)
            guiMod.settingsDialogs.SynthesizerSelectionDialog = fakeDialogCls
            with (
                mock.patch.dict(sys.modules, self.stubs),
                mock.patch.object(plugin.uiUtils, "is_modal_dialog_open", return_value=True),
            ):
                self.assertFalse(plugin.uiUtils.open_synthesizer_dialog())
            self.assertEqual([fakeDialogCls], popupCalls)
        finally:
            if origPopup is None:
                with contextlib.suppress(AttributeError):
                    delattr(guiMod.mainFrame, "popupSettingsDialog")
            else:
                guiMod.mainFrame.popupSettingsDialog = origPopup
            if origSynthDlg is None:
                with contextlib.suppress(AttributeError):
                    delattr(guiMod.settingsDialogs, "SynthesizerSelectionDialog")
            else:
                guiMod.settingsDialogs.SynthesizerSelectionDialog = origSynthDlg

        # 1b. Missing synthesizer dialog class logs untranslated error and translates user dialog text.
        seenTranslated: list[str] = []
        shownDialogs: list[tuple[Any, ...]] = []
        origDlgA = getattr(guiMod.settingsDialogs, "SynthesizerSelectionDialog", None)
        origDlgB = getattr(guiMod.settingsDialogs, "SynthesizerDialog", None)
        try:
            for attrName in ("SynthesizerSelectionDialog", "SynthesizerDialog"):
                with contextlib.suppress(AttributeError):
                    delattr(guiMod.settingsDialogs, attrName)

            def _record_tr(text: str) -> str:
                seenTranslated.append(text)
                return text

            def _record_dialog(*args: Any, **kwargs: Any) -> int:
                shownDialogs.append((args, kwargs))
                return 0

            with (
                mock.patch.dict(sys.modules, self.stubs),
                mock.patch.object(plugin.uiUtils, "_", side_effect=_record_tr, create=True),
                mock.patch.object(
                    plugin.uiUtils,
                    "show_message_box",
                    side_effect=_record_dialog,
                ),
            ):
                self.assertFalse(plugin.uiUtils.open_synthesizer_dialog())
            self.assertNotIn("Select Synthesizer dialog class was not found.", seenTranslated)
            self.assertIn("The Select Synthesizer dialog could not be opened.", seenTranslated)
            self.assertEqual(1, len(shownDialogs))
        finally:
            if origDlgA is not None:
                guiMod.settingsDialogs.SynthesizerSelectionDialog = origDlgA
            if origDlgB is not None:
                guiMod.settingsDialogs.SynthesizerDialog = origDlgB

        # 2. Automatic update check skips notification if a modal dialog is already open.
        updateGuiMod = plugin.updateGui
        removedManifests: list[Any] = []
        promptCalls: list[Any] = []
        controller, _fakeUpdate, checkResult = self._make_update_check_fixture(
            updateGuiMod._CHECK_MODE_AUTOMATIC, version="9.9"
        )
        with (
            mock.patch.object(updateGuiMod, "is_windows_store_nvda", return_value=False),
            mock.patch.object(updateGuiMod, "is_modal_dialog_open", return_value=True),
            mock.patch.object(plugin.updater, "remove_update_manifest", side_effect=removedManifests.append),
            mock.patch.object(controller, "_show_update_available_dialog", side_effect=promptCalls.append),
            mock.patch.object(updateGuiMod, "_finish_update_check"),
        ):
            controller._finish_check(checkResult)
        self.assertEqual([checkResult], removedManifests)
        self.assertEqual([], promptCalls)

        # 3. VoiceManagerDialog: stale pending remove cleared on new check; dependent failure blocks base removal; non-vetoable on_close destroys.
        basePkg = self._make_voice_package(
            "fr-fr-x-multi",
            speakers=({"speaker": "fr1", "name": "French 1", "gender": "female"},),
        )
        depPkg = self._make_voice_package(
            "fr-fr-x-extra",
            file_id="fr-extra",
            sha="1" * 64,
            compressed_size=50,
            dependent_voice_id=basePkg.id,
        )
        vm = plugin.voiceManager.VoiceManagerDialog.__new__(plugin.voiceManager.VoiceManagerDialog)
        vm.installedList = None
        vm.installedPackages = [basePkg]
        vm._allUsableInstalledPackages = [basePkg]
        vm._pendingRemoveAfterSynthSwitch = [depPkg]
        vm._pendingRemoveTimer = None
        vm._closing = False
        vm._is_google_synth_current = lambda: False
        vm._checked_packages = lambda lst, pkgs: [basePkg]
        vm._with_installed_dependents = lambda pkgs: list(pkgs)
        vm._removes_all_usable_voices = lambda pkgs: True
        vm._dependents_first = lambda pkgs: list(pkgs)
        vm._confirm_remove_last_inactive_voice = lambda pkgs: True
        removedTargets: list[list[Any]] = []
        vm._remove_packages = lambda pkgs: removedTargets.append(list(pkgs))
        vm.on_remove_selected(None)  # type: ignore[arg-type]
        self.assertIsNone(vm._pendingRemoveAfterSynthSwitch)
        self.assertEqual([[basePkg]], removedTargets)

        # _remove_packages skips basePkg when depPkg failed removal.
        vmDeps = plugin.voiceManager.VoiceManagerDialog.__new__(plugin.voiceManager.VoiceManagerDialog)
        vmDeps._closing = False
        vmDeps.isBusy = False
        vmDeps._user_friendly_error_message = lambda exc: str(exc)
        vmDeps._refresh_buttons = lambda: None
        vmDeps._notify_synth_catalog_changed = lambda: None
        vmDeps.reload_catalog = lambda **kw: None
        vmDeps.set_status = lambda *a, **k: None
        vmDeps.installedPackages = [depPkg, basePkg]
        vmDeps._allUsableInstalledPackages = [basePkg]
        vmDeps.progressBar = SimpleNamespace(SetRange=lambda _n: None, SetValue=lambda _n: None)
        removedOrder: list[str] = []
        donePayload: list[Any] = []

        def fake_remove_pkg(pkg: Any) -> None:
            removedOrder.append(pkg.id)
            if pkg.id == depPkg.id:
                raise OSError("locked")

        vmDeps._run_worker = lambda work, done, _msg, **_kw: donePayload.append(work())
        with (
            mock.patch.object(plugin.voiceManager.log, "error") as mockRemoveLogError,
            mock.patch.object(plugin.voiceManager.voice_store, "remove_package", side_effect=fake_remove_pkg),
        ):
            plugin.voiceManager.VoiceManagerDialog._remove_packages(vmDeps, [depPkg, basePkg])
        self.assertEqual([depPkg.id], removedOrder)
        self.assertEqual(0, donePayload[0]["succeeded"])
        self.assertEqual([depPkg.id, basePkg.id], [pid for pid, _msg in donePayload[0]["failed"]])
        self.assertEqual("locked", donePayload[0]["failed"][1][1])
        mockRemoveLogError.assert_any_call(
            "Cannot remove %s because dependent package %s could not be removed.",
            basePkg.id,
            depPkg.id,
        )

        supportedDepPkg = self._make_voice_package(
            "fr-fr-x-multi-lemonbalm",
            file_id="fr-lemonbalm",
            sha="2" * 64,
            compressed_size=50,
            dependent_voice_id=basePkg.id,
        )
        unsupportedDepPkg = self._make_voice_package(
            "fr-fr-x-multi-locomel",
            file_id="fr-locomel",
            sha="3" * 64,
            compressed_size=50,
            dependent_voice_id=basePkg.id,
        )
        vm._allInstalledPackages = [basePkg, supportedDepPkg, unsupportedDepPkg]
        self.assertEqual(
            [supportedDepPkg],
            plugin.voiceManager.VoiceManagerDialog._direct_installed_dependents(vm, basePkg),
        )

        # on_close with CanVeto() == False calls prepare_for_shutdown and Destroy() even while busy.
        vmClose = plugin.voiceManager.VoiceManagerDialog.__new__(plugin.voiceManager.VoiceManagerDialog)
        vmClose.isBusy = True
        closeEvents: list[str] = []
        vmClose.prepare_for_shutdown = lambda: closeEvents.append("shutdown")
        vmClose.Destroy = lambda: closeEvents.append("destroy")
        vmClose.on_close(SimpleNamespace(CanVeto=lambda: False, Veto=lambda: closeEvents.append("veto")))  # type: ignore[arg-type]
        self.assertEqual(["shutdown", "destroy"], closeEvents)

        # 4. Settings panel onPanelActivated refreshes changed speaker catalog while preserving edits.
        settingsMod = plugin.settingsModule
        panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        enSpeakerOld = SimpleNamespace(id="en-us:old", name="Old EN", language="en-US")
        enSpeakerNew = SimpleNamespace(id="en-us:new", name="New EN", language="en-US")
        frSpeaker = SimpleNamespace(id="fr-fr:fr1", name="French 1", language="fr-FR")
        panel._speakersByLanguage = {"en-US": [enSpeakerOld]}
        panel._languageValues = ["en-US"]
        panel._languageCounts = {"en-US": 1}
        panel._savedAutoLanguageCandidates = ["en-US"]
        panel._speechDefaults = {
            "voice": "en-us:old",
            "rate": 50,
            "rateBoost": False,
            "pitch": 50,
            "volume": 100,
            "capPitchChange": 30,
            "sayCapForCapitals": False,
            "beepForCapitals": False,
            "useSpellingFunctionality": True,
        }
        panel._autoLanguageProfiles = {"en-US": {"enabled": True, "voice": "en-us:old", "rate": 65}}
        panel._selectedAutoLanguageProfileIndex = 0
        panel._installed_speakers_by_language = lambda: {"en-US": [enSpeakerOld, enSpeakerNew], "fr-FR": [frSpeaker]}
        choicesAdded: list[str] = []
        selBox = [0]
        panel.autoProfileLanguageChoice = SimpleNamespace(
            Clear=lambda: choicesAdded.clear(),
            Append=lambda label: choicesAdded.append(label),
            SetSelection=lambda idx: selBox.__setitem__(0, idx),
            GetSelection=lambda: selBox[0],
        )
        panel._store_selected_auto_language_profile = lambda idx: None
        panel._selected_auto_language_profile = lambda idx: (
            panel._languageValues[idx] if 0 <= idx < len(panel._languageValues) else None
        )
        panel._ensure_auto_language_profiles = lambda: (
            settingsMod.GoogleTtsSettingsPanel._ensure_auto_language_profiles(panel)
        )
        panel._refresh_preferred_language_choices = lambda: None
        panel._load_selected_auto_language_profile = lambda: None
        panel._refresh_auto_language_controls = lambda: None
        panel._refresh_installed_catalog_in_panel()
        self.assertEqual(["en-US", "fr-FR"], panel._languageValues)
        self.assertEqual(65, panel._autoLanguageProfiles["en-US"]["rate"])

        # 5. _update_value_for_control refreshes voice choices too.
        plugin._patch_read_only_text_setting()
        try:
            autoMixin = self.stubs["gui.settingsDialogs"].AutoSettingsMixin
            vOld = SimpleNamespace(id="en-US", displayName="English")
            vNew = SimpleNamespace(id="vi-VN", displayName="Vietnamese")
            cleared: list[bool] = []
            appended: list[str] = []
            voicePanel = SimpleNamespace(
                _voices=[vOld],
                voiceList=SimpleNamespace(Clear=lambda: cleared.append(True), Append=lambda s: appended.append(s)),
            )
            voiceSetting = SimpleNamespace(id="voice")
            voiceStorage = SimpleNamespace(name=plugin.SYNTH_NAME, availableVoices={"en-US": vOld, "vi-VN": vNew})
            autoMixin._updateValueForControl(voicePanel, voiceSetting, voiceStorage)
            self.assertEqual([True], cleared)
            self.assertEqual(["English", "Vietnamese"], appended)
            self.assertEqual([vOld, vNew], voicePanel._voices)
        finally:
            plugin._unpatch_read_only_text_setting()

        # 6. Auto-language spelling sequence survives EndUtteranceCommand & returns from foreign char ("aあb").
        cmds = self.stubs["speech.commands"]
        fakeSpellSynth = SimpleNamespace(
            name=plugin.SYNTH_NAME,
            voice="en-US",
            availableVoices={"en-US": object(), "ja-JP": object()},
            _auto_language_detection_enabled=lambda: True,
            _auto_language_candidates=lambda: ["en-US", "ja-JP"],
            _auto_language_preferred=lambda _candidates, _base: "en-US",
        )
        with self._auto_profile_env(synth=fakeSpellSynth, patchHooks=False):
            seq = [
                plugin._GoogleTtsProfileLangCommand("en-US", spelling=True),
                cmds.CharacterModeCommand(True),
                "a",
                cmds.EndUtteranceCommand(),
                cmds.CharacterModeCommand(True),
                "あ",
                cmds.EndUtteranceCommand(),
                cmds.CharacterModeCommand(True),
                "b",
            ]
            out = plugin._filter_auto_language_speech_sequence(seq)
        langTags = [
            x.language if isinstance(x, plugin._GoogleTtsProfileLangCommand) else plugin._google_lang_change_language(x)
            for x in out
            if isinstance(x, (cmds.LangChangeCommand, plugin._GoogleTtsProfileLangCommand))
        ]
        self.assertEqual(["en-US", "ja-JP", "en-US"], langTags)

    def test_speak_text_slow_consumer_nonblocking_segment_end_and_player_serialization(self) -> None:
        stateLock = threading.Lock()
        activeOps = 0
        maxConcurrentOps = 0
        timeline: list[str] = []

        def enter_player_op() -> None:
            nonlocal activeOps, maxConcurrentOps
            with stateLock:
                activeOps += 1
                if activeOps > maxConcurrentOps:
                    maxConcurrentOps = activeOps

        def exit_player_op() -> None:
            nonlocal activeOps
            with stateLock:
                activeOps -= 1

        # 1. Long utterance (>2.0s real-time WavePlayer drain) must wait without
        # bleeding audio into the next utterance, starving cache, or racing WavePlayer.feed.
        slowChunk = b"\x10\x20" * 2400
        fastChunk = b"\x20\x30" * 2400

        def slow_feed(pcm: bytes) -> None:
            enter_player_op()
            try:
                if pcm == slowChunk:
                    timeline.append("start-1")
                    time.sleep(2.15)
                    timeline.append("end-1")
                elif pcm == fastChunk:
                    timeline.append("start-2")
                    timeline.append("end-2")
                else:
                    timeline.append("silence")
            finally:
                exit_player_op()

        def sync_op() -> None:
            enter_player_op()
            try:
                timeline.append("sync")
            finally:
                exit_player_op()

        slowPlayer = self._make_fake_player(feed=slow_feed, sync=sync_op, idle=sync_op)

        def sequential_speak(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            **kwargs: Any,
        ) -> dict[str, Any]:
            onAudio(slowChunk if "First" in text else fastChunk)
            return {"success": True, "done": True, "segmentEnds": 0}

        driver = self._make_real_driver(bridgeSpeak=sequential_speak, player=slowPlayer)
        opts = driver._speech_options(50, 50, 100, "en1", False)
        t0 = time.monotonic()
        driver._speak_text("First long utterance.", opts, threading.Event())
        elapsedFirst = time.monotonic() - t0
        driver._feed_silence(20)
        driver._sync_player()
        driver._speak_text("Second utterance.", opts, threading.Event())

        self.assertGreaterEqual(elapsedFirst, 2.05)
        self.assertEqual(["start-1", "end-1", "silence", "sync", "start-2", "end-2"], timeline)
        self.assertEqual(1, maxConcurrentOps)
        firstKey = driver._short_cache_key(
            "First long utterance.", opts, None, self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN
        )
        self.assertIn(firstKey, driver._shortAudioCache)
        self.assertEqual(slowChunk, driver._shortAudioCache[firstKey])

        # 2. on_segment_end() must not block the bridge/CDP reader thread even while
        # WavePlayer.feed() is stalled on segment 0, yet FIFO ordering stays intact.
        seg0Started = threading.Event()
        seg0Release = threading.Event()
        segEndDuration: list[float] = []
        fedSegChunks: list[bytes] = []
        seg0Chunk = b"\x01\x02" * 2400
        seg1Chunk = b"\x03\x04" * 2400

        def gated_feed(pcm: bytes) -> None:
            fedSegChunks.append(pcm)
            if pcm == seg0Chunk:
                seg0Started.set()
                seg0Release.wait(timeout=2.0)

        def nonblocking_segment_speak(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            *,
            onSegmentEnd: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            onAudio(seg0Chunk)
            self.assertTrue(seg0Started.wait(timeout=1.0))
            start = time.monotonic()
            if onSegmentEnd is not None:
                onSegmentEnd()
            segEndDuration.append(time.monotonic() - start)
            onAudio(seg1Chunk)
            seg0Release.set()
            return {"success": True, "done": True, "segmentEnds": 1}

        segDriver = self._make_real_driver(
            bridgeSpeak=nonblocking_segment_speak,
            player=self._make_fake_player(feed=gated_feed),
        )
        segDriver._speak_text(
            "Segment zero. Segment one.",
            opts,
            threading.Event(),
            hiddenSegments=["Segment zero. ", "Segment one."],
        )
        self.assertEqual(1, len(segEndDuration))
        self.assertLess(segEndDuration[0], 0.1)
        self.assertEqual([seg0Chunk, seg1Chunk], fedSegChunks)

        # 3. Concurrent feed/silence/sync serialize on _player_feed_lock (no concurrent
        # WavePlayer.feed/sync/idle -> 0x88890007 prevention) while pause()/cancel() stay unblocked
        # and cancel() wakes & joins audioConsumer without leaking threads.
        concActive = 0
        concMax = 0
        feedEntered = threading.Event()
        feedStopped = threading.Event()
        opEvents: list[str] = []

        def blocking_feed(pcm: bytes) -> None:
            nonlocal concActive, concMax
            with stateLock:
                concActive += 1
                if concActive > concMax:
                    concMax = concActive
            try:
                opEvents.append("feed-enter")
                feedEntered.set()
                feedStopped.wait(timeout=2.0)
            finally:
                with stateLock:
                    concActive -= 1

        def blocked_idle() -> None:
            nonlocal concActive, concMax
            with stateLock:
                concActive += 1
                if concActive > concMax:
                    concMax = concActive
            try:
                opEvents.append("idle")
            finally:
                with stateLock:
                    concActive -= 1

        def wake_stop() -> None:
            opEvents.append("stop")
            feedStopped.set()

        cancelDriver = self._make_real_driver(
            player=self._make_fake_player(
                feed=blocking_feed,
                idle=blocked_idle,
                sync=blocked_idle,
                pause=lambda sw: opEvents.append(f"pause-{sw}"),
                stop=wake_stop,
            )
        )
        reqCancel = threading.Event()
        cancelDriver._activeCancelEvent = reqCancel

        def bridge_blocked_speak(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            **kwargs: Any,
        ) -> dict[str, Any]:
            onAudio(b"\x05\x06" * 2400)
            cancelEvent.wait(timeout=2.0)
            return {"success": False, "cancelled": True, "done": False, "segmentEnds": 0}

        cancelDriver._bridge.speak = bridge_blocked_speak
        workerExc: list[BaseException] = []

        def run_speak() -> None:
            try:
                cancelDriver._speak_text("Blocked long speech.", opts, reqCancel)
            except BaseException as exc:
                workerExc.append(exc)

        speakThread = threading.Thread(target=run_speak, daemon=True)
        competingThread: threading.Thread | None = None
        speakThread.start()
        try:
            self.assertTrue(feedEntered.wait(timeout=1.0))

            # Competing feeder/sync thread must block on _player_feed_lock until feed exits
            # and then bail on _active_cancel_set().
            competingStarted = threading.Event()
            competingDone = threading.Event()

            def run_competing_player_ops() -> None:
                competingStarted.set()
                cancelDriver._feed_silence(20)
                cancelDriver._sync_player()
                competingDone.set()

            competingThread = threading.Thread(target=run_competing_player_ops, daemon=True)
            competingThread.start()
            self.assertTrue(competingStarted.wait(timeout=1.0))

            # pause() and cancel() must NEVER deadlock behind _player_feed_lock.
            tCtrl = time.monotonic()
            cancelDriver.pause(True)
            cancelDriver.pause(False)
            cancelDriver.cancel()
            ctrlElapsed = time.monotonic() - tCtrl

            speakThread.join(timeout=1.0)
            competingThread.join(timeout=1.0)
            self.assertTrue(competingDone.wait(timeout=1.0))
            self.assertFalse(speakThread.is_alive())
            self.assertFalse(competingThread.is_alive())
            self.assertLess(ctrlElapsed, 0.25)
            self.assertEqual([], workerExc)
            self.assertEqual(1, concMax)
            self.assertNotIn("idle", opEvents)
            self.assertGreaterEqual(opEvents.count("stop"), 1)
            self.assertEqual(["feed-enter", "pause-True", "pause-False"], [e for e in opEvents if e != "stop"])
            self.assertEqual("feed-enter", opEvents[0])
            # Ensure consumerThread inside _speak_text exited before returning.
            self.assertFalse(
                any(t.is_alive() and t.name == "googleTtsForNvda.audioConsumer" for t in threading.enumerate())
            )
        finally:
            cancelDriver.cancel()
            speakThread.join(timeout=1.0)
            if competingThread is not None:
                competingThread.join(timeout=1.0)

    def test_wasm_timepoint_sample_splitting_waveplayer_ondone_and_checkpoint_cache(self) -> None:
        """Verify WASM sample-offset splits, WavePlayer.feed(onDone=...), cancel gating, and checkpoint caching."""
        fed_callbacks: list[tuple[bytes, Any]] = []
        notified: list[int] = []
        bridge_calls = 0

        def feed_with_ondone(pcmChunk: bytes, onDone: Any = None) -> None:
            fed_callbacks.append((pcmChunk, onDone))

        def fake_bridge_speak(
            _text: str,
            _options: dict[str, Any],
            onAudio: Any,
            cancelEvent: Any = None,
            onMark: Any = None,
            onSegmentEnd: Any = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            nonlocal bridge_calls
            bridge_calls += 1
            audibleChunk = b"\x00\x04" * 2400  # 2400 samples @ 24kHz = 100 ms
            silentTail = b"\x00\x00" * 7200  # 300 ms trailing silence
            for idx in range(10):
                if cancelEvent is not None and cancelEvent.is_set():
                    return {"success": False, "cancelled": True, "done": False, "segmentEnds": 0}
                if onMark is not None:
                    if idx == 0:
                        onMark(0, 240)
                    elif idx == 1:
                        onMark(5, 3600)
                    elif idx == 4:
                        onMark(10, 10800)
                    elif idx == 7:
                        onMark(16, 16800)
                onAudio(audibleChunk)
            onAudio(silentTail)
            if onSegmentEnd is not None:
                onSegmentEnd()
            return {"success": True, "done": True, "segmentEnds": 0}

        driver = self._make_real_driver(
            bridgeSpeak=fake_bridge_speak,
            player=self._make_fake_player(feed=feed_with_ondone),
            pauseMode=self.synthMod._PAUSE_MODE_SHORTEN_END_ONLY,
        )
        opts = driver._speech_options(50, 50, 100, "en1", False)
        text = "alpha beta gamma delta."
        pauseMode = self.synthMod._PAUSE_MODE_SHORTEN_END_ONLY
        cacheKey = driver._short_cache_key(text, opts, None, pauseMode)

        with mock.patch.object(
            self.stubs["synthDriverHandler"].synthIndexReached,
            "notify",
            side_effect=lambda **kw: notified.append(kw["index"]),
        ):
            # 1. Live stream splits PCM at sampleOffset and defers synthIndexReached until onDone runs.
            driver._speak_text(
                text,
                opts,
                threading.Event(),
                indexes=[(11, 5), (22, 10), (33, 16)],
                pauseShorteningMode=pauseMode,
            )
            self.assertEqual(1, bridge_calls)
            self.assertEqual([], notified)
            self.assertGreater(len(fed_callbacks), 4)

            bytesBeforeIndex: list[int] = []
            playedBytes = 0
            for chunkBytes, cb in fed_callbacks:
                playedBytes += len(chunkBytes)
                beforeCount = len(notified)
                if cb is not None:
                    cb()
                if len(notified) > beforeCount:
                    bytesBeforeIndex.append(playedBytes)
            self.assertEqual([11, 22, 33], notified)
            # Total bytes played before marks 5, 10, 16 match exact sample offsets (7200, 21600, 33600).
            self.assertEqual([7200, 21600, 33600], bytesBeforeIndex)

            cachedCheckpoints = driver._get_cached_timepoints(cacheKey)
            self.assertEqual(((0, 480), (5, 7200), (10, 21600), (16, 33600)), cachedCheckpoints)

            # 2. Cache hit skips bridge.speak while reproducing exact split byte boundaries on onDone.
            fed_callbacks.clear()
            notified.clear()
            driver._speak_text(
                text,
                opts,
                threading.Event(),
                indexes=[(101, 5), (102, 10), (103, 16)],
                pauseShorteningMode=pauseMode,
            )
            self.assertEqual(1, bridge_calls)
            self.assertEqual([], notified)
            cachedBytesBeforeIndex: list[int] = []
            playedBytes = 0
            for chunkBytes, cb in fed_callbacks:
                playedBytes += len(chunkBytes)
                beforeCount = len(notified)
                if cb is not None:
                    cb()
                if len(notified) > beforeCount:
                    cachedBytesBeforeIndex.append(playedBytes)
            self.assertEqual([101, 102, 103], notified)
            self.assertEqual([7200, 21600, 33600], cachedBytesBeforeIndex)

            driver._clear_short_audio_cache()
            self.assertIsNone(driver._get_cached_timepoints(cacheKey))

            # 3. Late onDone callbacks after cancelEvent must not notify synthIndexReached.
            fed_callbacks.clear()
            notified.clear()
            cancelEv = threading.Event()
            driver._speak_text(
                text,
                opts,
                cancelEv,
                indexes=[(201, 5), (202, 10), (203, 16)],
                pauseShorteningMode=self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN,
            )
            self.assertEqual([], notified)
            cancelEv.set()
            for _chunkBytes, cb in fed_callbacks:
                if cb is not None:
                    cb()
            self.assertEqual([], notified)

            # 4. Pre-block early marks buffered by PcmSilenceShortener (< 120 samples) must defer until first onDone.
            fed_callbacks.clear()
            notified.clear()
            driver._bridge = SimpleNamespace(
                speak=lambda _t, _o, onAudio, _cancel, onMark=None, **_kw: (
                    onMark(2, 100) if onMark is not None else None,
                    onAudio(b"\x00\x04" * 2400),
                    {"success": True, "done": True, "segmentEnds": 0},
                )[-1]
            )
            driver._speak_text(
                "hi there",
                opts,
                threading.Event(),
                indexes=[(401, 2)],
                pauseShorteningMode=self.synthMod._PAUSE_MODE_SHORTEN_ALL,
            )
            self.assertEqual([], notified)
            for _chunkBytes, cb in fed_callbacks:
                if cb is not None:
                    cb()
            self.assertEqual([401], notified)

            # 5. Fake players without onDone parameter still receive indexes synchronously without hanging.
            notified.clear()
            driver._bridge = SimpleNamespace(speak=fake_bridge_speak)
            driver._player = self._make_fake_player()
            driver._speak_text(
                "legacy fake player.",
                opts,
                threading.Event(),
                indexes=[(301, 5), (302, 12)],
                pauseShorteningMode=self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN,
            )
            self.assertEqual([301, 302], notified)

    def test_nvda_logging_alignment_levels_strict_exception_and_synth_driver_category(self) -> None:
        plugin = self.pluginMod
        synthMod = self.synthMod
        uiUtils = plugin.uiUtils
        langUtils = synthMod.language_utils
        shimLogger = self.stubs["logHandler"].log

        # 1. All runtime & plugin modules bind NVDA's shared logHandler.log (not module-named loggers).
        for module in (
            synthMod,
            synthMod.bridge,
            synthMod.standby,
            synthMod.voice_store,
            synthMod.language_detector,
            synthMod._TEXT_SEGMENTER.__class__.__module__
            and sys.modules[synthMod._TEXT_SEGMENTER.__class__.__module__],
            synthMod.standby.DirectoryChangeWatcher.__module__
            and sys.modules[synthMod.standby.DirectoryChangeWatcher.__module__],
            plugin,
            plugin.settings,
            plugin.updateGui,
            plugin.voiceManager,
            plugin.updater,
        ):
            self.assertIs(shimLogger, module.log)

        # 2. ensure_nvda_logger_methods preserves native NVDA loggers verbatim while polyfilling plain loggers.
        nativeLikeLogger = SimpleNamespace(debugWarning=lambda *a, **k: None, io=lambda *a, **k: None)
        self.assertIs(nativeLikeLogger, langUtils.ensure_nvda_logger_methods(nativeLikeLogger))
        standaloneLogger = logging.getLogger("googleTtsForNvda.standaloneLoggingTest")
        wrappedLogger = langUtils.ensure_nvda_logger_methods(standaloneLogger)
        self.assertIs(standaloneLogger, wrappedLogger)
        with self.assertLogs(wrappedLogger, level=langUtils.NVDA_LOG_LEVEL_DEBUGWARNING) as dwLogs:
            wrappedLogger.debugWarning("fallback %s", "warning")
        self.assertIn("DEBUGWARNING", dwLogs.output[0])
        self.assertIn("fallback warning", dwLogs.output[0])

        # 3. uiUtils.open_web_url works under NVDA's Logger.exception signature (no *args).
        strictOpenLogger = _NvdaStrictLogger()
        manualDialogs: list[str] = []
        with (
            mock.patch.dict(sys.modules, {"logHandler": SimpleNamespace(log=strictOpenLogger)}),
            mock.patch.object(uiUtils.webbrowser, "open", side_effect=OSError("no browser")),
            mock.patch.object(
                uiUtils,
                "show_manual_web_url_dialog",
                side_effect=lambda url, **kw: manualDialogs.append(url),
            ),
        ):
            self.assertFalse(uiUtils.open_web_url(uiUtils.PAYPAL_DONATE_URL, logContext="PayPal link"))
        self.assertEqual([uiUtils.PAYPAL_DONATE_URL], manualDialogs)
        self.assertTrue(any("PayPal link" in entry for entry in strictOpenLogger.warnings))

        # 4. Per-utterance speech group & cache debug logs respect NVDA debugLog["synthDriver"].
        driver = self._make_real_driver()
        opts = {
            "voiceName": "en-a",
            "lang": "en-US",
            "rate": 1.0,
            "artificialRate": 1.0,
            "pitch": 1.0,
            "postPitch": 1.0,
            "volume": 1.0,
            "outputGain": 1.0,
            "voiceId": "en1",
        }
        speechLogger = logging.getLogger("googleTtsForNvda.synthDebugCategoryTest")
        langUtils.ensure_nvda_logger_methods(speechLogger)
        driver._bridge = SimpleNamespace(
            speak=lambda _t, _o, onAudio, _cancel, **_kw: (
                onAudio(b"\x00\x04" * 2400),
                {"success": True, "done": True, "segmentEnds": 0},
            )[-1]
        )
        configMod = self.stubs["config"]
        savedDebugLog = configMod.conf.get("debugLog")
        try:
            with mock.patch.object(synthMod, "log", speechLogger):
                configMod.conf["debugLog"] = {"synthDriver": False}
                with self.assertLogs(speechLogger, level="DEBUG") as disabledLogs:
                    speechLogger.debug("marker")
                    driver._speak_text(
                        "hello.",
                        opts,
                        threading.Event(),
                        pauseShorteningMode=synthMod._PAUSE_MODE_DO_NOT_SHORTEN,
                    )
                self.assertFalse(any("Google TTS speech group" in line for line in disabledLogs.output))

                configMod.conf["debugLog"] = {"synthDriver": True}
                with self.assertLogs(speechLogger, level="DEBUG") as enabledLogs:
                    driver._speak_text(
                        "hello again.",
                        opts,
                        threading.Event(),
                        pauseShorteningMode=synthMod._PAUSE_MODE_DO_NOT_SHORTEN,
                    )
                self.assertTrue(any("Google TTS speech group" in line for line in enabledLogs.output))
        finally:
            if savedDebugLog is None:
                configMod.conf.pop("debugLog", None)
            else:
                configMod.conf["debugLog"] = savedDebugLog

        # 5. Corrupt voice verification cache logs DEBUGWARNING (level 15).
        with tempfile.TemporaryDirectory() as tmpDir:
            badCache = Path(tmpDir) / "verified_voices.json"
            badCache.write_text("{corrupt", encoding="utf-8")
            with (
                mock.patch.object(synthMod.voice_store, "_verification_cache_path", return_value=badCache),
                mock.patch.object(synthMod.voice_store, "_persistentVerifiedPackageCache", None),
                mock.patch.object(synthMod.voice_store, "log", standaloneLogger),
                self.assertLogs(standaloneLogger, level=15) as cacheLogs,
            ):
                loadedCache = synthMod.voice_store._load_persistent_verification_cache()
            self.assertEqual({}, loadedCache)
            self.assertTrue(any("DEBUGWARNING" in entry for entry in cacheLogs.output))

    def test_settings_prune_voice_manager_profile_reset_and_say_all_idempotency(self) -> None:
        plugin = self.pluginMod
        settingsMod = plugin.settings
        vmMod = plugin.voiceManager

        # 1. Settings panel prunes uninstalled languages from _autoLanguageProfiles on catalog refresh.
        panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        panel._speakersByLanguage = {
            "en-US": [SimpleNamespace(id="en1", name="English 1", language="en-US")],
            "fr-FR": [SimpleNamespace(id="fr1", name="French 1", language="fr-FR")],
        }
        panel._languageValues = ["en-US", "fr-FR"]
        panel._languageCounts = {"en-US": 1, "fr-FR": 1}
        panel._autoLanguageProfiles = {"en-US": {"enabled": True}, "fr-FR": {"enabled": True}}
        panel._selectedAutoLanguageProfileIndex = 0
        panel._loadingAutoLanguageProfile = False
        panel._installed_speakers_by_language = lambda: {
            "en-US": [SimpleNamespace(id="en1", name="English 1", language="en-US")]
        }
        panel._store_selected_auto_language_profile = lambda _idx: None
        panel._ensure_auto_language_profiles = lambda: None
        panel._refresh_preferred_language_choices = lambda: None
        panel._load_selected_auto_language_profile = lambda: None
        panel._refresh_auto_language_controls = lambda: None
        panel.autoProfileLanguageChoice = SimpleNamespace(
            Clear=lambda: None,
            Append=lambda _label: None,
            SetSelection=lambda _idx: None,
            GetSelection=lambda: 0,
        )
        panel._refresh_installed_catalog_in_panel()
        self.assertEqual(["en-US"], list(panel._autoLanguageProfiles))

        # 2. VoiceManager resets candidates and preserves preferred case-insensitively even when profiles JSON is invalid.
        vm = vmMod.VoiceManagerDialog.__new__(vmMod.VoiceManagerDialog)
        vm._allUsableInstalledPackages = [
            self._make_voice_package(
                "en-us-x-multi",
                speakers=({"speaker": "en1", "name": "English 1", "gender": "female"},),
            )
        ]
        section = {
            "autoLanguageProfiles": "{broken-json",
            "autoLanguagePreferred": "en-us",
            "autoLanguageCandidates": "fr-FR,en-US",
        }
        fakeConf = {vmMod.browserBridge.CONFIG_SECTION: section}
        with mock.patch.object(vmMod.config, "conf", fakeConf):
            self.assertTrue(vm._reset_auto_language_profile_variants_if_removed({"fr-fr-x-multi"}))
        self.assertEqual("en-US", section["autoLanguagePreferred"])
        self.assertEqual("en-US", section["autoLanguageCandidates"])

        # 3. Repeated sayAll.initialize() does not double-wrap SayAllHandler speak/speakWithoutPauses.
        sayAllMod = self.stubs["speech.sayAll"]
        origHandler = getattr(sayAllMod, "SayAllHandler", None)
        origInit = getattr(sayAllMod, "initialize", None)
        origSayAllAttr = plugin.sayAllModule
        swpCalls: list[Any] = []

        def _fake_swp(seq: Any, *a: Any, **k: Any) -> bool:
            swpCalls.append(seq)
            return True

        swpObj = SimpleNamespace(
            speak=lambda seq, *a, **k: None,
            speakWithoutPauses=_fake_swp,
        )
        fakeSayAll = SimpleNamespace(
            SayAllHandler=SimpleNamespace(speechWithoutPausesInstance=swpObj),
            initialize=lambda: None,
        )
        try:
            plugin._unpatch_auto_language_voice_dictionary()
            plugin.sayAllModule = fakeSayAll
            plugin._patch_auto_language_voice_dictionary()
            firstSpeak = swpObj.speak
            firstSwp = swpObj.speakWithoutPauses
            fakeSayAll.initialize()
            self.assertIs(firstSpeak, swpObj.speak)
            self.assertIs(firstSwp, swpObj.speakWithoutPauses)
            fakeSayAll.initialize()
            self.assertIs(firstSpeak, swpObj.speak)
            self.assertIs(firstSwp, swpObj.speakWithoutPauses)
            self.assertTrue(swpObj.speakWithoutPauses(["Hi"]))
            self.assertEqual([["Hi"]], swpCalls)
        finally:
            plugin._unpatch_auto_language_voice_dictionary()
            plugin.sayAllModule = origSayAllAttr
            if origHandler is not None:
                sayAllMod.SayAllHandler = origHandler
            if origInit is not None:
                sayAllMod.initialize = origInit

    def test_synth_driver_terminate_calls_super_terminate_compat(self) -> None:
        baseSynthCls = self.stubs["synthDriverHandler"].SynthDriver
        terminateCalls: list[str] = []
        originalTerminate = baseSynthCls.terminate
        driver = self._make_real_driver()
        try:
            baseSynthCls.terminate = lambda self_arg: terminateCalls.append("zero_arg_driver_terminate")  # type: ignore[method-assign]
            driver.terminate("futureArg", futureKw=1)
            self.assertEqual(["zero_arg_driver_terminate"], terminateCalls)
        finally:
            baseSynthCls.terminate = originalTerminate  # type: ignore[method-assign]

    def test_nvda_2024_1_missing_filter_speech_sequence_fallback(self) -> None:
        plugin = self.pluginMod
        speechPkg = self.stubs["speech"]
        extensionsMod = speechPkg.extensions
        speechMod = self.stubs["speech.speech"]
        hadFilterAttr = hasattr(extensionsMod, "filter_speechSequence")
        originalFilterExt = getattr(extensionsMod, "filter_speechSequence", None)
        wasRegistered = bool(plugin._autoLanguageSpeechFilterRegistered)
        wasPatched = plugin._originalSpeechProcessText is not None
        spokenCalls: list[list[Any]] = []

        def fake_speak(speechSequence: Any, *args: Any, **kwargs: Any) -> None:
            spokenCalls.append(list(speechSequence))

        class _AutoLangSynth:
            name = plugin.SYNTH_NAME
            voice = "en-US"
            availableVoices = {"en-US": SimpleNamespace(id="en-US")}

            @staticmethod
            def _auto_language_detection_enabled() -> bool:
                return True

            @staticmethod
            def _auto_language_candidates() -> list[str]:
                return ["en-US"]

            @staticmethod
            def _auto_language_preferred(candidates: list[str], voice: str) -> str:
                return "en-US"

        try:
            plugin._unregister_auto_language_speech_filter()
            plugin._unpatch_auto_language_voice_dictionary()
            if hadFilterAttr:
                delattr(extensionsMod, "filter_speechSequence")
            origInnerSpeak = speechMod.speak
            origPkgSpeak = speechPkg.speak
            speechMod.speak = fake_speak
            speechPkg.speak = fake_speak
            try:
                plugin._register_auto_language_speech_filter()
                self.assertFalse(plugin._autoLanguageSpeechFilterRegistered)
                plugin._patch_auto_language_voice_dictionary()
                fakeSynth = _AutoLangSynth()
                with (
                    mock.patch.object(plugin.synthDriverHandler, "getSynth", return_value=fakeSynth),
                    mock.patch.object(
                        plugin.language_profiles,
                        "normalize_mathematical_alphanumeric",
                        side_effect=lambda s: f"NORM:{s}",
                    ),
                ):
                    speechPkg.speak([plugin.LangChangeCommand("fr-FR"), "hello"])
                self.assertEqual([["NORM:hello"]], spokenCalls)
            finally:
                plugin._unpatch_auto_language_voice_dictionary()
                plugin._unregister_auto_language_speech_filter()
                speechMod.speak = origInnerSpeak
                speechPkg.speak = origPkgSpeak
        finally:
            if hadFilterAttr:
                extensionsMod.filter_speechSequence = originalFilterExt
            if wasRegistered:
                plugin._register_auto_language_speech_filter()
            if wasPatched:
                plugin._patch_auto_language_voice_dictionary()

    def test_resolve_voice_dict_uses_get_dictionary_definition_without_private_list(self) -> None:
        plugin = self.pluginMod
        speechDictMod = self.stubs["speechDictHandler"]
        defsMod = speechDictMod.definitions
        hadGetDef = hasattr(defsMod, "getDictionaryDefinition")
        origGetDef = getattr(defsMod, "getDictionaryDefinition", None)
        hadDefsList = hasattr(defsMod, "_speechDictDefinitions")
        origDefsList = getattr(defsMod, "_speechDictDefinitions", None)
        hadTypes = hasattr(speechDictMod, "types")
        origTypes = getattr(speechDictMod, "types", None)
        voiceDict = ["entry1"]
        voiceDef = SimpleNamespace(name="voice", source="VOICE", dictionary=voiceDict)
        seenKeys: list[Any] = []

        def fake_get_definition(key: Any) -> Any:
            seenKeys.append(key)
            if key == "voice_token":
                return voiceDef
            raise KeyError(key)

        try:
            if hadDefsList:
                delattr(defsMod, "_speechDictDefinitions")
            speechDictMod.types = SimpleNamespace(DictionaryType=SimpleNamespace(VOICE="voice_token"))
            defsMod.getDictionaryDefinition = fake_get_definition
            resolvedDef, resolvedDict = plugin._resolve_nvda_voice_speech_dict()
            self.assertIs(voiceDef, resolvedDef)
            self.assertIs(voiceDict, resolvedDict)
            self.assertEqual(["voice_token"], seenKeys)
        finally:
            if hadGetDef:
                defsMod.getDictionaryDefinition = origGetDef
            elif hasattr(defsMod, "getDictionaryDefinition"):
                delattr(defsMod, "getDictionaryDefinition")
            if hadDefsList:
                defsMod._speechDictDefinitions = origDefsList
            if hadTypes:
                speechDictMod.types = origTypes
            elif hasattr(speechDictMod, "types"):
                delattr(speechDictMod, "types")

    def test_lang_change_reset_math_grapheme_process_text_error_and_2024_fallback(self) -> None:
        plugin = self.pluginMod
        cmds = self.stubs["speech.commands"]
        speechMod = self.stubs["speech.speech"]
        extensionsMod = self.stubs["speech.extensions"]

        # 1. _google_lang_change_command(None) must emit LangChangeCommand(None), not LangChangeCommand("en").
        resetCmd = plugin._google_lang_change_command(None)
        self.assertIsInstance(resetCmd, cmds.LangChangeCommand)
        self.assertIsNone(resetCmd.lang)

        # 2. Mathematical Alphanumeric single grapheme routes to Greek candidate via normalization.
        fakeSynth = self._make_auto_synth(
            plugin,
            _auto_language_candidates=lambda: ["en-US", "el-GR"],
            _auto_language_preferred=lambda candidates, fallback: "en-US",
        )
        with self._auto_profile_env(
            synth=fakeSynth,
            pluginConf={
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                plugin.CONFIG_AUTO_LANGUAGE_CANDIDATES: "en-US,el-GR",
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: (
                    '{"en-US": {"enabled": true, "voice": "en1"}, "el-GR": {"enabled": true, "voice": "el1"}}'
                ),
                plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "en-US",
            },
            patchHooks=False,
        ):
            filtered = plugin._filter_auto_language_speech_sequence(["\U0001d6fc"])
            langCmds = [x for x in filtered if isinstance(x, cmds.LangChangeCommand)]
            self.assertEqual(["el_GR"], [c.lang for c in langCmds])
            self.assertIn("α", filtered)

        # 3. process_text_with_auto_voice_dictionary invokes originalProcessText only ONCE if it raises.
        processCalls: list[tuple[Any, Any]] = []

        def failing_process_text(locale: Any, text: Any, *args: Any, **kwargs: Any) -> str:
            processCalls.append((locale, text))
            raise RuntimeError("boom in original processText")

        with (
            self._auto_profile_env(
                synth=fakeSynth,
                pluginConf={plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True},
                processTextFn=failing_process_text,
            ),
            self.assertRaisesRegex(RuntimeError, "boom in original processText"),
        ):
            speechMod.processText("en_US", "hello")
        self.assertEqual(1, len(processCalls))

        # 4. NVDA 2024.1 speak() fallback (no filter_speechSequence) emits _GoogleTtsProfileLangCommand.
        capturedSeqs: list[list[Any]] = []
        hadFilterAttr = hasattr(extensionsMod, "filter_speechSequence")
        origFilter = getattr(extensionsMod, "filter_speechSequence", None)
        try:
            if hadFilterAttr:
                delattr(extensionsMod, "filter_speechSequence")
            with self._auto_profile_env(
                synth=fakeSynth,
                pluginConf={
                    plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                    plugin.CONFIG_AUTO_LANGUAGE_CANDIDATES: "en-US,el-GR",
                    plugin.CONFIG_AUTO_LANGUAGE_PROFILES: (
                        '{"en-US": {"enabled": true, "voice": "en1"}, "el-GR": {"enabled": true, "voice": "el1"}}'
                    ),
                    plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "en-US",
                },
                speakFn=lambda seq, *a, **kw: capturedSeqs.append(list(seq)),
            ):
                speechMod.speak(["Hello world"])
            self.assertEqual(1, len(capturedSeqs))
            self.assertTrue(
                any(isinstance(x, plugin._GoogleTtsProfileLangCommand) for x in capturedSeqs[0]),
                capturedSeqs[0],
            )
        finally:
            if hadFilterAttr:
                extensionsMod.filter_speechSequence = origFilter

    def test_settings_profile_case_migration_chinese_candidates_secure_url_and_dialog_guards(self) -> None:
        settingsMod = self.pluginMod.settings
        voiceManagerMod = self.pluginMod.voiceManager
        updateGuiMod = self.pluginMod.updateGui
        uiUtils = self.pluginMod.uiUtils
        langUtils = self.synthMod.language_utils
        wxMod = self.stubs["wx"]
        globalVars = self.stubs["globalVars"]

        # 1. Case-variant profile keys are removed during migration and preferred lookup is case-insensitive.
        panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        panel._languageValues = ["en-US", "vi-VN"]
        panel._savedAutoLanguageCandidates = ["en-us", "vi-vn"]
        panel._savedAutoLanguagePreferred = "vi-vn"
        panel._preferredLanguageValues = ["en-US", "vi-VN"]
        panel._autoLanguageProfiles = {"en-us": {"enabled": True, "voice": "en1", "rate": 72}}
        panel._speechDefaults = {
            "voice": "en1",
            "rate": 50,
            "rateBoost": False,
            "pitch": 50,
            "volume": 100,
            "capPitchChange": 30,
            "sayCapForCapitals": False,
            "beepForCapitals": False,
            "useSpellingFunctionality": True,
        }
        panel._valid_profile_variant = lambda lang, voice: str(voice or f"{lang}-v1")
        panel._ensure_auto_language_profiles()
        self.assertIn("en-US", panel._autoLanguageProfiles)
        self.assertNotIn("en-us", panel._autoLanguageProfiles)
        self.assertEqual(72, panel._autoLanguageProfiles["en-US"]["rate"])

        selectedIndices: list[int] = []
        panel.preferredLanguageChoice = SimpleNamespace(SetSelection=lambda idx: selectedIndices.append(idx))
        panel._select_preferred_auto_language()
        self.assertEqual([1], selectedIndices)

        # 2. SynthDriver._auto_language_candidate_for_language routes zh-HK -> yue-HK and zh-TW -> cmn-TW.
        driver = self.synthMod.SynthDriver.__new__(self.synthMod.SynthDriver)
        self.assertEqual("yue-HK", driver._auto_language_candidate_for_language("zh-HK", ["cmn-CN", "yue-HK"]))
        self.assertEqual("cmn-TW", driver._auto_language_candidate_for_language("zh-TW", ["cmn-CN", "cmn-TW"]))

        # 3. VoiceManagerDialog.__init__ calls VoiceCatalog.load() before super().__init__ (no leaked dialog).
        superInitCalled: list[bool] = []
        origDialogInit = voiceManagerMod.nvdaControls.DPIScaledDialog.__init__
        origCatalogLoad = voiceManagerMod.VoiceCatalog.load
        try:
            voiceManagerMod.nvdaControls.DPIScaledDialog.__init__ = lambda self, *a, **kw: superInitCalled.append(True)
            voiceManagerMod.VoiceCatalog.load = classmethod(
                lambda cls: (_ for _ in ()).throw(RuntimeError("bad catalog"))
            )
            with self.assertRaisesRegex(RuntimeError, "bad catalog"):
                voiceManagerMod.VoiceManagerDialog(object(), lambda _dlg: None)
            self.assertEqual([], superInitCalled)
        finally:
            voiceManagerMod.nvdaControls.DPIScaledDialog.__init__ = origDialogInit
            voiceManagerMod.VoiceCatalog.load = origCatalogLoad

        # 4. _UpdateDownloadDialog._on_close ends modal on non-vetoable close event.
        dlDlg = updateGuiMod._UpdateDownloadDialog.__new__(updateGuiMod._UpdateDownloadDialog)
        dlDlg._finished = False
        cancelled: list[bool] = []
        endedWith: list[int] = []
        dlDlg._cancel_download = lambda: cancelled.append(True)
        dlDlg.IsModal = lambda: True
        dlDlg.EndModal = lambda code: endedWith.append(code)
        evt = SimpleNamespace(CanVeto=lambda: False, Veto=lambda: None, Skip=lambda: None)
        dlDlg._on_close(evt)
        self.assertEqual([True], cancelled)
        self.assertEqual([wxMod.ID_CANCEL], endedWith)

        # 5. _UpdateCheckController._finish_download shows error box BEFORE calling _finish_update_check().
        events: list[str] = []
        ctrl = updateGuiMod._UpdateCheckController("manual")
        origMsgBox = updateGuiMod._message_box
        origFinish = updateGuiMod._finish_update_check
        origRemoveManifest = updateGuiMod.updater.remove_update_manifest

        def _record_msgbox(*_args: Any, **_kwargs: Any) -> int:
            events.append("msgbox")
            return int(wxMod.ID_OK)

        try:
            updateGuiMod.updater.remove_update_manifest = lambda _r: None
            updateGuiMod._message_box = _record_msgbox
            updateGuiMod._finish_update_check = lambda: events.append("finish")
            ctrl._finish_download(RuntimeError("net fail"), SimpleNamespace(), object())
            self.assertEqual(["msgbox", "finish"], events)
        finally:
            updateGuiMod._message_box = origMsgBox
            updateGuiMod._finish_update_check = origFinish
            updateGuiMod.updater.remove_update_manifest = origRemoveManifest

        # 6. uiUtils.open_web_url refuses to open URLs in NVDA secure mode.
        origSecure = getattr(globalVars.appArgs, "secure", False)
        origWebOpen = uiUtils.webbrowser.open
        openedUrls: list[str] = []

        def _record_web_open(url: str, *_args: Any, **_kwargs: Any) -> bool:
            openedUrls.append(url)
            return True

        try:
            globalVars.appArgs.secure = True
            uiUtils.webbrowser.open = _record_web_open
            uiUtils.open_web_url("https://example.com")
            self.assertEqual([], openedUrls)
        finally:
            globalVars.appArgs.secure = origSecure
            uiUtils.webbrowser.open = origWebOpen

        # 7. show_message_box keeps YES default focus when YES_NO | CANCEL_DEFAULT is passed without wx.CANCEL.
        defaultButtons = _make_default_message_buttons(yesDefault=True, okDefault=True)
        capturedButtons: list[Any] = []

        class _FakeMessageDialog:
            def __init__(self, parent: Any, message: str, *, title: str, dialogType: Any, buttons: Any) -> None:
                capturedButtons.extend(buttons or [])

            def ShowModal(self) -> int:
                return int(_FakeReturnCode.YES)

        guiMod = self.stubs["gui"]
        origGuiMsg = getattr(guiMod, "message", None)
        origWxCancelDefault = getattr(wxMod, "CANCEL_DEFAULT", None)
        fakeCore = ModuleType("core")
        fakeCore._hasShutdownBeenTriggered = False  # type: ignore[attr-defined]
        try:
            wxMod.CANCEL_DEFAULT = 256
            fakeMsgMod = SimpleNamespace(
                MessageDialog=_FakeMessageDialog,
                DialogType=_FakeDialogType,
                DefaultButton=defaultButtons,
                ReturnCode=_FakeReturnCode,
                messageBox=getattr(guiMod, "messageBox", None),
            )
            guiMod.message = fakeMsgMod
            with mock.patch.dict(sys.modules, {"gui": guiMod, "gui.message": fakeMsgMod, "core": fakeCore}):
                langUtils.show_message_box(
                    "Confirm?",
                    "Title",
                    wxMod.YES | wxMod.NO | wxMod.CANCEL_DEFAULT,
                    None,
                )
            yesButtons = [b for b in capturedButtons if b.name == "YES"]
            self.assertEqual(1, len(yesButtons))
            self.assertTrue(yesButtons[0].defaultFocus)
        finally:
            if origGuiMsg is None:
                if hasattr(guiMod, "message"):
                    delattr(guiMod, "message")
            else:
                guiMod.message = origGuiMsg
            if origWxCancelDefault is None and hasattr(wxMod, "CANCEL_DEFAULT"):
                delattr(wxMod, "CANCEL_DEFAULT")
            elif origWxCancelDefault is not None:
                wxMod.CANCEL_DEFAULT = origWxCancelDefault

    def test_nvda_settings_ring_config_spec_param_command_and_internal_set_synth(self) -> None:
        plugin = self.pluginMod
        synthDriverHandler = self.stubs["synthDriverHandler"]
        globalVars = self.stubs["globalVars"]
        cmds = self.stubs["speech.commands"]
        driver = self._make_real_driver()

        # 1. Settings ring always has an eligible setting and valid ring-relative index under auto-language ON/OFF,
        #    and loadSettings() refreshes settingsRing when auto-language flips across a profile switch.
        ringUpdates: list[Any] = []
        hadRing = hasattr(globalVars, "settingsRing")
        origRing = getattr(globalVars, "settingsRing", None)
        try:
            globalVars.settingsRing = SimpleNamespace(updateSupportedSettings=ringUpdates.append)
            with self._patched_conf() as conf:
                conf[plugin.CONFIG_SECTION] = {plugin.CONFIG_AUTO_LANGUAGE_DETECTION: False}
                ringOff = [s for s in driver.supportedSettings if getattr(s, "availableInSettingsRing", False)]
                idxOff = driver._get_initialSettingsRingSetting()
                self.assertIsNotNone(idxOff)
                self.assertEqual("rate", ringOff[idxOff].id)
                driver._lastAutoLanguageMode = False

                conf[plugin.CONFIG_SECTION] = {plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True}
                ringOn = [s for s in driver.supportedSettings if getattr(s, "availableInSettingsRing", False)]
                self.assertEqual(["pauseMode"], [s.id for s in ringOn])
                idxOn = driver._get_initialSettingsRingSetting()
                self.assertEqual(0, idxOn)
                self.assertEqual("pauseMode", ringOn[idxOn].id)

                # 2. getConfigSpec() includes all standard settings even while auto-language is ON,
                #    and _ensure_config_compat() updates synthConfig.spec and evicts stale _cache entries.
                spec = driver.getConfigSpec()
                for expectedKey in ("voice", "variant", "rate", "rateBoost", "pitch", "volume", "pauseMode"):
                    self.assertIn(expectedKey, spec)

                class _SpecSection(dict[str, Any]):
                    def __init__(self) -> None:
                        super().__init__(voice="en-US", variant="en1", rate="50", pauseMode="0")
                        self.spec = {"pauseMode": "string(default=0)"}
                        self._cache = {"rate": "50", "pauseMode": "0"}

                sec = _SpecSection()
                conf["speech"] = {driver.name: sec}
                driver.loadSettings(onlyChanged=True)
                self.assertIn("rate", sec.spec)
                self.assertNotIn("rate", sec._cache)
                self.assertEqual([driver], ringUpdates)
        finally:
            if hadRing:
                globalVars.settingsRing = origRing
            elif hasattr(globalVars, "settingsRing"):
                delattr(globalVars, "settingsRing")

        # 3. GoogleTtsProfileLangCommand subclasses SynthParamCommand with isDefault, is in supportedCommands,
        #    and is stripped by _filter_auto_language_speech_sequence when inactive, disabled, or single-profile.
        cmd_en = self.synthMod.language_detector.GoogleTtsProfileLangCommand("en-US")
        cmd_reset = self.synthMod.language_detector.GoogleTtsProfileLangCommand(None)
        self.assertIsInstance(cmd_en, cmds.SynthParamCommand)
        self.assertFalse(cmd_en.isDefault)
        self.assertTrue(cmd_reset.isDefault)
        self.assertIn(self.synthMod.language_detector.GoogleTtsProfileLangCommand, driver.supportedCommands)

        seq = [cmd_en, "Hello", cmd_reset]
        origGetSynth = synthDriverHandler.getSynth
        try:
            synthDriverHandler.getSynth = lambda: SimpleNamespace(name="otherSynth")
            self.assertEqual(["Hello"], plugin._filter_auto_language_speech_sequence(seq))

            synthDriverHandler.getSynth = lambda: driver
            with self._patched_conf(**{plugin.CONFIG_SECTION: {plugin.CONFIG_AUTO_LANGUAGE_DETECTION: False}}):
                self.assertEqual(["Hello"], plugin._filter_auto_language_speech_sequence(seq))
            with self._patched_conf(
                **{
                    plugin.CONFIG_SECTION: {
                        plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                        plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"en-US": {"enabled": true, "voice": "en1"}}',
                    }
                }
            ):
                self.assertEqual(["Hello"], plugin._filter_auto_language_speech_sequence(seq))
        finally:
            synthDriverHandler.getSynth = origGetSynth

        # 4. _patch_synth_selection wraps synthDriverHandler._setSynth without double-prompting on setSynth->_setSynth,
        #    and prompts when _setSynth("googleTtsForNvda") is called directly (e.g. handlePostConfigProfileSwitch).
        origSetSynth = synthDriverHandler.setSynth
        origInternalSetSynth = getattr(synthDriverHandler, "_setSynth", None)
        prompts: list[str] = []
        internalCalls: list[str] = []

        def fake_internal_set_synth(name: str, *, _leftToTry: Any = None) -> bool:
            internalCalls.append(name)
            return True

        def fake_set_synth(name: str, isFallback: bool = False, *, _leftToTry: Any = None) -> bool:
            return synthDriverHandler._setSynth(name, _leftToTry=_leftToTry)

        origGetSynth2 = synthDriverHandler.getSynth
        try:
            plugin._unpatch_synth_selection()
            synthDriverHandler.getSynth = lambda: SimpleNamespace(name="otherSynth")
            synthDriverHandler.setSynth = fake_set_synth
            synthDriverHandler._setSynth = fake_internal_set_synth
            plugin._patch_synth_selection()
            with (
                mock.patch.object(plugin, "edge_webview2_blocks_effective_runtime", return_value=False),
                mock.patch.object(plugin, "_google_tts_voice_status", return_value="missing"),
                mock.patch.object(
                    plugin, "show_missing_voices_prompt", side_effect=lambda *_a, **_k: prompts.append("missing")
                ),
            ):
                self.assertFalse(synthDriverHandler._setSynth(plugin.SYNTH_NAME))
                self.assertEqual(["missing"], prompts)
                self.assertEqual([], internalCalls)
                # When getSynth() is None (no active synth yet, e.g. startup/fallback), selection must not block.
                synthDriverHandler.getSynth = lambda: None
                self.assertTrue(synthDriverHandler._setSynth(plugin.SYNTH_NAME))
                self.assertEqual([plugin.SYNTH_NAME], internalCalls)
            internalCalls.clear()
            synthDriverHandler.getSynth = lambda: SimpleNamespace(name="otherSynth")
            with (
                mock.patch.object(plugin, "edge_webview2_blocks_effective_runtime", return_value=False),
                mock.patch.object(plugin, "_google_tts_voice_status", return_value="ready"),
            ):
                self.assertTrue(synthDriverHandler.setSynth(plugin.SYNTH_NAME))
                self.assertEqual([plugin.SYNTH_NAME], internalCalls)
        finally:
            plugin._unpatch_synth_selection()
            synthDriverHandler.getSynth = origGetSynth2
            synthDriverHandler.setSynth = origSetSynth
            if origInternalSetSynth is None:
                if hasattr(synthDriverHandler, "_setSynth"):
                    delattr(synthDriverHandler, "_setSynth")
            else:
                synthDriverHandler._setSynth = origInternalSetSynth

    def test_word_only_mode2_pauses_mode0_lead_cache_leading_index_sync_and_stranded_callbacks(self) -> None:
        cmds = self.stubs["speech.commands"]
        mode0 = self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN
        mode1 = self.synthMod._PAUSE_MODE_SHORTEN_END_ONLY
        mode2 = self.synthMod._PAUSE_MODE_SHORTEN_ALL
        audible = b"\x00\x05" * 960  # 40ms @ 24kHz
        lead45ms = b"\x00\x00" * 1080  # 45ms
        longClosure = b"\x00\x00" * 2400  # 100ms
        intraWord25ms = b"\x00\x00" * 600  # 25ms (< 45ms trigger)
        commaPause = b"\x00\x00" * 4800  # 200ms
        trail150ms = b"\x00\x00" * 3600  # 150ms

        # 1. Word-only WASM timepoints in Mode 2 shorten comma pause while keeping stop closures.
        outChunks: list[bytes] = []

        def word_only_bridge(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            *,
            onMark: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            if onMark is not None:
                onMark(0, 1080)  # "Alpha"
                onMark(6, 4440)  # "beta" (after 1080 lead + 960 audible + 2400 closure)
                onMark(12, 11760)  # "gamma" (after 960 + 600 intra + 960 + 4800 comma)
            for chunk in (
                lead45ms,
                audible,
                longClosure,
                audible,
                intraWord25ms,
                audible,
                commaPause,
                audible,
                trail150ms,
            ):
                onAudio(chunk)
            return {"success": True, "done": True, "segmentEnds": 0}

        driver = self._make_real_driver(
            bridgeSpeak=word_only_bridge,
            player=self._make_fake_player(feed=outChunks.append),
        )
        opts = driver._speech_options(50, 50, 100, "en1", False)
        driver._speak_text("Alpha beta, gamma.", opts, threading.Event(), pauseShorteningMode=mode2)
        expectedLen = (
            480
            + len(audible)
            + len(longClosure)
            + len(audible)
            + len(intraWord25ms)
            + len(audible)
            + 480
            + len(audible)
            + 480
        )
        self.assertEqual(expectedLen, len(b"".join(outChunks)))

        # 2. Mode 0 with BreakCommand keeps full leading silence on "Hello" and does not collide with Mode 1 cache.
        m0Chunks: list[bytes] = []
        m1Chunks: list[bytes] = []
        activeSink = m0Chunks

        def simple_bridge(
            text: str,
            options: dict[str, Any],
            onAudio: Any,
            cancelEvent: threading.Event,
            **kwargs: Any,
        ) -> dict[str, Any]:
            onAudio(lead45ms)
            onAudio(audible)
            onAudio(trail150ms)
            return {"success": True, "done": True, "segmentEnds": 0}

        leadDriver = self._make_real_driver(
            bridgeSpeak=simple_bridge,
            player=self._make_fake_player(feed=lambda pcm: activeSink.append(pcm)),
        )
        with self._patched_conf(
            **{self.pluginMod.CONFIG_SECTION: {self.pluginMod.CONFIG_AUTO_LANGUAGE_DETECTION: False}}
        ):
            leadDriver._speak_worker(
                ["Hello", cmds.BreakCommand(100)], "en1", 50, False, 50, 100, mode0, threading.Event()
            )
            activeSink = m1Chunks
            leadDriver._speak_worker(["Hello"], "en1", 50, False, 50, 100, mode1, threading.Event())
        # Mode 0 keeps 45ms lead (2160B) + 40ms audible (1920B) + 20ms trimmed EOU (960B) + rate-scaled 100ms break.
        expectedBreakMs = int(100 * self.synthMod._break_rate_factor(50))
        expectedBreakBytes = int(self.synthMod.SAMPLE_RATE * expectedBreakMs / 1000) * 2
        self.assertEqual(len(lead45ms) + len(audible) + 960 + expectedBreakBytes, len(b"".join(m0Chunks)))
        # Mode 1 trims 45ms lead to 20ms (960B) + 40ms audible (1920B) + 20ms EOU (960B) (distinct cache entry!).
        self.assertEqual(960 + len(audible) + 960, len(b"".join(m1Chunks)))

        # 3. Non-initial leading IndexCommand synchronizes WavePlayer before firing synthIndexReached.
        events: list[tuple[str, Any]] = []
        syncDriver = self._make_real_driver(
            bridgeSpeak=simple_bridge,
            player=self._make_fake_player(
                feed=lambda pcm: events.append(("feed", len(pcm))),
                sync=lambda: events.append(("sync", None)),
                idle=lambda: events.append(("idle", None)),
            ),
        )
        origIdxNotify = self.synthMod.synthIndexReached.notify
        try:
            self.synthMod.synthIndexReached.notify = lambda synth=None, index=None: events.append(("index", index))
            with self._patched_conf(
                **{self.pluginMod.CONFIG_SECTION: {self.pluginMod.CONFIG_AUTO_LANGUAGE_DETECTION: False}}
            ):
                syncDriver._speak_worker(
                    ["Hello", cmds.BreakCommand(100), cmds.IndexCommand(2), "world"],
                    "en1",
                    50,
                    False,
                    50,
                    100,
                    mode0,
                    threading.Event(),
                )
            idxPos = events.index(("index", 2))
            self.assertEqual(("sync", None), events[idxPos - 1])

            # 4. Stranded WavePlayer.feed(onDone=...) callbacks flush on _recreate_wave_player and _finish_request_audio.
            events.clear()
            stalePlayer = SimpleNamespace(
                feed=lambda pcm, onDone=None: None,  # intentionally drops onDone (simulating swallowed OSError)
                sync=lambda: None,
                idle=lambda: None,
                close=lambda: None,
                pause=lambda _sw: None,
            )
            cbDriver = self._make_real_driver(player=stalePlayer)
            disp1 = self.synthMod._SyncedIndexDispatcher(cbDriver, threading.Event())
            disp1.feed(b"\x01\x02" * 64, [11])
            self.assertEqual([], events)
            cbDriver._finish_request_audio()
            self.assertEqual([("index", 11)], events)

            events.clear()
            disp2 = self.synthMod._SyncedIndexDispatcher(cbDriver, threading.Event())
            disp2.feed(b"\x01\x02" * 64, [22])
            with mock.patch.object(
                cbDriver, "_open_wave_player", return_value=SimpleNamespace(close=lambda: None, pause=lambda _s: None)
            ):
                cbDriver._recreate_wave_player("default")
            self.assertEqual([("index", 22)], events)
        finally:
            self.synthMod.synthIndexReached.notify = origIdxNotify

    def test_sync_player_flushes_callbacks_load_settings_hydration_and_ui_modal_guards(self) -> None:
        plugin = self.pluginMod
        uiUtils = plugin.uiUtils
        updateGui = plugin.updateGui
        settingsMod = plugin.settings
        vmMod = plugin.voiceManager
        globalVars = self.stubs["globalVars"]
        guiMod = self.stubs["gui"]
        uiMod = self.stubs["ui"]
        synthDriverHandler = self.stubs["synthDriverHandler"]

        # 1. _sync_player() flushes stranded _pendingFeedCallbacks even if WavePlayer dropped onDone.
        events: list[int] = []
        stalePlayer = SimpleNamespace(
            feed=lambda pcm, onDone=None: None,
            sync=lambda: None,
            idle=lambda: None,
            close=lambda: None,
            pause=lambda _sw: None,
        )
        driver = self._make_real_driver(player=stalePlayer)
        origIdxNotify = self.synthMod.synthIndexReached.notify
        try:
            self.synthMod.synthIndexReached.notify = lambda synth=None, index=None: events.append(index)
            disp = self.synthMod._SyncedIndexDispatcher(driver, threading.Event())
            disp.feed(b"\x01\x02" * 32, [42])
            self.assertEqual([], events)
            driver._sync_player()
            self.assertEqual([42], events)
        finally:
            self.synthMod.synthIndexReached.notify = origIdxNotify

        # 2. loadSettings() hydrates hidden standard settings in auto-language mode and refreshes mismatched ring.
        ringUpdates: list[Any] = []
        hadRing = hasattr(globalVars, "settingsRing")
        origRing = getattr(globalVars, "settingsRing", None)
        try:
            globalVars.settingsRing = SimpleNamespace(
                settings=[SimpleNamespace(setting=SimpleNamespace(id="rate"))],
                updateSupportedSettings=lambda s: ringUpdates.append(s),
            )
            with self._patched_conf(
                **{
                    plugin.CONFIG_SECTION: {
                        plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                        plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"en-US": {"enabled": true, "voice": "en1"}, "vi-VN": {"enabled": true, "voice": "vi1"}}',
                    },
                    "speech": {
                        driver.name: {
                            "voice": "en-US",
                            "variant": "en2",
                            "rate": 65,
                            "rateBoost": True,
                            "pitch": 55,
                            "volume": 80,
                            "pauseMode": "0",
                        }
                    },
                }
            ):
                driver._lastAutoLanguageMode = True
                with mock.patch.object(driver, "_warm_current_voice_async"):
                    driver.loadSettings(onlyChanged=False)
                self.assertEqual(65, driver._rate)
                self.assertTrue(driver._rateBoost)
                self.assertEqual(55, driver._pitch)
                self.assertEqual(80, driver._volume)
                self.assertEqual([driver], ringUpdates)
        finally:
            if hadRing:
                globalVars.settingsRing = origRing
            elif hasattr(globalVars, "settingsRing"):
                delattr(globalVars, "settingsRing")

        # 3. uiUtils.display_dialog_as_modal() delegates to gui.message.displayDialogAsModal with ShowModal fallback.
        modalCalls: list[Any] = []
        fakeDlg = SimpleNamespace(ShowModal=lambda: 777)

        def _fake_display_modal(dlg: Any) -> int:
            modalCalls.append(dlg)
            return 5100

        fakeMsgMod = SimpleNamespace(displayDialogAsModal=_fake_display_modal)
        with mock.patch.dict(sys.modules, {"gui.message": fakeMsgMod}):
            self.assertEqual(5100, uiUtils.display_dialog_as_modal(fakeDlg))
        self.assertEqual([fakeDlg], modalCalls)
        with mock.patch.dict(sys.modules, {"gui.message": SimpleNamespace()}):
            self.assertEqual(777, uiUtils.display_dialog_as_modal(fakeDlg))

        # 4. notify_modal_dialog_blocked announces NVDA's MODAL_DIALOG_OPEN translatedMessage.
        uiMsgs: list[str] = []
        fakeBlockAction = SimpleNamespace(
            Context=SimpleNamespace(MODAL_DIALOG_OPEN=SimpleNamespace(translatedMessage="Modal open!"))
        )
        with (
            mock.patch.object(uiMod, "message", side_effect=uiMsgs.append),
            mock.patch.object(guiMod, "blockAction", fakeBlockAction, create=True),
        ):
            uiUtils.notify_modal_dialog_blocked()
            self.assertEqual(["Modal open!"], uiMsgs)

        # 5. _open_voice_manager blocks when modal dialog is open and notifies user.
        with (
            mock.patch.object(plugin, "is_secure_mode", return_value=False),
            mock.patch.object(plugin, "is_modal_dialog_open", return_value=True),
            mock.patch.object(plugin, "notify_modal_dialog_blocked") as notifyMock,
            mock.patch.object(plugin, "VoiceManagerDialog", side_effect=AssertionError("should not open")),
        ):
            plugin._open_voice_manager()
        notifyMock.assert_called_once()

        # 6. updateGui persists autoUpdateCheck to both conf and profiles[0], skips Store startup check, and releases lock on error.
        baseProfile: dict[str, Any] = {plugin.CONFIG_SECTION: {}}
        activeSection: dict[str, Any] = {}
        fakeConf = FakeConf({plugin.CONFIG_SECTION: activeSection})
        fakeConf.profiles = [baseProfile]  # type: ignore[attr-defined]
        fakeConfigMod = SimpleNamespace(conf=fakeConf)
        with (
            mock.patch.object(updateGui, "config", fakeConfigMod),
            mock.patch.object(self.synthMod.bridge, "config", fakeConfigMod),
        ):
            updateGui.set_automatic_update_check_enabled(False)
        self.assertIs(False, activeSection[updateGui.CONFIG_AUTO_UPDATE_CHECK])
        self.assertIs(False, baseProfile[plugin.CONFIG_SECTION][updateGui.CONFIG_AUTO_UPDATE_CHECK])

        with (
            mock.patch.object(updateGui, "is_secure_mode", return_value=False),
            mock.patch.object(updateGui, "automatic_update_check_enabled", return_value=True),
            mock.patch.object(updateGui, "is_windows_store_nvda", return_value=True),
            mock.patch.object(updateGui, "_UpdateCheckController") as controllerMock,
        ):
            self.assertFalse(updateGui.start_automatic_update_check())
        controllerMock.assert_not_called()

        with updateGui._updateCheckLock:
            prevInProgress = updateGui._updateCheckInProgress
            prevMode = updateGui._updateCheckMode
            updateGui._updateCheckInProgress = True
            updateGui._updateCheckMode = updateGui._CHECK_MODE_MANUAL
        try:
            dummyInfo = updateGui.updater.UpdateInfo(
                version="1.0",
                url="https://example.invalid/addon.nvda-addon",
                size=10,
                sha256="0" * 64,
                minimumNVDAVersion="2024.1",
                lastTestedNVDAVersion="2026.1",
                releaseNotes="",
            )
            upToDateResult = updateGui.updater.UpdateCheckResult(
                currentVersion="1.0",
                update=dummyInfo,
                available=False,
                manifestPath=Path("unused.json"),
            )
            with (
                mock.patch.object(updateGui.updater, "remove_update_manifest"),
                mock.patch.object(updateGui, "_message_box", side_effect=RuntimeError("dialog boom")),
                self.assertRaises(RuntimeError),
            ):
                updateGui._UpdateCheckController(updateGui._CHECK_MODE_MANUAL)._finish_check(upToDateResult)
            self.assertFalse(updateGui.update_check_in_progress())
        finally:
            with updateGui._updateCheckLock:
                updateGui._updateCheckInProgress = prevInProgress
                updateGui._updateCheckMode = prevMode

        # 7. _UpdateDownloadDialog._cancel_download shifts focus to statusText before disabling focused cancelButton.
        focusLog: list[str] = []
        dlDlg = updateGui._UpdateDownloadDialog.__new__(updateGui._UpdateDownloadDialog)
        dlDlg.cancelEvent = threading.Event()
        dlDlg._activeResponse = None
        dlDlg._finished = False
        dlDlg._responseLock = threading.Lock()
        dlDlg.statusText = SimpleNamespace(
            SetValue=lambda _v: None,
            SetFocus=lambda: focusLog.append("statusFocus"),
        )
        dlDlg.cancelButton = SimpleNamespace(
            HasFocus=lambda: True,
            Enable=lambda enabled: focusLog.append(f"cancelEnable:{enabled}"),
        )
        dlDlg._set_status = lambda _msg, **_kw: None
        dlDlg._cancel_download(quiet=False)
        self.assertEqual(["statusFocus", "cancelEnable:False"], focusLog)

        # 8. VoiceManagerDialog.on_remove_selected is ignored when busy or closing.
        vmBusy = vmMod.VoiceManagerDialog.__new__(vmMod.VoiceManagerDialog)
        vmBusy.isBusy = True
        vmBusy._closing = False
        vmBusy._pendingRemoveAfterSynthSwitch = None
        vmBusy._checked_packages = mock.MagicMock(side_effect=AssertionError("should not inspect list while busy"))
        vmBusy.on_remove_selected(None)  # type: ignore[arg-type]

        # 9. GoogleTtsSettingsPanel Apply -> OK preserves pending runtime change and onPanelActivated resyncs external change.
        panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        panel._savedRuntime = "chrome"
        panel._runtimeRevertedForPendingChange = False
        panel._runtimeValues = ("chrome", "edge")
        panel._runtimeIndex = 1
        panel._availability = {"chrome": True, "edge": True}
        panel._browserExecutableAvailability = {"chrome": True, "edge": True}
        panel._edgeWebView2Available = True
        panel._effectiveRuntime = "chrome"
        panel._selectedAutoLanguageProfileIndex = -1
        panel.runtimeChoice = SimpleNamespace(
            GetSelection=lambda: panel._runtimeIndex,
            SetSelection=lambda idx: setattr(panel, "_runtimeIndex", idx),
        )
        panel.keepBrowserRuntimeReadyCheck = SimpleNamespace(GetValue=lambda: True)
        panel.autoUpdateCheck = SimpleNamespace(GetValue=lambda: True)
        panel._store_selected_auto_language_profile = lambda _idx=None: None
        panel._save_auto_language_settings = lambda: None
        panel._refresh_runtime_snapshot = lambda _rt=None: None
        panel._refresh_installed_catalog_in_panel = lambda: None
        panel._refresh_runtime_status = lambda _rt=None: None
        panel._refresh_runtime_choice_labels = lambda: None
        panel._refresh_keep_browser_runtime_ready_status = lambda: None
        panel._refresh_update_controls = lambda: None
        panel._revert_runtime_selection = lambda: setattr(
            panel, "_runtimeIndex", panel._runtimeValues.index(panel._savedRuntime)
        )
        with (
            mock.patch.object(settingsMod, "window_is_alive", return_value=True),
            mock.patch.object(settingsMod, "_is_google_synth_current", return_value=True),
            mock.patch.object(settingsMod, "_save_keep_browser_runtime_ready"),
            mock.patch.object(settingsMod.updateGui, "set_automatic_update_check_enabled"),
            mock.patch.object(settingsMod.standby, "note_synth_active"),
            mock.patch.object(settingsMod.standby, "refresh_async"),
            mock.patch.object(settingsMod, "dialog_parent", return_value=None),
            mock.patch.object(settingsMod, "show_message_box", return_value=self.stubs["wx"].OK),
            mock.patch.object(settingsMod, "_schedule_runtime_change_after_synth_switch") as scheduleRtMock,
            mock.patch.object(settingsMod, "cancel_pending_runtime_change") as cancelRtMock,
        ):
            panel.onSave()  # Apply: user confirms pending runtime switch -> reverts dropdown to "chrome"
            self.assertEqual(0, panel._runtimeIndex)
            self.assertTrue(panel._runtimeRevertedForPendingChange)
            scheduleRtMock.assert_called_once_with("edge", None)
            panel.onSave()  # OK immediately after Apply: must NOT cancel the pending runtime change
            cancelRtMock.assert_not_called()

        # External runtime change resyncs _savedRuntime on onPanelActivated().
        panel._savedRuntime = "chrome"
        panel._runtimeIndex = 0
        with (
            mock.patch.object(settingsMod, "window_is_alive", return_value=True),
            mock.patch.object(settingsMod.browserBridge, "configured_browser_runtime", return_value="edge"),
            mock.patch.object(settingsMod.SettingsPanel, "onPanelActivated", lambda self: None, create=True),
        ):
            panel.onPanelActivated()
        self.assertEqual("edge", panel._savedRuntime)
        self.assertFalse(panel._runtimeRevertedForPendingChange)
        self.assertEqual(1, panel._runtimeIndex)

        # 10. GlobalPlugin.__init__ syncs standby active state and refreshes when wx main loop is running (reload).
        origGetSynth3 = synthDriverHandler.getSynth
        origGetApp = self.stubs["wx"].GetApp
        nvdaSettingsDialogCls = self.stubs["gui.settingsDialogs"].NVDASettingsDialog
        origCategories = list(nvdaSettingsDialogCls.categoryClasses)
        gp = plugin.GlobalPlugin.__new__(plugin.GlobalPlugin)
        try:
            synthDriverHandler.getSynth = lambda: SimpleNamespace(name=plugin.SYNTH_NAME)
            self.stubs["wx"].GetApp = lambda: SimpleNamespace(IsMainLoopRunning=lambda: True)
            with (
                mock.patch.object(plugin, "is_secure_mode", return_value=False),
                mock.patch.object(plugin, "ensure_config_spec"),
                mock.patch.object(plugin.standby, "initialize"),
                mock.patch.object(plugin.standby, "note_synth_active") as noteActiveMock,
                mock.patch.object(plugin, "_refresh_standby_runtime") as refreshStandbyMock,
                mock.patch.object(plugin, "_patch_synth_selection"),
                mock.patch.object(plugin, "_patch_read_only_text_setting"),
                mock.patch.object(plugin, "_patch_voice_dictionary_dialog"),
                mock.patch.object(plugin, "_patch_google_tts_voice_dictionary_loading"),
                mock.patch.object(plugin, "_patch_auto_language_voice_dictionary"),
                mock.patch.object(plugin, "_register_auto_language_speech_filter"),
                mock.patch.object(plugin.updater, "cleanup_update_files"),
            ):
                plugin.GlobalPlugin.__init__(gp)
            noteActiveMock.assert_called_once()
            refreshStandbyMock.assert_called_once_with("global plugin reload")
        finally:
            with contextlib.suppress(Exception):
                gp.terminate()
            nvdaSettingsDialogCls.categoryClasses[:] = origCategories
            synthDriverHandler.getSynth = origGetSynth3
            self.stubs["wx"].GetApp = origGetApp

    def test_pause_dialog_updater_settings_voice_manager_and_hook_regressions(self) -> None:
        import enum
        from typing import NamedTuple

        plugin = self.pluginMod
        uiUtils = plugin.uiUtils
        updater = plugin.updater
        updateGui = plugin.updateGui
        settingsMod = plugin.settings
        vmMod = plugin.voiceManager

        # 1. _button_with_default_focus uses button.value._replace for NamedTuple+Enum DefaultButton.
        class _FakeButton(NamedTuple):
            id: int
            defaultFocus: bool = False

        class _FakeDefaultButton(_FakeButton, enum.Enum):
            OK = _FakeButton(1, defaultFocus=False)

        focusedBtn = self.synthMod.language_utils._button_with_default_focus(_FakeDefaultButton.OK, True)
        self.assertIsInstance(focusedBtn, _FakeButton)
        self.assertNotIsInstance(focusedBtn, enum.Enum)
        self.assertTrue(focusedBtn.defaultFocus)

        # 2. SynthDriver._wait_if_paused blocks while paused and resumes when pause(False) is called.
        pauseDriver = self._make_real_driver()
        pauseDriver._isPaused = True
        pauseDriver._pause_resume_event().clear()
        resumed = threading.Event()

        def wait_worker() -> None:
            pauseDriver._wait_if_paused(threading.Event())
            resumed.set()

        wt = threading.Thread(target=wait_worker)
        wt.start()
        try:
            self.assertFalse(resumed.wait(timeout=0.05))
            pauseDriver._isPaused = False
            pauseDriver._pause_resume_event().set()
            self.assertTrue(resumed.wait(timeout=1.0))
        finally:
            pauseDriver._isPaused = False
            pauseDriver._pause_resume_event().set()
            wt.join(timeout=1.0)

        # 3. _speak_worker notifies synthDoneSpeaking on unexpected CdpCancelled when caller did not cancel.
        cancelDriver = self._make_real_driver()
        doneNotified: list[bool] = []
        cancelDriver._speak_text = lambda *a, **k: (_ for _ in ()).throw(self.synthMod.CdpCancelled())
        with (
            mock.patch.object(self.synthMod.ChromeTtsBridge, "browser_runtime_available", return_value=True),
            mock.patch.object(
                self.synthMod.synthDoneSpeaking,
                "notify",
                side_effect=lambda **_kw: doneNotified.append(True),
            ),
        ):
            cancelDriver._speak_worker(["Hello"], "en1", 50, False, 50, 100, "0", threading.Event())
        self.assertEqual([True], doneNotified)

        # 4. display_dialog_as_modal propagates errors from displayDialogAsModal without calling ShowModal twice.
        showModalCalls: list[bool] = []

        def _fake_show_modal() -> int:
            showModalCalls.append(True)
            return 1

        fakeDialog = SimpleNamespace(ShowModal=_fake_show_modal)
        fakeMsgMod = SimpleNamespace(displayDialogAsModal=lambda _d: (_ for _ in ()).throw(RuntimeError("modal fail")))
        with (
            mock.patch.dict(sys.modules, {"gui.message": fakeMsgMod}),
            self.assertRaisesRegex(RuntimeError, "modal fail"),
        ):
            uiUtils.display_dialog_as_modal(fakeDialog)
        self.assertEqual([], showModalCalls)

        # 5. updater.cleanup_update_files removes nested reparse point without traversing into its target.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dlDir = root / "updates"
            nested = dlDir / "subdir"
            fakeJunction = nested / "junction"
            victimFile = fakeJunction / "victim.txt"
            fakeJunction.mkdir(parents=True)
            victimFile.write_text("keep", encoding="utf-8")
            removedReparse: list[Path] = []
            with (
                mock.patch.object(updater, "_update_download_dir", return_value=dlDir),
                mock.patch.object(updater, "_is_reparse_or_symlink", side_effect=lambda p: p == fakeJunction),
                mock.patch.object(
                    updater, "_remove_reparse_or_symlink", side_effect=lambda p: removedReparse.append(p)
                ),
            ):
                updater.cleanup_update_files()
            self.assertEqual([fakeJunction], removedReparse)
            self.assertTrue(victimFile.is_file())

        # 6. updateGui._UpdateCheckController aborts cleanly during NVDA shutdown without opening dialogs.
        fakeCore = SimpleNamespace(_hasShutdownBeenTriggered=True)
        with (
            mock.patch.dict(sys.modules, {"core": fakeCore}),
            mock.patch.object(updateGui.updater, "cleanup_update_files") as cleanupMock,
            mock.patch.object(updateGui, "_message_box", side_effect=AssertionError("must not show during shutdown")),
            mock.patch.object(updateGui, "_finish_update_check") as finishCheckMock,
        ):
            updateGui._UpdateCheckController(updateGui._CHECK_MODE_MANUAL)._finish_check(RuntimeError("net"))
        cleanupMock.assert_called_once()
        finishCheckMock.assert_called_once()

        # 7. _UpdateDownloadDialog._cancel_download updates UI before closing response.
        cancelOrder: list[str] = []
        dlDlg = updateGui._UpdateDownloadDialog.__new__(updateGui._UpdateDownloadDialog)
        dlDlg.cancelEvent = threading.Event()
        dlDlg._finished = False
        dlDlg._responseLock = threading.Lock()
        dlDlg._activeResponse = SimpleNamespace(close=lambda: cancelOrder.append("close"))
        dlDlg.cancelButton = SimpleNamespace(
            HasFocus=lambda: True,
            Enable=lambda _en: cancelOrder.append("disable"),
        )
        dlDlg.statusText = SimpleNamespace(SetFocus=lambda: cancelOrder.append("focus"))
        dlDlg._set_status = lambda _msg: cancelOrder.append("status")
        with mock.patch.object(updateGui.ui, "message", side_effect=lambda _msg: cancelOrder.append("announce")):
            dlDlg._cancel_download()
        self.assertEqual(["focus", "disable", "status", "announce", "close"], cancelOrder)

        # 8. GoogleTtsSettingsPanel.onDiscard cancels pending runtime change; _restore_update_check_focus respects modal guard.
        panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        panel._runtimeRevertedForPendingChange = True
        with mock.patch.object(settingsMod, "cancel_pending_runtime_change") as cancelPendingMock:
            panel.onDiscard()
        cancelPendingMock.assert_called_once()
        self.assertFalse(panel._runtimeRevertedForPendingChange)

        focusCalled: list[bool] = []
        panel._restoreFocusAfterUpdateCheck = True
        panel.checkUpdatesButton = SimpleNamespace(
            IsEnabled=lambda: True,
            IsShownOnScreen=lambda: True,
            SetFocus=lambda: focusCalled.append(True),
        )
        with (
            mock.patch.object(settingsMod, "window_is_alive", return_value=True),
            mock.patch.object(settingsMod, "is_modal_dialog_open", return_value=True),
        ):
            panel._restore_update_check_focus()
        self.assertEqual([], focusCalled)

        # 9. VoiceManagerDialog._run_worker resets isBusy on Thread.start() error and runs onClosingResult when closing.
        vm = self._make_stub_voice_manager()
        with (
            mock.patch.object(vmMod.threading.Thread, "start", side_effect=RuntimeError("thread fail")),
            self.assertRaisesRegex(RuntimeError, "thread fail"),
        ):
            vm._run_worker(lambda: None, lambda _r: None, "Busy...")
        self.assertFalse(vm.isBusy)

        closingSync: list[Any] = []
        scheduledCallbacks: list[Any] = []

        with (
            mock.patch.object(vmMod.threading, "Thread", SyncThread),
            mock.patch.object(
                vmMod.wx, "CallAfter", side_effect=lambda fn, *a: scheduledCallbacks.append((fn, a)), create=True
            ),
        ):
            vm._run_worker(
                lambda: {"removedIds": ["en-us"]},
                lambda _r: (_ for _ in ()).throw(AssertionError("UI done must not run when closing")),
                "Removing...",
                onClosingResult=lambda r: closingSync.append(r),
            )
        vm._closing = True
        fn, fnArgs = scheduledCallbacks[0]
        fn(*fnArgs)
        self.assertEqual([{"removedIds": ["en-us"]}], closingSync)
        self.assertFalse(vm.isBusy)

        # 10. Nested process_text_with_auto_voice_dictionary restores previous active variant under _voiceDictLock.
        loadedVariants: list[str] = []
        fakeAutoSynth = self._make_auto_synth(plugin)
        fakeAutoSynth.voice = "en-US"
        fakeAutoSynth.variant = "en1"
        fakeAutoSynth.availableVoices = {"en1": object(), "vi1": object(), "fr1": object()}
        fakeAutoSynth._speaker_voice_infos = lambda: fakeAutoSynth.availableVoices
        fakeAutoSynth._auto_language_candidates = lambda: ["en-US", "vi-VN", "fr-FR"]
        fakeAutoSynth._auto_language_candidate_for_language = lambda lang, _cands: lang or ""
        fakeAutoSynth._auto_language_profile_for_language = lambda lang: {
            "en-US": {"voice": "en1"},
            "vi-VN": {"voice": "vi1"},
            "fr-FR": {"voice": "fr1"},
        }[lang]
        fakeAutoSynth._voice_matches_language = lambda _v, _l: True

        def fake_load_vd(_synth: Any, voice: str) -> bool:
            loadedVariants.append(voice)
            plugin._activeLoadedVoiceDictVariant = voice
            return True

        def nested_process_text(locale: str, text: str) -> str:
            if text == "outer":
                return self.stubs["speech.speech"].processText("fr-FR", "inner")
            return f"{locale}:{text}"

        with (
            self._auto_profile_env(
                synth=fakeAutoSynth,
                speechConf=self._default_speech_conf(plugin),
                pluginConf={plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True},
                processTextFn=nested_process_text,
            ),
            mock.patch.object(plugin, "_activeLoadedVoiceDictVariant", None),
            mock.patch.object(plugin, "_load_voice_dictionary_for_voice", side_effect=fake_load_vd),
            mock.patch.object(
                plugin,
                "_auto_language_for_process_text",
                side_effect=lambda _s, loc, _txt: loc,
            ),
            mock.patch.object(plugin, "_nvda_locale_for_language", side_effect=lambda loc: loc),
        ):
            res = self.stubs["speech.speech"].processText("vi-VN", "outer")
        self.assertEqual("fr-FR:inner", res)
        self.assertEqual(["vi1", "fr1", "vi1", "en1"], loadedVariants)

    def test_nvda_2024_through_2027_compat_wave_player_legacy_popup_settings_and_closing_removal(self) -> None:
        """Cover dynamic nvwave.WavePlayer swap, legacy gui.messageBox popup guard, settings arg forwarding, and closing-removal cache refresh."""
        # 1. SynthDriver._wave_player_class follows live nvwave.WavePlayer swaps (NVDA 2024.1-2024.4 WinMM -> WASAPI)
        #    while still honoring direct synthMod.WavePlayer monkeypatches.
        driver = self.synthMod.SynthDriver.__new__(self.synthMod.SynthDriver)
        nvwaveMod = self.stubs["nvwave"]
        origNvwavePlayer = nvwaveMod.WavePlayer
        origSynthWavePlayer = self.synthMod.WavePlayer
        origImportedWavePlayer = self.synthMod._IMPORTED_WAVE_PLAYER
        try:
            swappedCalls: list[str] = []

            class _WasapiSwappedPlayer:
                DEFAULT_DEVICE_KEY = "wasapi-default"

                def __init__(
                    self,
                    channels: int,
                    samplesPerSec: int,
                    bitsPerSample: int,
                    outputDevice: str = "default",
                    **_kw: Any,
                ) -> None:
                    swappedCalls.append(outputDevice)

            self.synthMod._IMPORTED_WAVE_PLAYER = origSynthWavePlayer
            nvwaveMod.WavePlayer = _WasapiSwappedPlayer  # type: ignore[attr-defined]
            with mock.patch.object(
                self.stubs["config"].conf,
                "getConfigValidation",
                side_effect=KeyError("missing"),
                create=True,
            ):
                self.assertEqual("wasapi-default", driver._default_output_device())
            driver._create_wave_player("usb-headset")
            self.assertEqual(["usb-headset"], swappedCalls)

            directCalls: list[str] = []

            class _DirectOverridePlayer:
                DEFAULT_DEVICE_KEY = "direct-default"

                def __init__(
                    self,
                    channels: int,
                    samplesPerSec: int,
                    bitsPerSample: int,
                    outputDevice: str = "default",
                    **_kw: Any,
                ) -> None:
                    directCalls.append(outputDevice)

            self.synthMod.WavePlayer = _DirectOverridePlayer
            driver._create_wave_player("studio-dac")
            self.assertEqual(["studio-dac"], directCalls)
        finally:
            nvwaveMod.WavePlayer = origNvwavePlayer  # type: ignore[attr-defined]
            self.synthMod.WavePlayer = origSynthWavePlayer
            self.synthMod._IMPORTED_WAVE_PLAYER = origImportedWavePlayer

        # 2. Legacy NVDA 2024 gui.messageBox wraps mainFrame prePopup/postPopup when parent resolves to mainFrame,
        #    and skips popup wrapping when parent is a child dialog.
        from synthDrivers.googleTtsForNvda import language_utils as langUtils

        guiMod = self.stubs["gui"]
        wxMod = self.stubs["wx"]
        origGuiMessage = getattr(guiMod, "message", None)
        origGuiMsgBox = getattr(guiMod, "messageBox", None)
        origMainFrame = getattr(guiMod, "mainFrame", None)
        origIsMainThread = getattr(wxMod, "IsMainThread", None)
        popupEvents: list[str] = []
        childDialog = SimpleNamespace(IsBeingDeleted=lambda: False, GetId=lambda: 2)
        mainFrame = SimpleNamespace(
            IsBeingDeleted=lambda: False,
            GetId=lambda: 1,
            prePopup=lambda: popupEvents.append("pre"),
            postPopup=lambda: popupEvents.append("post"),
        )
        fakeCore = ModuleType("core")
        fakeCore._hasShutdownBeenTriggered = False  # type: ignore[attr-defined]

        def _fake_legacy_msg_box(msg: str, cap: str, style: int, parent: Any) -> int:
            popupEvents.append(f"box:{parent is mainFrame}")
            return int(wxMod.OK)

        try:
            with mock.patch.dict(sys.modules, {"gui": guiMod, "core": fakeCore}):
                if hasattr(guiMod, "message"):
                    delattr(guiMod, "message")
                guiMod.mainFrame = mainFrame  # type: ignore[attr-defined]
                guiMod.messageBox = _fake_legacy_msg_box  # type: ignore[attr-defined]
                wxMod.IsMainThread = lambda: True  # type: ignore[attr-defined]
                self.assertEqual(wxMod.OK, langUtils.show_message_box("Hello", "Title", wxMod.OK, None))
                self.assertEqual(["pre", "box:True", "post"], popupEvents)
                popupEvents.clear()
                self.assertEqual(wxMod.OK, langUtils.show_message_box("Child", "Title", wxMod.OK, childDialog))
                self.assertEqual(["box:False"], popupEvents)
        finally:
            guiMod.mainFrame = origMainFrame  # type: ignore[attr-defined]
            guiMod.messageBox = origGuiMsgBox  # type: ignore[attr-defined]
            if origGuiMessage is not None:
                guiMod.message = origGuiMessage  # type: ignore[attr-defined]
            wxMod.IsMainThread = origIsMainThread  # type: ignore[attr-defined]

        # 3. GoogleTtsSettingsPanel.onPanelActivated and onDiscard forward future NVDA parameters via _call_compat.
        from globalPlugins.googleTtsForNvda import settings as settingsMod

        basePanel = settingsMod.SettingsPanel
        origActivated = getattr(basePanel, "onPanelActivated", None)
        origDiscard = getattr(basePanel, "onDiscard", None)
        forwarded: list[tuple[str, Any]] = []
        try:
            basePanel.onPanelActivated = lambda self, reason="default": forwarded.append(("activated", reason))  # type: ignore[assignment]
            basePanel.onDiscard = lambda self, force=False: forwarded.append(("discard", force))  # type: ignore[assignment]
            panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
            panel._runtimeRevertedForPendingChange = False
            with mock.patch.object(settingsMod, "window_is_alive", return_value=False):
                panel.onPanelActivated(reason="switch")
            panel.onDiscard(force=True)
            self.assertEqual([("activated", "switch"), ("discard", True)], forwarded)
        finally:
            if origActivated is None:
                delattr(basePanel, "onPanelActivated")
            else:
                basePanel.onPanelActivated = origActivated
            if origDiscard is None:
                delattr(basePanel, "onDiscard")
            else:
                basePanel.onDiscard = origDiscard

        # 4. VoiceManagerDialog._remove_packages refreshes installed package caches via real voice_store APIs
        #    when the dialog closes mid-removal (onClosingResult).
        from globalPlugins.googleTtsForNvda import voiceManager as vmMod

        pkgRemoved = SimpleNamespace(
            id="en-us-removed", language="en-US", dependentVoiceId="", speakers=[{"speaker": "a", "name": "A"}]
        )
        pkgRemaining = SimpleNamespace(
            id="vi-vn-keep", language="vi-VN", dependentVoiceId="", speakers=[{"speaker": "b", "name": "B"}]
        )
        vm = vmMod.VoiceManagerDialog.__new__(vmMod.VoiceManagerDialog)
        vm.catalog = SimpleNamespace(packages=[pkgRemoved, pkgRemaining])
        vm._allInstalledPackages = [pkgRemoved, pkgRemaining]
        vm._allInstalledPackageIds = {pkgRemoved.id, pkgRemaining.id}
        vm._allUsableInstalledPackages = [pkgRemoved, pkgRemaining]
        vm._allUsableInstalledPackageIds = {pkgRemoved.id, pkgRemaining.id}
        vm.isBusy = False
        vm._closing = False
        vm._lastProgressAnnouncement = 0
        vm.closeButton = SimpleNamespace(SetFocus=lambda: None)
        vm._refresh_buttons = lambda: None
        vm.set_status = lambda *a, **k: None
        vm._reset_configured_voice_if_removed = lambda _ids: None
        vm._reset_auto_language_profile_variants_if_removed = lambda _ids: False
        vm._refresh_current_google_synth_catalog = lambda **_kw: False
        vm._warm_current_google_synth_voice = lambda: None
        vm._refresh_standby_google_synth_runtime = lambda: None

        scheduled: list[tuple[Any, tuple[Any, ...]]] = []

        with (
            mock.patch.object(vmMod.threading, "Thread", SyncThread),
            mock.patch.object(vmMod.wx, "CallAfter", side_effect=lambda fn, *a: scheduled.append((fn, a)), create=True),
            mock.patch.object(vmMod.voice_store, "remove_package"),
            mock.patch.object(vmMod.voice_store, "physically_installed_packages", return_value=[pkgRemaining]),
            mock.patch.object(vmMod.voice_store, "usable_installed_packages", return_value=[pkgRemaining]),
        ):
            vm._remove_packages([pkgRemoved])
            vm._closing = True
            callback, cbArgs = scheduled[0]
            callback(*cbArgs)

        self.assertEqual([pkgRemaining], vm._allInstalledPackages)
        self.assertEqual({pkgRemaining.id}, vm._allInstalledPackageIds)
        self.assertEqual([pkgRemaining], vm._allUsableInstalledPackages)
        self.assertEqual({pkgRemaining.id}, vm._allUsableInstalledPackageIds)

    def test_runtime_lifecycle_and_cleanup_regressions(self) -> None:
        plugin = self.pluginMod
        bridgeMod = self.synthMod.bridge
        voiceStore = self.synthMod.voice_store
        langUtils = self.synthMod.language_utils
        updateGui = plugin.updateGui

        # 1. ChromeTtsBridge.ensure_connection raises CdpCancelled immediately after terminate().
        br = bridgeMod.ChromeTtsBridge.__new__(bridgeMod.ChromeTtsBridge)
        br._lock = threading.RLock()
        br._connectionLock = threading.Lock()
        br._terminated = True
        br._lifecycleEpoch = 1
        br._cdp_client = SimpleNamespace(is_connected=lambda: False)
        with self.assertRaises(bridgeMod.CdpCancelled):
            br.ensure_connection()

        # 2. BrowserProcessManager.start_server closes socket and resets state when thread.start() fails.
        pm = bridgeMod.BrowserProcessManager.__new__(bridgeMod.BrowserProcessManager)
        pm._lock = threading.RLock()
        pm._server = None
        pm._serverPort = None
        pm._serverThread = None
        pm._write_runtime_voices_json = lambda: None
        closedServers: list[bool] = []
        fakeServer = SimpleNamespace(
            server_address=("127.0.0.1", 55555),
            serve_forever=lambda: None,
            server_close=lambda: closedServers.append(True),
        )

        with (
            mock.patch.object(bridgeMod, "_ThreadingTcpServer", return_value=fakeServer),
            mock.patch.object(bridgeMod.threading, "Thread", FailingThread),
            self.assertRaises(RuntimeError),
        ):
            pm.start_server()
        self.assertEqual([True], closedServers)
        self.assertIsNone(pm._server)
        self.assertIsNone(pm._serverPort)
        self.assertIsNone(pm._serverThread)

        # 3. voice_store._HttpsOnlyRedirectHandler closes fp on blocked redirect; copy_existing_package checks size first.
        vsHandler = voiceStore._HttpsOnlyRedirectHandler()
        vsReq = voiceStore.urllib.request.Request("https://example.com/voice.zvoice")
        vsClosed: list[bool] = []
        vsFp = mock.MagicMock()
        vsFp.close.side_effect = lambda: vsClosed.append(True)
        with self.assertRaises(voiceStore.VoicePackageError):
            vsHandler.redirect_request(vsReq, vsFp, 302, "Found", {}, "http://example.com/voice.zvoice")
        self.assertEqual([True], vsClosed)

        with tempfile.TemporaryDirectory() as tmpdir:
            srcFile = Path(tmpdir) / "bad.zvoice"
            srcFile.write_bytes(b"1234")
            pkg = SimpleNamespace(
                id="en-us-test",
                fileName="en-us-test.zvoice",
                compressedSize=9999,
                sha256="0" * 64,
            )
            with (
                mock.patch.object(voiceStore, "package_file", return_value=Path(tmpdir) / "dest" / "en-us-test.zvoice"),
                mock.patch.object(voiceStore.shutil, "copyfile", side_effect=AssertionError("should fail before copy")),
                self.assertRaises(voiceStore.VoicePackageError),
            ):
                voiceStore.copy_existing_package(srcFile, pkg)  # type: ignore[arg-type]

        # 4. language_utils.show_message_box skips Destroy() when MessageDialog.IsBeingDeleted() is True.
        guiMod = self.stubs["gui"]
        wxMod = self.stubs["wx"]
        origGuiMessage = getattr(guiMod, "message", None)
        origIsMainThread = wxMod.IsMainThread
        showModalCalls: list[bool] = []
        destroyCalls: list[bool] = []

        class _DeletingMessageDialog:
            def __init__(self, *a: Any, **k: Any) -> None:
                pass

            def ShowModal(self) -> int:
                showModalCalls.append(True)
                return 5100

            def IsBeingDeleted(self) -> bool:
                return True

            def Destroy(self) -> None:
                destroyCalls.append(True)

        fakeCore = ModuleType("core")
        fakeCore._hasShutdownBeenTriggered = False  # type: ignore[attr-defined]
        try:
            with mock.patch.dict(sys.modules, {"gui": guiMod, "core": fakeCore}):
                wxMod.IsMainThread = lambda: True  # type: ignore[attr-defined]
                guiMod.message = SimpleNamespace(  # type: ignore[attr-defined]
                    messageBox=getattr(guiMod, "messageBox", None),
                    MessageDialog=_DeletingMessageDialog,
                    DialogType=SimpleNamespace(STANDARD=0, WARNING=1, ERROR=2),
                    DefaultButton=SimpleNamespace(OK=1, CANCEL=2, YES=3, NO=4),
                    ReturnCode=SimpleNamespace(OK=5100, CANCEL=5101, YES=5103, NO=5104),
                )
                self.assertEqual(wxMod.OK, langUtils.show_message_box("Msg", "Title", wxMod.OK, None))
                self.assertEqual([True], showModalCalls)
                self.assertEqual([], destroyCalls)
        finally:
            if origGuiMessage is not None:
                guiMod.message = origGuiMessage  # type: ignore[attr-defined]
            elif hasattr(guiMod, "message"):
                delattr(guiMod, "message")
            wxMod.IsMainThread = origIsMainThread  # type: ignore[attr-defined]

        # 5. _restore_patched_attr removes instance shadow on bound methods instead of creating a reference cycle.
        class _Host:
            def action(self) -> str:
                return "orig"

        host = _Host()
        origBound = host.action

        def patchedFn(*_a: Any, **_k: Any) -> str:
            return "patched"

        host.action = patchedFn  # type: ignore[method-assign]
        plugin._restore_patched_attr(host, "action", patchedFn, origBound)
        self.assertNotIn("action", host.__dict__)
        self.assertEqual("orig", host.action())

        # 6. _warm_current_voice_async cleans up _warmupThread/_warmupThreads when thread.start() fails.
        driver = self._make_real_driver()
        with (
            mock.patch.object(self.synthMod.threading, "Thread", FailingThread),
            self.assertRaises(RuntimeError),
        ):
            driver._warm_current_voice_async()
        self.assertIsNone(driver._warmupThread)
        self.assertEqual(set(), driver._warmupThreads)

        # 7. _speak_worker respects pause cancellation when no audio player is active.
        noPlayerDriver = self._make_real_driver(player=None)
        noPlayerDriver._ensure_current_output_device = lambda: None
        noPlayerDriver._current_player = lambda: None
        noPlayerDriver._wait_if_paused = lambda _ev: False
        notifiedDone: list[bool] = []
        origDone = self.synthMod.synthDoneSpeaking.notify
        try:
            self.synthMod.synthDoneSpeaking.notify = lambda synth=None: notifiedDone.append(True)
            noPlayerDriver._speak_worker(["Hello"], "en1", 50, False, 50, 100, "0", threading.Event())
            self.assertEqual([], notifiedDone)
        finally:
            self.synthMod.synthDoneSpeaking.notify = origDone

        # 8. updateGui._download_update_with_dialog finishes with exception if worker.start() raises.
        controller = updateGui._UpdateCheckController(updateGui._CHECK_MODE_MANUAL)
        dummyInfo = updateGui.updater.UpdateInfo(
            version="2.0",
            url="https://example.invalid/addon.nvda-addon",
            size=10,
            sha256="0" * 64,
            minimumNVDAVersion="2024.1",
            lastTestedNVDAVersion="2026.2",
            releaseNotes="",
        )
        checkRes = updateGui.updater.UpdateCheckResult(
            currentVersion="1.0",
            update=dummyInfo,
            available=True,
            manifestPath=Path("unused.json"),
        )

        class _FakeDlDialog:
            def __init__(self, *a: Any, **k: Any) -> None:
                self.cancelEvent = threading.Event()
                self._finished = False
                self.result: object = None

            def finish(self, res: object) -> None:
                self.result = res
                self._finished = True

            def _cancel_download(self, quiet: bool = False) -> None:
                self.cancelEvent.set()

            def Destroy(self) -> None:
                pass

        with (
            mock.patch.object(updateGui, "_UpdateDownloadDialog", _FakeDlDialog),
            mock.patch.object(updateGui.threading, "Thread", FailingThread),
            mock.patch.object(updateGui.wx, "CallAfter", side_effect=lambda fn, *a: fn(*a), create=True),
            mock.patch.object(updateGui, "popup_parent_context", return_value=contextlib.nullcontext(None)),
        ):
            res = controller._download_update_with_dialog(checkRes, None)  # type: ignore[arg-type]
        self.assertIsInstance(res, RuntimeError)

        # 9. VoiceManagerDialog._run_worker clears isBusy and runs onClosingResult when wx.CallAfter fails at shutdown.
        vmMod = plugin.voiceManager
        vm = self._make_stub_voice_manager()
        closingResults: list[object] = []

        def _work_and_close() -> dict[str, int]:
            vm._closing = True
            return {"ok": 1}

        with (
            mock.patch.object(vmMod.threading, "Thread", SyncThread),
            mock.patch.object(vmMod.wx, "CallAfter", side_effect=RuntimeError("app exited"), create=True),
        ):
            vm._run_worker(_work_and_close, lambda _r: None, "Busy", onClosingResult=closingResults.append)
        self.assertFalse(vm.isBusy)
        self.assertEqual([{"ok": 1}], closingResults)

        # 10. GoogleTtsSettingsPanel._refresh_preferred_language_choices restores saved preferred language when unselected,
        #     and _store_selected_auto_language_profile reads autoProfileCapPitchEdit.GetValue().
        settingsMod = plugin.settings
        panel = settingsMod.GoogleTtsSettingsPanel.__new__(settingsMod.GoogleTtsSettingsPanel)
        panel._languageValues = ["en-US", "vi-VN"]
        panel._languageCounts = {"en-US": 1, "vi-VN": 1}
        panel._savedAutoLanguagePreferred = "vi-VN"
        panel._preferredLanguageValues = []
        panel._autoLanguageProfiles = {
            "en-US": {"enabled": True},
            "vi-VN": {"enabled": True},
        }
        prefChoices: list[str] = []
        prefSelection = [-1]
        panel.preferredLanguageChoice = SimpleNamespace(
            GetSelection=lambda: prefSelection[0],
            Clear=lambda: prefChoices.clear(),
            Append=lambda label: prefChoices.append(label),
            SetSelection=lambda idx: prefSelection.__setitem__(0, idx),
        )
        panel._refresh_preferred_language_choices()
        self.assertEqual(1, prefSelection[0])

        panel._speakersByLanguage = {"vi-VN": [SimpleNamespace(id="vi-pkg:s1")]}
        panel._speechDefaults = {"voice": "vi-pkg:s1"}
        panel.autoProfileLanguageChoice = SimpleNamespace(GetSelection=lambda: 1)
        panel.autoProfileVoiceChoice = SimpleNamespace(GetSelection=lambda: 0)
        panel.autoProfileEnabledCheck = SimpleNamespace(GetValue=lambda: True)
        panel.autoProfileRateSlider = SimpleNamespace(GetValue=lambda: 60)
        panel.autoProfileRateBoostCheck = SimpleNamespace(GetValue=lambda: False)
        panel.autoProfilePitchSlider = SimpleNamespace(GetValue=lambda: 55)
        panel.autoProfileVolumeSlider = SimpleNamespace(GetValue=lambda: 90)
        panel.autoProfileCapPitchEdit = SimpleNamespace(GetValue=lambda: 25)
        panel.autoProfileSayCapCheck = SimpleNamespace(GetValue=lambda: True)
        panel.autoProfileBeepCapsCheck = SimpleNamespace(GetValue=lambda: False)
        panel.autoProfileSpellingCheck = SimpleNamespace(GetValue=lambda: True)
        panel._store_selected_auto_language_profile(1)
        self.assertEqual(25, panel._autoLanguageProfiles["vi-VN"]["capPitchChange"])

        # 11. _nvda_unicode_normalization_enabled handles FeatureFlag strings ("enabled"/"disabled"/"default") and bool objects,
        #     and _close_voice_manager skips Destroy() on already-deleting dialogs.
        class _FakeFlag:
            def __init__(self, active: bool) -> None:
                self._active = active

            def __bool__(self) -> bool:
                return self._active

        for rawVal, expected in (
            ("enabled", True),
            ("disabled", False),
            ("default", False),
            (_FakeFlag(True), True),
            (_FakeFlag(False), False),
        ):
            with self._patched_conf(speech={"unicodeNormalization": rawVal}):
                self.assertIs(expected, plugin._nvda_unicode_normalization_enabled())

        destroyedFlag: list[bool] = []
        preparedFlag: list[bool] = []
        origDlg = plugin._dialog
        try:
            plugin._dialog = SimpleNamespace(
                prepare_for_shutdown=lambda: preparedFlag.append(True),
                IsBeingDeleted=lambda: True,
                Destroy=lambda: destroyedFlag.append(True),
            )
            plugin._close_voice_manager()
        finally:
            plugin._dialog = origDlg
        self.assertEqual([True], preparedFlag)
        self.assertEqual([], destroyedFlag)

    def test_queued_speech_prefetch_cross_version_and_safety(self) -> None:
        """Verify queued-speech background prefetch across NVDA 2024.1-2027 hooks, concurrency, and error guards."""
        cmds = self.stubs["speech.commands"]
        mode0 = self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN
        mode2 = self.synthMod._PAUSE_MODE_SHORTEN_ALL
        audible = b"\x00\x04" * 1600  # ~66ms audible 16-bit PCM @ 24kHz
        trailingSilence = b"\x00\x00" * 4800  # 200ms silence

        def _wait_prefetch_idle(drv: Any, timeout: float = 2.0) -> bool:
            deadline = time.monotonic() + timeout
            with drv._prefetchCondition:
                while (drv._prefetchQueue or drv._activePrefetchDone is not None) and time.monotonic() < deadline:
                    drv._prefetchCondition.wait(timeout=0.05)
                return not drv._prefetchQueue and drv._activePrefetchDone is None

        _EndUtteranceCommand = cmds.EndUtteranceCommand
        _ConfigProfileTriggerCommand = _StubConfigProfileTriggerCommand
        _BaseCallbackCommand = _StubBaseCallbackCommand

        class _CancellableSpeechCommand:
            def __init__(self, cancelled: bool = False) -> None:
                self.isCancelled = cancelled

        with (
            mock.patch.object(cmds, "ConfigProfileTriggerCommand", _ConfigProfileTriggerCommand, create=True),
            mock.patch.object(cmds, "BaseCallbackCommand", _BaseCallbackCommand, create=True),
            mock.patch.object(cmds, "_CancellableSpeechCommand", _CancellableSpeechCommand, create=True),
        ):
            # 1. End-to-end prefetch while live utterance plays: U2 becomes a cache hit with identical shortened PCM.
            bridgeCalls: list[str] = []
            prefetchStored = threading.Event()
            fedPcm: list[bytes] = []

            def _speak_with_silence(
                text: str,
                options: dict[str, Any],
                onAudio: Any,
                cancelEvent: Any = None,
                onMark: Any = None,
                **_kwargs: Any,
            ) -> dict[str, Any]:
                bridgeCalls.append(text)
                if onMark is not None and "," in text:
                    commaIdx = text.index(",")
                    onMark(0, 0)
                    onMark(commaIdx, len(audible) // 2)
                    onMark(commaIdx + 2, (len(audible) + len(trailingSilence)) // 2)
                onAudio(audible)
                onAudio(trailingSilence)
                if "," in text:
                    onAudio(audible)
                    onAudio(trailingSilence)
                if "Prefetched" in text:
                    prefetchStored.set()
                return {"success": True, "done": True, "segmentEnds": 0}

            driver = self._make_real_driver(
                bridgeSpeak=_speak_with_silence,
                player=self._make_fake_player(feed=fedPcm.append),
                pauseMode=mode2,
            )
            driver._bridge.is_connected = lambda: True
            try:
                # Mark U1 active so _on_speech_queued enqueues U2.
                driver._activeCancelEvent = threading.Event()
                driver._on_speech_queued(
                    speechSequence=["Prefetched, ", "next item  ", _CancellableSpeechCommand(False)],
                    priority=0,
                )
                self.assertTrue(prefetchStored.wait(timeout=2.0))
                opts = driver._speech_options(50, 50, 100, "en1", False)
                u2Key = driver._short_cache_key("Prefetched, next item", opts, None, mode2)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not driver._has_cached_audio(u2Key):
                    time.sleep(0.01)
                self.assertTrue(driver._has_cached_audio(u2Key))
                self.assertEqual(["Prefetched, next item"], bridgeCalls)
                cachedPcm = driver._shortAudioCache[u2Key]
                # Speaking U2 now hits cache with 0 extra bridge calls.
                driver._activeCancelEvent = None
                driver._speak_text("Prefetched, next item", opts, threading.Event(), pauseShorteningMode=mode2)
                self.assertEqual(["Prefetched, next item"], bridgeCalls)
                self.assertEqual([cachedPcm], fedPcm)

                # Verify prefetched PCM is byte-for-byte identical to live uncached synthesis.
                driver._clear_short_audio_cache()
                fedPcm.clear()
                driver._speak_text("Prefetched, next item", opts, threading.Event(), pauseShorteningMode=mode2)
                self.assertEqual(2, len(bridgeCalls))
                self.assertEqual(cachedPcm, b"".join(fedPcm))

                # 2. In-flight prefetch join: live _speak_text for SAME key waits instead of duplicating synthesis.
                driver._clear_short_audio_cache()
                fedPcm.clear()
                inFlightStarted = threading.Event()
                inFlightRelease = threading.Event()
                joinCalls: list[str] = []

                def _gated_prefetch_speak(
                    text: str,
                    options: dict[str, Any],
                    onAudio: Any,
                    cancelEvent: Any = None,
                    **_kwargs: Any,
                ) -> dict[str, Any]:
                    joinCalls.append(text)
                    inFlightStarted.set()
                    inFlightRelease.wait(timeout=2.0)
                    onAudio(audible)
                    return {"success": True, "done": True, "segmentEnds": 0}

                driver._bridge.speak = _gated_prefetch_speak
                driver._activeCancelEvent = threading.Event()
                driver._on_speech_queued(speechSequence=["Joined item  "], priority=0)
                self.assertTrue(inFlightStarted.wait(timeout=2.0))
                liveDone = threading.Event()

                def _run_live_join() -> None:
                    driver._speak_text("Joined item", opts, threading.Event(), pauseShorteningMode=mode2)
                    liveDone.set()

                liveThread = threading.Thread(target=_run_live_join, daemon=True)
                liveThread.start()
                try:
                    self.assertFalse(liveDone.wait(timeout=0.05))
                finally:
                    inFlightRelease.set()
                self.assertTrue(liveDone.wait(timeout=2.0))
                liveThread.join(timeout=1.0)
                self.assertEqual(["Joined item"], joinCalls)
                self.assertEqual([audible], fedPcm)

                # 3. Mismatched live speech cancels in-flight prefetch cleanly with no concurrent bridge calls.
                driver._clear_short_audio_cache()
                fedPcm.clear()
                mismatchStarted = threading.Event()
                mismatchCancelled = threading.Event()
                concLock = threading.Lock()
                activeBridge = 0
                maxBridge = 0

                def _mismatch_bridge_speak(
                    text: str,
                    options: dict[str, Any],
                    onAudio: Any,
                    cancelEvent: Any = None,
                    **_kwargs: Any,
                ) -> dict[str, Any]:
                    nonlocal activeBridge, maxBridge
                    with concLock:
                        activeBridge += 1
                        maxBridge = max(maxBridge, activeBridge)
                    try:
                        if text == "Speculative item":
                            mismatchStarted.set()
                            if cancelEvent is not None and cancelEvent.wait(timeout=2.0):
                                mismatchCancelled.set()
                                raise self.synthMod.CdpCancelled()
                        onAudio(audible)
                        return {"success": True, "done": True, "segmentEnds": 0}
                    finally:
                        with concLock:
                            activeBridge -= 1

                driver._bridge.speak = _mismatch_bridge_speak
                driver._activeCancelEvent = threading.Event()
                driver._on_speech_queued(speechSequence=["Speculative item  "], priority=0)
                self.assertTrue(mismatchStarted.wait(timeout=2.0))
                driver._speak_text("Urgent live item", opts, threading.Event(), pauseShorteningMode=mode2)
                self.assertTrue(mismatchCancelled.is_set())
                self.assertEqual(1, maxBridge)
                specKey = driver._short_cache_key("Speculative item", opts, None, mode2)
                self.assertFalse(driver._has_cached_audio(specKey))

                # 4. Epoch fencing: clearing cache during in-flight prefetch drops stale audio.
                driver._clear_short_audio_cache()
                epochStarted = threading.Event()
                epochRelease = threading.Event()

                def _epoch_bridge_speak(
                    text: str,
                    options: dict[str, Any],
                    onAudio: Any,
                    cancelEvent: Any = None,
                    **_kwargs: Any,
                ) -> dict[str, Any]:
                    epochStarted.set()
                    epochRelease.wait(timeout=2.0)
                    onAudio(audible)
                    return {"success": True, "done": True, "segmentEnds": 0}

                driver._bridge.speak = _epoch_bridge_speak
                driver._activeCancelEvent = threading.Event()
                driver._on_speech_queued(speechSequence=["Stale item  "], priority=0)
                self.assertTrue(epochStarted.wait(timeout=2.0))
                try:
                    driver._clear_short_audio_cache()
                finally:
                    epochRelease.set()
                self.assertTrue(_wait_prefetch_idle(driver))
                staleKey = driver._short_cache_key("Stale item", opts, None, mode2)
                self.assertFalse(driver._has_cached_audio(staleKey))

                # 5. Guards: idle without EndUtterance, Spri.NOW, profile trigger, cancelled, long text, disconnected, errors.
                driver._clear_short_audio_cache()
                guardCalls: list[str] = []

                def _record_guard_speak(text: str, *_a: Any, **_k: Any) -> dict[str, Any]:
                    guardCalls.append(text)
                    return {"success": True, "done": True, "segmentEnds": 0}

                driver._bridge.speak = _record_guard_speak
                driver._activeCancelEvent = None
                driver._on_speech_queued(speechSequence=["Idle single  "], priority=0)
                driver._activeCancelEvent = threading.Event()
                driver._on_speech_queued(speechSequence=["Interrupt now  "], priority=2)
                driver._on_speech_queued(
                    speechSequence=[_ConfigProfileTriggerCommand(), "Profile switch  "], priority=0
                )
                driver._on_speech_queued(speechSequence=["Cancelled  ", _CancellableSpeechCommand(True)], priority=0)
                driver._on_speech_queued(speechSequence=["x" * 450], priority=0)
                self.assertTrue(_wait_prefetch_idle(driver))
                self.assertEqual([], guardCalls)

                # Disconnected bridge must not cold-start browser for prefetch.
                driver._bridge.is_connected = lambda: False
                driver._on_speech_queued(speechSequence=["When disconnected  "], priority=0)
                self.assertTrue(_wait_prefetch_idle(driver))
                self.assertEqual([], guardCalls)

                # Runtime error during prefetch must never trigger fallback or increment _consecutiveRuntimeErrors.
                driver._bridge.is_connected = lambda: True
                errTriggered = threading.Event()

                def _failing_prefetch(*_a: Any, **_k: Any) -> dict[str, Any]:
                    errTriggered.set()
                    raise RuntimeError("transient prefetch boom")

                driver._bridge.speak = _failing_prefetch
                fallbackCalls: list[str] = []
                driver._trigger_fatal_fallback_async = fallbackCalls.append
                driver._on_speech_queued(speechSequence=["Will fail  "], priority=0)
                self.assertTrue(errTriggered.wait(timeout=2.0))
                self.assertTrue(_wait_prefetch_idle(driver))
                self.assertEqual(0, driver._consecutiveRuntimeErrors)
                self.assertEqual([], fallbackCalls)

                # Single-call EndUtteranceCommand follow-up when idle + Spri.NEXT priority ordering.
                orderedCalls: list[str] = []
                orderDone = threading.Event()

                def _ordered_speak(text: str, _opts: Any, onAudio: Any, *_a: Any, **_k: Any) -> dict[str, Any]:
                    orderedCalls.append(text)
                    onAudio(audible)
                    if len(orderedCalls) >= 2:
                        orderDone.set()
                    return {"success": True, "done": True, "segmentEnds": 0}

                driver._bridge.speak = _ordered_speak
                driver._pauseMode = mode0
                driver._activeCancelEvent = None
                with driver._prefetchCondition:
                    driver._liveBridgeSpeaking = True
                driver._on_speech_queued(
                    speechSequence=["First  ", _EndUtteranceCommand(), "Second  "],
                    priority=0,
                )
                driver._activeCancelEvent = threading.Event()
                driver._on_speech_queued(speechSequence=["Priority next  "], priority=1)
                driver._release_bridge_from_live_speech()
                self.assertTrue(orderDone.wait(timeout=2.0))
                self.assertEqual(["Priority next", "Second"], orderedCalls[:2])
            finally:
                driver._activeCancelEvent = None
                driver.terminate()
                prefetchThread = getattr(driver, "_prefetchThread", None)
                self.assertTrue(prefetchThread is None or not prefetchThread.is_alive())

        # 6. Cross-version NVDA hook registration & clean teardown:
        #    (a) NVDA 2025.1-2027 speech.extensions.pre_speechQueued
        registeredHandlers: list[Any] = []
        fakePreSpeechQueued = SimpleNamespace(
            register=registeredHandlers.append,
            unregister=lambda fn: registeredHandlers.remove(fn) if fn in registeredHandlers else None,
        )
        fakeExtMod = SimpleNamespace(pre_speechQueued=fakePreSpeechQueued)
        d25 = self._make_real_driver()
        try:
            with mock.patch.dict(sys.modules, {"speech.extensions": fakeExtMod}):
                d25._register_speech_queued_hook()
            self.assertEqual(1, len(registeredHandlers))
            self.assertIs(d25._speechQueuedExtension, fakePreSpeechQueued)
            d25._unregister_speech_queued_hook()
            self.assertEqual([], registeredHandlers)
        finally:
            d25.terminate()

        #    (b) NVDA 2024.1-2024.4 fallback wrapping speech.speech._manager.speak without ref cycle
        class _FakeSpeechManager:
            def __init__(self) -> None:
                self.calls: list[tuple[Any, Any]] = []

            def speak(self, speechSequence: Any, priority: Any = 0) -> str:
                self.calls.append((speechSequence, priority))
                return "ok"

        fakeManager = _FakeSpeechManager()
        fakeSpeechMod = SimpleNamespace(_manager=fakeManager)
        fakeEmptyExtMod = SimpleNamespace()
        d24 = self._make_real_driver()
        seenQueued: list[tuple[Any, Any]] = []
        d24._on_speech_queued = lambda speechSequence=None, priority=0, **_k: seenQueued.append(
            (speechSequence, priority)
        )
        try:
            with mock.patch.dict(
                sys.modules,
                {"speech.extensions": fakeEmptyExtMod, "speech.speech": fakeSpeechMod},
            ):
                d24._register_speech_queued_hook()
            self.assertIn("speak", fakeManager.__dict__)
            self.assertEqual("ok", fakeManager.speak(["Next  "], 0))
            self.assertEqual([(["Next  "], 0)], seenQueued)
            self.assertEqual([(["Next  "], 0)], fakeManager.calls)
            d24._unregister_speech_queued_hook()
            # Bound method restored via delattr (no instance attr pinned).
            self.assertNotIn("speak", fakeManager.__dict__)
            # Even if another add-on wrapped on top, pass-through flag stops invoking _on_speech_queued.
            with mock.patch.dict(
                sys.modules,
                {"speech.extensions": fakeEmptyExtMod, "speech.speech": fakeSpeechMod},
            ):
                d24._register_speech_queued_hook()
            wrapped = fakeManager.speak
            fakeManager.speak = lambda seq, prio=0: wrapped(seq, prio)
            d24._unregister_speech_queued_hook()
            seenQueued.clear()
            self.assertEqual("ok", fakeManager.speak(["After terminate  "], 0))
            self.assertEqual([], seenQueued)
        finally:
            d24.terminate()

    def test_prefetch_com_safety_param_replay_dedup_and_global_plugin_hardening(self) -> None:
        """Cover COM-safe _isCancelled reads, live-cache dedup, EndUtterance param replay, and globalPlugins hardening."""
        cmds = self.stubs["speech.commands"]
        plugin = self.pluginMod
        synthDriverHandler = self.stubs["synthDriverHandler"]
        mode0 = self.synthMod._PAUSE_MODE_DO_NOT_SHORTEN
        audible = b"\x00\x04" * 1600

        _EndUtteranceCommand = cmds.EndUtteranceCommand
        _ConfigProfileTriggerCommand = _StubConfigProfileTriggerCommand

        class _ComPropertyCancellable:
            def __init__(self, cancelled: bool = False) -> None:
                self._isCancelled = cancelled
                self.getterCalls = 0

            @property
            def isCancelled(self) -> bool:
                self.getterCalls += 1
                raise AssertionError("COM property getter must not run during prefetch inspection")

        # 1. COM-safe _isCancelled property inspection + EndUtteranceCommand param replay & leading/consecutive splits
        #    + allowReconnect=False forwarding + _liveSpeakingCacheKey dedup.
        with (
            mock.patch.object(cmds, "ConfigProfileTriggerCommand", _ConfigProfileTriggerCommand, create=True),
            mock.patch.object(cmds, "_CancellableSpeechCommand", _ComPropertyCancellable, create=True),
        ):
            capturedCalls: list[tuple[str, dict[str, Any], bool | None]] = []
            callDone = threading.Event()

            def _recording_speak(
                text: str,
                options: dict[str, Any],
                onAudio: Any,
                cancelEvent: Any = None,
                *,
                allowReconnect: bool = True,
                **_kw: Any,
            ) -> dict[str, Any]:
                capturedCalls.append((text, dict(options), allowReconnect))
                onAudio(audible)
                callDone.set()
                return {"success": True, "done": True, "segmentEnds": 0}

            driver = self._make_real_driver(bridgeSpeak=_recording_speak, pauseMode=mode0)
            driver._bridge.is_connected = lambda: True
            try:
                # COM property getter must NOT be invoked; _isCancelled=True must still cancel prefetch.
                cancelledCmd = _ComPropertyCancellable(cancelled=True)
                driver._activeCancelEvent = threading.Event()
                driver._on_speech_queued(speechSequence=["Skip cancelled  ", cancelledCmd], priority=0)
                self.assertEqual(0, cancelledCmd.getterCalls)
                self.assertEqual([], capturedCalls)

                # Leading + consecutive EndUtteranceCommand with RateCommand replay into utterance 1 when idle.
                activeCmd = _ComPropertyCancellable(cancelled=False)
                driver._activeCancelEvent = None
                driver._on_speech_queued(
                    speechSequence=[
                        _EndUtteranceCommand(),
                        cmds.RateCommand(offset=20),
                        "Utterance zero  ",
                        _EndUtteranceCommand(),
                        _EndUtteranceCommand(),
                        "Utterance one  ",
                        activeCmd,
                    ],
                    priority=0,
                )
                self.assertTrue(callDone.wait(timeout=2.0))
                self.assertEqual(0, activeCmd.getterCalls)
                self.assertEqual(1, len(capturedCalls))
                self.assertEqual("Utterance one", capturedCalls[0][0])
                self.assertEqual(self.synthMod.audio_math.rate_to_chrome(70, False), capturedCalls[0][1]["rate"])
                self.assertIs(False, capturedCalls[0][2])

                # ConfigProfileTriggerCommand in utterance 0 bails out of utterance 1 prefetch.
                capturedCalls.clear()
                callDone.clear()
                driver._on_speech_queued(
                    speechSequence=[
                        _ConfigProfileTriggerCommand(),
                        "Utterance zero  ",
                        _EndUtteranceCommand(),
                        "After trigger  ",
                    ],
                    priority=0,
                )
                with driver._prefetchCondition:
                    self.assertEqual(0, len(driver._prefetchQueue))
                self.assertEqual([], capturedCalls)

                # Live speech holding _liveSpeakingCacheKey blocks prefetch from duplicating synthesis.
                opts = driver._speech_options(50, 50, 100, "en1", False)
                dupKey = driver._short_cache_key("Live duplicate", opts, None, mode0)
                with driver._prefetchCondition:
                    driver._liveSpeakingCacheKey = dupKey
                driver._activeCancelEvent = threading.Event()
                driver._on_speech_queued(speechSequence=["Live duplicate  "], priority=0)
                deadline = time.monotonic() + 2.0
                with driver._prefetchCondition:
                    while (
                        driver._prefetchQueue or driver._activePrefetchDone is not None
                    ) and time.monotonic() < deadline:
                        driver._prefetchCondition.wait(timeout=0.05)
                self.assertEqual([], capturedCalls)
                driver._clear_live_speaking_cache_key(dupKey)

                # NVDA 2024 fallback wrapper preserves functools.wraps metadata and clears driverRef on unregister.
                class _Mgr:
                    def speak(self, speechSequence: Any, priority: Any = 0) -> str:
                        """Original speak docstring."""
                        return "ok"

                mgr = _Mgr()
                with mock.patch.dict(
                    sys.modules,
                    {"speech.extensions": SimpleNamespace(), "speech.speech": SimpleNamespace(_manager=mgr)},
                ):
                    driver._register_speech_queued_hook()
                wrappedSpeak = mgr.speak
                self.assertEqual("speak", wrappedSpeak.__name__)
                self.assertEqual("Original speak docstring.", wrappedSpeak.__doc__)
                patchTuple = driver._speechManagerFallbackPatch
                assert patchTuple is not None
                driverRef = patchTuple[5]
                self.assertIs(driver, driverRef[0])
                driver._unregister_speech_queued_hook()
                self.assertIsNone(driverRef[0])
            finally:
                driver._activeCancelEvent = None
                driver.terminate()

        # 2. Foreign setSynth / _setSynth wrappers without functools.wraps must not recurse on plugin reload.
        origSetSynth = synthDriverHandler.setSynth
        origInternal = getattr(synthDriverHandler, "_setSynth", None)
        origCalls: list[str] = []
        origInternalCalls: list[str] = []

        def base_set_synth(name: str, isFallback: bool = False) -> bool:
            origCalls.append(name)
            return True

        def base_internal_set_synth(name: str) -> bool:
            origInternalCalls.append(name)
            return True

        try:
            plugin._unpatch_synth_selection()
            plugin._retainedSetSynth = None
            plugin._retainedInternalSetSynth = None
            synthDriverHandler.setSynth = base_set_synth
            synthDriverHandler._setSynth = base_internal_set_synth
            plugin._patch_synth_selection()

            # (a) Plain closure wrapper without functools.wraps
            prevOuter = synthDriverHandler.setSynth
            prevInner = synthDriverHandler._setSynth

            def foreign_set_synth(name: str, isFallback: bool = False) -> bool:
                return prevOuter(name, isFallback)

            def foreign_internal(name: str) -> bool:
                return prevInner(name)

            synthDriverHandler.setSynth = foreign_set_synth
            synthDriverHandler._setSynth = foreign_internal
            plugin._unpatch_synth_selection()
            plugin._patch_synth_selection()
            self.assertTrue(synthDriverHandler.setSynth("espeak"))
            self.assertTrue(synthDriverHandler._setSynth("espeak"))
            self.assertEqual(["espeak"], origCalls)
            self.assertEqual(["espeak"], origInternalCalls)

            # (b) Opaque wrapper whose captured reference cannot be discovered by _callable_contains_target
            plugin._unpatch_synth_selection()
            with mock.patch.object(plugin, "_callable_contains_target", return_value=False):
                plugin._patch_synth_selection()
            self.assertTrue(synthDriverHandler.setSynth("oneCore"))
            self.assertTrue(synthDriverHandler._setSynth("oneCore"))
            self.assertEqual(["espeak", "oneCore"], origCalls)
            self.assertEqual(["espeak", "oneCore"], origInternalCalls)
            plugin._unpatch_synth_selection()
        finally:
            plugin._unpatch_synth_selection()
            plugin._retainedSetSynth = None
            plugin._retainedInternalSetSynth = None
            plugin._restore_wrapper_metadata(
                plugin._set_synth_with_google_tts_voice_prompt, plugin._SET_SYNTH_WRAPPER_METADATA
            )
            plugin._SET_SYNTH_WRAPPER_METADATA = None
            plugin._restore_wrapper_metadata(
                plugin._internal_set_synth_with_google_tts_voice_prompt, plugin._INTERNAL_SET_SYNTH_WRAPPER_METADATA
            )
            plugin._INTERNAL_SET_SYNTH_WRAPPER_METADATA = None
            synthDriverHandler.setSynth = origSetSynth
            if origInternal is not None:
                synthDriverHandler._setSynth = origInternal
            elif hasattr(synthDriverHandler, "_setSynth"):
                delattr(synthDriverHandler, "_setSynth")

        # 3. GlobalPlugin.terminate() still unpatches hooks when voiceManagerMenuItem.GetId() raises RuntimeError.
        gp = plugin.GlobalPlugin.__new__(plugin.GlobalPlugin)
        gp._startupUpdateCheckRegistered = False
        gp.voiceManagerMenuItem = SimpleNamespace(GetId=mock.Mock(side_effect=RuntimeError("dead menu item")))
        unpatchCalls: list[str] = []
        with (
            mock.patch.object(plugin, "_unpatch_synth_selection", side_effect=lambda: unpatchCalls.append("synth")),
            mock.patch.object(plugin, "_unpatch_read_only_text_setting", side_effect=lambda: unpatchCalls.append("ro")),
            mock.patch.object(
                plugin, "_unpatch_voice_dictionary_dialog", side_effect=lambda: unpatchCalls.append("vdd")
            ),
            mock.patch.object(
                plugin, "_unpatch_google_tts_voice_dictionary_loading", side_effect=lambda: unpatchCalls.append("vdl")
            ),
            mock.patch.object(
                plugin, "_unregister_auto_language_speech_filter", side_effect=lambda: unpatchCalls.append("filter")
            ),
            mock.patch.object(
                plugin, "_unpatch_auto_language_voice_dictionary", side_effect=lambda: unpatchCalls.append("auto")
            ),
            mock.patch.object(plugin.standby, "terminate"),
            mock.patch.object(plugin, "_close_voice_manager"),
        ):
            gp.terminate()
        self.assertIsNone(gp.voiceManagerMenuItem)
        self.assertEqual(["synth", "ro", "vdd", "vdl", "filter", "auto"], unpatchCalls)

        # 4. Dead modal dialog Destroy() is skipped in updateGui/uiUtils, and closed _start_worker does not start thread.
        updateGui = plugin.updateGui
        controller = updateGui._UpdateCheckController(mode="manual")
        destroyedCalls: list[bool] = []
        startedThreads: list[bool] = []

        class _ClosedDlDialog:
            def __init__(self, _parent: Any, _res: Any) -> None:
                self.cancelEvent = threading.Event()
                self._finished = True
                self.result: object = "already-done"

            def _cancel_download(self, *, quiet: bool = False) -> None:
                pass

            def IsBeingDeleted(self) -> bool:
                return True

            def Destroy(self) -> None:
                destroyedCalls.append(True)

        class _TrackingThread:
            def __init__(self, *, target: Any, **_kw: Any) -> None:
                self._target = target

            def start(self) -> None:
                startedThreads.append(True)

        with (
            mock.patch.object(updateGui, "_UpdateDownloadDialog", _ClosedDlDialog),
            mock.patch.object(updateGui.threading, "Thread", _TrackingThread),
            mock.patch.object(updateGui.wx, "CallAfter", side_effect=lambda fn, *a: fn(*a), create=True),
            mock.patch.object(updateGui, "popup_parent_context", return_value=contextlib.nullcontext(None)),
        ):
            res = controller._download_update_with_dialog(None, SimpleNamespace(update=SimpleNamespace(version="1.2")))  # type: ignore[arg-type]
        self.assertEqual("already-done", res)
        self.assertEqual([], startedThreads)
        self.assertEqual([], destroyedCalls)

        # 5. VoiceManagerDialog: mid-callback RuntimeError still syncs via onClosingResult, off-main-thread CallAfter
        #    failure skips onClosingResult during shutdown, and profile-authoritative candidate retention prevents
        #    falsely disabling auto-language detection when autoLanguageCandidates is stale.
        vmMod = plugin.voiceManager
        vm = self._make_stub_voice_manager()
        midCrashSyncs: list[object] = []

        def _done_raises(_res: Any) -> None:
            raise RuntimeError("dialog destroyed mid-refresh")

        with (
            mock.patch.object(vmMod.threading, "Thread", SyncThread),
            mock.patch.object(vmMod.wx, "CallAfter", side_effect=lambda fn, *a: fn(*a), create=True),
            mock.patch.object(vmMod, "window_is_alive", return_value=True),
        ):
            vm._run_worker(lambda: {"succeededIds": ["en"]}, _done_raises, "Busy", onClosingResult=midCrashSyncs.append)
        self.assertFalse(vm.isBusy)
        self.assertEqual([{"succeededIds": ["en"]}], midCrashSyncs)

        # Off-main-thread wx.CallAfter failure during shutdown must NOT call onClosingResult on the worker thread.
        bgSyncs: list[object] = []
        bgDone = threading.Event()
        fakeShutdownCore = ModuleType("core")
        fakeShutdownCore._hasShutdownBeenTriggered = True  # type: ignore[attr-defined]
        vm.isBusy = False
        vm._closing = False

        def _work_and_close_bg() -> dict[str, int]:
            vm._closing = True
            return {"ok": 1}

        class _TrackedBgThread(threading.Thread):
            def run(self) -> None:
                try:
                    super().run()
                finally:
                    bgDone.set()

        with (
            mock.patch.dict(sys.modules, {"core": fakeShutdownCore}),
            mock.patch.object(vmMod.threading, "Thread", _TrackedBgThread),
            mock.patch.object(vmMod.wx, "CallAfter", side_effect=RuntimeError("app exited"), create=True),
        ):
            vm._run_worker(_work_and_close_bg, lambda _r: None, "Busy", onClosingResult=bgSyncs.append)
            self.assertTrue(bgDone.wait(timeout=2.0))
        self.assertEqual([], bgSyncs)

        # Profile-authoritative candidate retention when removing an unrelated language with stale candidates string.
        enPkg = self._make_voice_package("en-us-x-multi", speakers=({"speaker": "s1", "name": "s1"},))
        vm._allUsableInstalledPackages = [enPkg]
        with self._patched_conf() as conf:
            conf[plugin.CONFIG_SECTION] = {
                plugin.CONFIG_AUTO_LANGUAGE_DETECTION: True,
                plugin.CONFIG_AUTO_LANGUAGE_CANDIDATES: "vi-VN",
                plugin.CONFIG_AUTO_LANGUAGE_PREFERRED: "vi-VN",
                plugin.CONFIG_AUTO_LANGUAGE_PROFILES: '{"en-US": {"enabled": true, "voice": "en-us-x-multi:s1"}, "vi-VN": {"enabled": true, "voice": "vi-vn-x-multi:s1"}}',
            }
            changed = vm._reset_auto_language_profile_variants_if_removed({"vi-vn-x-multi"})
            self.assertTrue(changed)
            self.assertTrue(conf[plugin.CONFIG_SECTION][plugin.CONFIG_AUTO_LANGUAGE_DETECTION])
            self.assertEqual("en-US", conf[plugin.CONFIG_SECTION][plugin.CONFIG_AUTO_LANGUAGE_CANDIDATES])
            self.assertEqual("en-US", conf[plugin.CONFIG_SECTION][plugin.CONFIG_AUTO_LANGUAGE_PREFERRED])

        # 6. _nvda_unicode_normalization_enabled resolves string "default" via config.conf.getConfigValidation.
        configStub = self.stubs["config"]
        with self._patched_conf(speech={"unicodeNormalization": "default"}):
            self.assertFalse(plugin._nvda_unicode_normalization_enabled())
            with mock.patch.object(
                configStub.conf,
                "getConfigValidation",
                return_value=SimpleNamespace(kwargs={"behaviorOfDefault": "enabled"}, default=True),
                create=True,
            ):
                self.assertTrue(plugin._nvda_unicode_normalization_enabled())
            with mock.patch.object(
                configStub.conf,
                "getConfigValidation",
                return_value=SimpleNamespace(kwargs={"behaviorOfDefault": "disabled"}, default=False),
                create=True,
            ):
                self.assertFalse(plugin._nvda_unicode_normalization_enabled())


if __name__ == "__main__":
    unittest.main()
