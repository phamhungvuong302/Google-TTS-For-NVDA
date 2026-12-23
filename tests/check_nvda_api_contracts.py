"""Statically check the add-on's NVDA API contracts against local NVDA trees.

The checker deliberately does not import NVDA. Importing a source checkout on a
different Python/Windows runtime would execute platform code and would make the
result less reproducible than inspecting the source syntax.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_NVDA_ROOTS = [
    path
    for path in (
        REPO_ROOT.parent / "NVDA source code",
        REPO_ROOT.parent / "nvda",
    )
    if path.exists()
] or [REPO_ROOT.parent / "NVDA source code"]
ADDON_ROOT = REPO_ROOT / "googleTtsForNvda"


@dataclass
class CategoryResult:
    name: str
    errors: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)

    def require(self, condition: bool, message: str) -> None:
        if not condition:
            self.errors.append(message)


class SourceTree:
    def __init__(self, root: Path):
        self.root = root
        self.source = root / "source"
        self._trees: dict[Path, ast.Module] = {}
        self.parse_errors: list[str] = []

    def module_file(self, module: str) -> Path | None:
        base = self.source.joinpath(*module.split("."))
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                return candidate
        return None

    def tree(self, module: str) -> ast.Module | None:
        path = self.module_file(module)
        if path is None:
            return None
        if path not in self._trees:
            try:
                self._trees[path] = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
            except SyntaxError as exc:
                self.parse_errors.append(f"SyntaxError parsing {module} ({path}): {exc}")
                return None
            except (OSError, UnicodeError):
                return None
        return self._trees[path]

    def node(self, module: str, dotted_name: str) -> ast.AST | None:
        return _qualified_member(self.tree(module), dotted_name)

    def has(self, module: str, dotted_name: str) -> bool:
        return self.node(module, dotted_name) is not None

    def text(self, module: str) -> str:
        path = self.module_file(module)
        if path is None:
            return ""
        try:
            return path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            return ""


class GitSourceTree(SourceTree):
    """Read NVDA ``source/`` files directly from a git revision via ``git show``."""

    def __init__(self, repo: Path, ref: str):
        super().__init__(repo)
        self.ref = ref
        self._raw_cache: dict[str, str | None] = {}
        self._git_trees: dict[str, ast.Module | None] = {}

    def _read_git_file(self, relpath: str) -> str | None:
        if relpath not in self._raw_cache:
            proc = subprocess.run(
                ["git", "-C", str(self.root), "show", f"{self.ref}:source/{relpath}"],
                capture_output=True,
                check=False,
            )
            self._raw_cache[relpath] = (
                proc.stdout.decode("utf-8-sig", errors="replace") if proc.returncode == 0 else None
            )
        return self._raw_cache[relpath]

    def _module_source(self, module: str) -> tuple[str, str] | None:
        relBase = "/".join(module.split("."))
        for relpath in (f"{relBase}.py", f"{relBase}/__init__.py"):
            content = self._read_git_file(relpath)
            if content is not None:
                return relpath, content
        return None

    def tree(self, module: str) -> ast.Module | None:
        if module not in self._git_trees:
            loaded = self._module_source(module)
            if loaded is None:
                self._git_trees[module] = None
            else:
                relpath, content = loaded
                try:
                    self._git_trees[module] = ast.parse(content, filename=f"{self.ref}:source/{relpath}")
                except SyntaxError as exc:
                    self.parse_errors.append(f"SyntaxError parsing {module} ({self.ref}:source/{relpath}): {exc}")
                    self._git_trees[module] = None
        return self._git_trees[module]

    def text(self, module: str) -> str:
        loaded = self._module_source(module)
        return loaded[1] if loaded is not None else ""


def _assigned_names(node: ast.AST) -> set[str]:
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names: set[str] = set()

        def _collect(target: ast.AST) -> None:
            if isinstance(target, ast.Name):
                names.add(target.id)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for elt in target.elts:
                    _collect(elt)
            elif isinstance(target, ast.Starred):
                _collect(target.value)

        for target in targets:
            _collect(target)
        return names
    return set()


def _direct_member(parent: ast.AST, name: str) -> ast.AST | None:
    body = getattr(parent, "body", ())
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return node
        if name in _assigned_names(node):
            return node
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.asname or alias.name.split(".")[0]) == name:
                    return node
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (alias.asname or alias.name) == name:
                    return node
    return None


def _qualified_member(parent: ast.AST | None, dottedName: str) -> ast.AST | None:
    current: ast.AST | None = parent
    for part in dottedName.split("."):
        if current is None:
            return None
        current = _direct_member(current, part)
    return current


def _find_nested_def(parent: ast.AST | None, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if parent is None:
        return None
    for node in ast.walk(parent):
        if node is not parent and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _positional_names(node: ast.AST | None) -> tuple[str, ...]:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return ()
    return tuple(arg.arg for arg in (*node.args.posonlyargs, *node.args.args))


def _first_positional_name(node: ast.AST | None) -> str | None:
    positional = _positional_names(node)
    return positional[0] if positional else None


def _has_literal_string_sequence(node: ast.AST | None, expected: tuple[str, ...]) -> bool:
    if node is None:
        return False
    for child in ast.walk(node):
        if not isinstance(child, (ast.Tuple, ast.List)):
            continue
        values = tuple(
            element.value
            for element in child.elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        )
        if len(values) == len(child.elts) and values == expected:
            return True
    return False


def _calls_name(node: ast.AST | None, expectedName: str) -> bool:
    if node is None:
        return False
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        if isinstance(child.func, ast.Name) and child.func.id == expectedName:
            return True
        if isinstance(child.func, ast.Attribute) and child.func.attr == expectedName:
            return True
    return False


def _docstring_constant_ids(node: ast.AST) -> set[int]:
    ids: set[int] = set()
    for child in ast.walk(node):
        if isinstance(child, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and child.body:
            first = child.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _references_identifier(node: ast.AST | None, expected: str) -> bool:
    if node is None:
        return False
    doc_ids = _docstring_constant_ids(node)
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id == expected:
            return True
        if isinstance(child, ast.Attribute) and child.attr == expected:
            return True
        if isinstance(child, ast.Constant) and id(child) not in doc_ids and child.value == expected:
            return True
    return False


def _has_attribute_access(node: ast.AST | None, attrName: str) -> bool:
    if node is None:
        return False
    return any(isinstance(child, ast.Attribute) and child.attr == attrName for child in ast.walk(node))


def _signature(node: ast.AST | None) -> str:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return "<missing>"
    a = node.args
    pos = [arg.arg for arg in (*a.posonlyargs, *a.args)]
    kw = [arg.arg for arg in a.kwonlyargs]
    parts = pos[:]
    if a.vararg:
        parts.append("*" + a.vararg.arg)
    elif kw:
        parts.append("*")
    parts.extend(kw)
    if a.kwarg:
        parts.append("**" + a.kwarg.arg)
    return "(" + ", ".join(parts) + ")"


def _parameters(node: ast.AST | None) -> set[str]:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return set()
    a = node.args
    return {arg.arg for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs)}


def _require_symbols(result: CategoryResult, tree: SourceTree, specs: Iterable[tuple[str, str]]) -> None:
    for module, symbol in specs:
        result.require(tree.has(module, symbol), f"Missing {module}.{symbol}")


def _category(name: str, tree: SourceTree, specs: Iterable[tuple[str, str]]) -> CategoryResult:
    result = CategoryResult(name)
    _require_symbols(result, tree, specs)
    return result


def _speech_hooks_category(tree: SourceTree) -> CategoryResult:
    result = _category(
        "Speech hooks and language profiles",
        tree,
        [
            ("speech.extensions", "speechCanceled"),
            ("speech", "speak"),
            ("speech", "processText"),
            ("speech", "getSpellingSpeech"),
            ("speech.speech", "speak"),
            ("speech.speech", "processText"),
            ("speech.speech", "getSpellingSpeech"),
            ("speech.speech", "getSingleCharDescription"),
            ("speech.speech", "_manager"),
            ("speech.manager", "SpeechManager.speak"),
            ("speech.sayAll", "SayAllHandler"),
            ("speech.sayAll", "_SayAllHandler"),
            ("speech.sayAll", "initialize"),
            ("speech.speechWithoutPauses", "SpeechWithoutPauses.speakWithoutPauses"),
            ("speech.shortcutKeys", "shouldUseSpellingFunctionality"),
            ("speechDictHandler", "loadVoiceDict"),
            ("speech.commands", "LangChangeCommand"),
            ("speech.commands", "BaseCallbackCommand"),
            ("speech.commands", "ConfigProfileTriggerCommand"),
            ("speech.commands", "_CancellableSpeechCommand"),
            ("speech.commands", "SynthParamCommand"),
            ("speech.priorities", "SpeechPriority"),
            ("speech.priorities", "Spri"),
            ("extensionPoints.util", "HandlerRegistrar.register"),
            ("extensionPoints.util", "HandlerRegistrar.unregister"),
            ("extensionPoints.util", "HandlerRegistrar.moveToEnd"),
        ],
    )
    cancellable_cls = tree.node("speech.commands", "_CancellableSpeechCommand")
    result.require(
        tree.has("speech.commands", "_CancellableSpeechCommand.isCancelled")
        and _references_identifier(cancellable_cls, "_isCancelled"),
        "Missing _CancellableSpeechCommand.isCancelled / _isCancelled",
    )
    synth_param_cls = tree.node("speech.commands", "SynthParamCommand")
    result.require(
        tree.has("speech.commands", "SynthParamCommand.isDefault")
        or _references_identifier(synth_param_cls, "isDefault"),
        "Missing speech.commands.SynthParamCommand.isDefault",
    )
    spri_cls = tree.node("speech.priorities", "SpeechPriority")
    for prio_name, prio_val in (("NORMAL", 0), ("NEXT", 1), ("NOW", 2)):
        prio_node = _direct_member(spri_cls, prio_name) if spri_cls is not None else None
        is_expected_int = (
            isinstance(prio_node, ast.Assign)
            and isinstance(prio_node.value, ast.Constant)
            and prio_node.value.value == prio_val
        ) or (
            isinstance(prio_node, ast.AnnAssign)
            and isinstance(prio_node.value, ast.Constant)
            and prio_node.value.value == prio_val
        )
        result.require(
            is_expected_int,
            f"speech.priorities.SpeechPriority.{prio_name} must equal {prio_val}",
        )
    has_suppress_norm = tree.has("speech.commands", "SuppressUnicodeNormalizationCommand")
    if has_suppress_norm:
        suppress_init = tree.node("speech.commands", "SuppressUnicodeNormalizationCommand.__init__")
        result.require(
            _positional_names(suppress_init)[:2] == ("self", "state"),
            f"Unexpected speech.commands.SuppressUnicodeNormalizationCommand.__init__{_signature(suppress_init)}",
        )
    move_to_end_fn = tree.node("extensionPoints.util", "HandlerRegistrar.moveToEnd")
    result.require(
        _positional_names(move_to_end_fn)[:3] == ("self", "handler", "last"),
        f"Unexpected extensionPoints.util.HandlerRegistrar.moveToEnd{_signature(move_to_end_fn)}",
    )
    result.require(
        _references_identifier(tree.node("speech.speechWithoutPauses", "SpeechWithoutPauses"), "speak"),
        "Missing speech.speechWithoutPauses.SpeechWithoutPauses.speak attribute",
    )
    swp_fn = tree.node("speech.speechWithoutPauses", "SpeechWithoutPauses.speakWithoutPauses")
    result.require(
        _positional_names(swp_fn)[:2] == ("self", "speechSequence"),
        f"Unexpected speech.speechWithoutPauses.SpeechWithoutPauses.speakWithoutPauses{_signature(swp_fn)}",
    )
    should_spell_fn = tree.node("speech.shortcutKeys", "shouldUseSpellingFunctionality")
    result.require(
        _parameters(should_spell_fn) == set(),
        f"Unexpected speech.shortcutKeys.shouldUseSpellingFunctionality{_signature(should_spell_fn)}",
    )
    result.require(
        _references_identifier(tree.node("speech.sayAll", "_SayAllHandler"), "speechWithoutPausesInstance"),
        "Missing speech.sayAll._SayAllHandler.speechWithoutPausesInstance",
    )
    if tree.tree("speechDictHandler.types") is not None:
        result.require(
            tree.has("speechDictHandler.types", "DictionaryType.VOICE"),
            "Missing speechDictHandler.types.DictionaryType.VOICE",
        )
    has_filter_ext = tree.has("speech.extensions", "filter_speechSequence")
    has_pre_speech_queued = tree.has("speech.extensions", "pre_speechQueued")
    speech_speak_node = tree.node("speech.speech", "speak")
    if has_filter_ext:
        result.require(
            _references_identifier(speech_speak_node, "filter_speechSequence"),
            "speech.speech.speak does not apply filter_speechSequence",
        )
    manager_speak_fn = tree.node("speech.manager", "SpeechManager.speak")
    result.require(
        _positional_names(manager_speak_fn)[:3] == ("self", "speechSequence", "priority"),
        f"Unexpected speech.manager.SpeechManager.speak{_signature(manager_speak_fn)}",
    )
    if has_pre_speech_queued:
        result.require(
            _references_identifier(manager_speak_fn, "pre_speechQueued")
            or _references_identifier(speech_speak_node, "pre_speechQueued"),
            "pre_speechQueued exists but is not notified by SpeechManager.speak or speech.speech.speak",
        )
    result.require(
        _references_identifier(speech_speak_node, "_manager"),
        "speech.speech.speak does not wire through speech.speech._manager",
    )
    has_modern_dict_get_def = tree.has("speechDictHandler.definitions", "getDictionaryDefinition")
    has_modern_dict_defs = tree.has("speechDictHandler.definitions", "_speechDictDefinitions")
    has_legacy_dicts = tree.has("speechDictHandler", "dictionaries")
    result.require(
        has_modern_dict_get_def or has_modern_dict_defs or has_legacy_dicts,
        "Missing voice dictionary storage (speechDictHandler.definitions or speechDictHandler.dictionaries)",
    )
    if tree.tree("speechDictHandler.definitions") is not None:
        result.require(
            tree.has("speechDictHandler.definitions", "loadVoiceDict"),
            "Missing speechDictHandler.definitions.loadVoiceDict",
        )
    load_voice_dict_fn = tree.node("speechDictHandler.definitions", "loadVoiceDict") or tree.node(
        "speechDictHandler", "loadVoiceDict"
    )
    result.require(
        _positional_names(load_voice_dict_fn)[:1] == ("synth",),
        f"Unexpected speechDictHandler.loadVoiceDict{_signature(load_voice_dict_fn)}",
    )
    speech_dict_def = tree.node("speechDictHandler.types", "SpeechDictDefinition") or tree.node(
        "speechDictHandler.definitions", "SpeechDictDefinition"
    )
    if speech_dict_def is not None:
        for attr in ("dictionary", "path", "source"):
            result.require(
                _references_identifier(speech_dict_def, attr),
                f"Missing SpeechDictDefinition.{attr}",
            )
    speech_dict_cls = tree.node("speechDictHandler.types", "SpeechDict") or tree.node("speechDictHandler", "SpeechDict")
    result.require(
        _references_identifier(speech_dict_cls, "fileName"),
        "Missing SpeechDict.fileName",
    )
    result.require(
        tree.has("gui.speechDict", "VoiceDictionaryDialog"),
        "Missing gui.speechDict.VoiceDictionaryDialog",
    )
    spelling_fn = tree.node("speech.speech", "getSpellingSpeech")
    result.require(
        {"text", "locale", "useCharacterDescriptions"} <= _parameters(spelling_fn)
        and _positional_names(spelling_fn)[:2] == ("text", "locale"),
        f"Unexpected speech.speech.getSpellingSpeech{_signature(spelling_fn)}",
    )
    single_char_fn = tree.node("speech.speech", "getSingleCharDescription")
    result.require(
        _positional_names(single_char_fn)[:2] == ("text", "locale"),
        f"Unexpected speech.speech.getSingleCharDescription{_signature(single_char_fn)}",
    )
    speak_fn = tree.node("speech.speech", "speak")
    result.require(
        {"speechSequence", "symbolLevel"} <= _parameters(speak_fn)
        and _positional_names(speak_fn)[:1] == ("speechSequence",),
        f"Unexpected speech.speech.speak{_signature(speak_fn)}",
    )
    process_text_fn = tree.node("speech.speech", "processText")
    result.require(
        {"locale", "text"} <= _parameters(process_text_fn)
        and _positional_names(process_text_fn)[:2] == ("locale", "text"),
        f"Unexpected speech.speech.processText{_signature(process_text_fn)}",
    )
    if tree.tree("speech.languageHandling") is not None:
        _require_symbols(
            result,
            tree,
            [
                ("speech.languageHandling", "shouldMakeLangChangeCommand"),
                ("speech.languageHandling", "shouldSwitchVoice"),
                ("speech.languageHandling", "getSpeechSequenceWithLangs"),
                ("speech.manager", "shouldSwitchVoice"),
                ("synthDriverHandler", "SynthDriver.languageIsSupported"),
            ],
        )
        for lh_fn_name in ("shouldMakeLangChangeCommand", "shouldSwitchVoice"):
            lh_fn = tree.node("speech.languageHandling", lh_fn_name)
            result.require(
                _parameters(lh_fn) == set(),
                f"Unexpected speech.languageHandling.{lh_fn_name}{_signature(lh_fn)}",
            )
        lang_mode = "languageHandling+manager"
    else:
        lang_mode = "speech.speak config flags"
    dict_modes: list[str] = []
    if has_modern_dict_get_def:
        dict_modes.append("getDictionaryDefinition")
    if has_modern_dict_defs:
        dict_modes.append("_speechDictDefinitions")
    if has_legacy_dicts:
        dict_modes.append("dictionaries")
    dict_mode = "+".join(dict_modes)
    filter_mode = "filter_speechSequence" if has_filter_ext else "speak() fallback"
    queued_mode = "pre_speechQueued" if has_pre_speech_queued else "SpeechManager.speak fallback"
    suppress_mode = "present" if has_suppress_norm else "absent (2024.1-2024.2)"
    result.details.append(
        f"langSwitching={lang_mode}; speechFilter={filter_mode}; speechQueued={queued_mode}; voiceDictStorage={dict_mode}; "
        f"suppressUnicodeNormalization={suppress_mode}; getSpellingSpeech{_signature(spelling_fn)}"
    )
    return result


def _general_categories(tree: SourceTree) -> list[CategoryResult]:
    settings_category = _category(
        "Settings category",
        tree,
        [
            ("gui.settingsDialogs", item)
            for item in (
                "SettingsPanel",
                "SettingsPanel.makeSettings",
                "SettingsPanel.onPanelActivated",
                "SettingsPanel.onPanelDeactivated",
                "SettingsPanel.onSave",
                "SettingsPanel.onDiscard",
                "SettingsPanel._sendLayoutUpdatedEvent",
                "MultiCategorySettingsDialog",
                "AutoSettingsMixin",
                "AutoSettingsMixin.getSettings",
                "AutoSettingsMixin.updateDriverSettings",
                "AutoSettingsMixin._getSettingControlHelpId",
                "AutoSettingsMixin._getSettingMaker",
                "AutoSettingsMixin._updateValueForControl",
                "AutoSettingsMixin.onDiscard",
                "AutoSettingsMixin.refreshGui",
                "SpeechSettingsPanel",
                "VoiceSettingsPanel",
                "VoiceSettingsPanel.makeSettings",
                "NVDASettingsDialog",
                "NVDASettingsDialog.categoryClasses",
            )
        ]
        + [
            ("gui.contextHelp", "ContextHelpMixin.bindHelpEvent"),
            ("gui.dpiScalingHelper", "DpiScalingHelperMixinWithoutInit.scaleSize"),
        ]
        + [("gui.guiHelper", item) for item in ("BoxSizerHelper", "LabeledControlHelper", "BORDER_FOR_DIALOGS")]
        + [("gui.nvdaControls", item) for item in ("SelectOnFocusSpinCtrl", "EnhancedInputSlider")],
    )
    auto_settings_cls = tree.node("gui.settingsDialogs", "AutoSettingsMixin")
    for attr in ("sizerDict", "settingsSizer", "_currentSettingsRef", "lastControl"):
        settings_category.require(
            _references_identifier(auto_settings_cls, attr),
            f"AutoSettingsMixin no longer references {attr}",
        )
    settings_category.require(
        _references_identifier(tree.node("gui.settingsDialogs", "VoiceSettingsPanel"), "driver"),
        "VoiceSettingsPanel no longer references driver",
    )
    get_maker_fn = tree.node("gui.settingsDialogs", "AutoSettingsMixin._getSettingMaker")
    settings_category.require(
        _positional_names(get_maker_fn)[:2] == ("self", "setting"),
        f"Unexpected AutoSettingsMixin._getSettingMaker{_signature(get_maker_fn)}",
    )
    update_val_fn = tree.node("gui.settingsDialogs", "AutoSettingsMixin._updateValueForControl")
    settings_category.require(
        _positional_names(update_val_fn)[:3] == ("self", "setting", "settingsStorage"),
        f"Unexpected AutoSettingsMixin._updateValueForControl{_signature(update_val_fn)}",
    )
    settings_category.require(
        _references_identifier(tree.node("gui.settingsDialogs", "MultiCategorySettingsDialog"), "catIdToInstanceMap"),
        "MultiCategorySettingsDialog no longer references catIdToInstanceMap",
    )
    settings_category.require(
        _references_identifier(tree.node("gui.settingsDialogs", "SpeechSettingsPanel"), "voicePanel"),
        "SpeechSettingsPanel no longer references voicePanel",
    )
    vsp_make_settings = tree.node("gui.settingsDialogs", "VoiceSettingsPanel.makeSettings")
    for ctrl_attr in (
        "capPitchChangeEdit",
        "sayCapForCapsCheckBox",
        "beepForCapsCheckBox",
        "useSpellingFunctionalityCheckBox",
    ):
        settings_category.require(
            _references_identifier(vsp_make_settings, ctrl_attr),
            f"VoiceSettingsPanel.makeSettings no longer defines self.{ctrl_attr}",
        )
    voice_manager_category = _category(
        "Voice Manager",
        tree,
        [
            ("gui.nvdaControls", "DPIScaledDialog"),
            ("gui.nvdaControls", "DPIScaledDialog.__init__"),
            ("languageHandler", "normalizeLanguage"),
            ("languageHandler", "getLanguageDescription"),
            ("languageHandler", "getLanguage"),
            ("languageHandler", "installedTranslation"),
            ("synthDriverHandler", "getSynth"),
            ("ui", "message"),
        ],
    )
    voice_manager_category.require(
        tree.has("gui.settingsDialogs", "SynthesizerSelectionDialog")
        or tree.has("gui.settingsDialogs", "SynthesizerDialog"),
        "Missing gui.settingsDialogs.SynthesizerSelectionDialog or SynthesizerDialog",
    )
    global_plugin_category = _category(
        "Global plugin",
        tree,
        [
            ("globalPluginHandler", "GlobalPlugin"),
            ("globalPluginHandler", "GlobalPlugin.terminate"),
            ("core", "postNvdaStartup"),
            ("core", "_hasShutdownBeenTriggered"),
            ("gui", "mainFrame"),
            ("gui", "MainFrame"),
            ("gui", "MainFrame.popupSettingsDialog"),
            ("gui", "MainFrame.prePopup"),
            ("gui", "MainFrame.postPopup"),
            ("gui", "SysTrayIcon"),
            ("gui", "blockAction"),
            ("gui.blockAction", "Context"),
            ("gui", "messageBox"),
            ("gui.message", "messageBox"),
            ("gui.message", "isModalMessageBoxActive"),
            ("gui.message", "displayDialogAsModal"),
            ("gui", "VoiceDictionaryDialog"),
        ],
    )
    global_plugin_category.require(
        _references_identifier(tree.node("gui", "MainFrame"), "sysTrayIcon")
        and _references_identifier(tree.node("gui", "SysTrayIcon"), "toolsMenu"),
        "Missing gui.MainFrame.sysTrayIcon or gui.SysTrayIcon.toolsMenu",
    )
    popup_dialog_fn = tree.node("gui", "MainFrame.popupSettingsDialog")
    global_plugin_category.require(
        _positional_names(popup_dialog_fn)[:2] == ("self", "dialog"),
        f"Unexpected gui.MainFrame.popupSettingsDialog{_signature(popup_dialog_fn)}",
    )
    block_ctx = tree.node("gui.blockAction", "Context")
    block_ctx_base = tree.node("gui.blockAction", "_Context") or block_ctx
    global_plugin_category.require(
        _references_identifier(block_ctx, "MODAL_DIALOG_OPEN")
        and _references_identifier(block_ctx_base, "blockActionIf")
        and _references_identifier(block_ctx_base, "translatedMessage"),
        "Missing gui.blockAction.Context.MODAL_DIALOG_OPEN / blockActionIf / translatedMessage",
    )
    updater_category = _category(
        "Updater",
        tree,
        [
            ("addonAPIVersion", "CURRENT"),
            ("addonAPIVersion", "getAPIVersionTupleFromString"),
            ("gui.addonGui", "installAddon"),
            ("gui.addonGui", "promptUserForRestart"),
            ("ui", "message"),
            ("addonHandler", "initTranslation"),
        ],
    )
    install_addon_fn = tree.node("gui.addonGui", "installAddon")
    updater_category.require(
        _positional_names(install_addon_fn)[:2] == ("parentWindow", "addonPath"),
        f"Unexpected gui.addonGui.installAddon{_signature(install_addon_fn)}",
    )
    restart_fn = tree.node("gui.addonGui", "promptUserForRestart")
    updater_category.require(
        _parameters(restart_fn) == set(),
        f"Unexpected gui.addonGui.promptUserForRestart{_signature(restart_fn)}",
    )
    runtime_category = _category(
        "Browser runtime and standby",
        tree,
        [
            ("addonHandler", "initTranslation"),
            ("config", "conf"),
            ("config", "ConfigManager.getConfigValidation"),
            ("config", "AggregatedSection"),
            ("globalVars", "appArgs"),
            ("globalVars", "appDir"),
            ("globalVars", "settingsRing"),
            ("logHandler", "log"),
            ("logHandler", "Logger.debugWarning"),
            ("logHandler", "Logger.io"),
            ("logHandler", "Logger.exception"),
        ],
    )
    runtime_category.require(
        _references_identifier(tree.node("config", "ConfigManager"), "profiles")
        and _references_identifier(tree.node("config", "ConfigManager"), "rootSection")
        and _references_identifier(tree.node("config", "ConfigManager"), "spec")
        and _references_identifier(tree.node("config", "AggregatedSection"), "_cache")
        and _references_identifier(tree.node("config", "AggregatedSection"), "_spec")
        and _references_identifier(tree.node("config", "AggregatedSection"), "profiles"),
        "Missing config.ConfigManager.profiles/rootSection/spec or config.AggregatedSection._cache/_spec/profiles",
    )
    runtime_category.require(
        _references_identifier(tree.node("synthSettingsRing", "SynthSettingsRing"), "settings")
        and _references_identifier(tree.node("synthSettingsRing", "SynthSetting"), "setting"),
        "Missing synthSettingsRing.SynthSettingsRing.settings or SynthSetting.setting",
    )
    app_args_text = tree.text("globalVars") + "\n" + tree.text("nvda")
    for app_arg in ("secure", "configPath"):
        runtime_category.require(
            app_arg in app_args_text,
            f"Missing globalVars.appArgs.{app_arg}",
        )
    config_spec_text = tree.text("config.configSpec")
    for cfg_key in ("autoDialectSwitching", "autoLanguageSwitching", "synthDriver"):
        runtime_category.require(
            cfg_key in config_spec_text,
            f"Missing config.configSpec key {cfg_key}",
        )
    has_unicode_norm_cfg = "unicodeNormalization" in config_spec_text
    runtime_category.details.append(
        "configSpec.unicodeNormalization=" + ("present" if has_unicode_norm_cfg else "absent (2024.1-2024.2)")
    )
    return [
        _category(
            "Synth driver",
            tree,
            [
                ("driverHandler", "Driver"),
                ("driverHandler", "Driver.check"),
                ("driverHandler", "Driver.terminate"),
            ]
            + [
                ("synthDriverHandler", item)
                for item in (
                    "SynthDriver",
                    "SynthDriver.VoiceSetting",
                    "SynthDriver.VariantSetting",
                    "SynthDriver.RateSetting",
                    "SynthDriver.RateBoostSetting",
                    "SynthDriver.PitchSetting",
                    "SynthDriver.VolumeSetting",
                    "SynthDriver._getAvailableVoices",
                    "SynthDriver._getAvailableVariants",
                    "SynthDriver._get_availableLanguages",
                    "SynthDriver._get_initialSettingsRingSetting",
                    "SynthDriver.loadSettings",
                    "SynthDriver.supportedCommands",
                    "VoiceInfo",
                    "LanguageInfo",
                    "synthIndexReached",
                    "synthDoneSpeaking",
                    "getSynth",
                    "setSynth",
                    "findAndSetNextSynth",
                    "isDebugForSynthDriver",
                )
            ]
            + [
                ("synthSettingsRing", "SynthSettingsRing"),
                ("synthSettingsRing", "SynthSettingsRing.updateSupportedSettings"),
            ]
            + [
                ("autoSettingsUtils.driverSetting", item)
                for item in ("DriverSetting", "BooleanDriverSetting", "NumericDriverSetting")
            ]
            + [
                ("autoSettingsUtils.autoSettings", "AutoSettings.isSupported"),
                ("autoSettingsUtils.autoSettings", "AutoSettings.getConfigSpec"),
                ("autoSettingsUtils.autoSettings", "AutoSettings._getConfigSpecForSettings"),
                ("autoSettingsUtils.autoSettings", "AutoSettings.initSettings"),
                ("autoSettingsUtils.autoSettings", "AutoSettings.loadSettings"),
                ("autoSettingsUtils.autoSettings", "AutoSettings.saveSettings"),
                ("autoSettingsUtils.autoSettings", "AutoSettings._unregisterConfigSaveAction"),
                ("autoSettingsUtils.utils", "StringParameterInfo"),
            ]
            + [
                ("speech.commands", item)
                for item in (
                    "SpeechCommand",
                    "SynthParamCommand",
                    "BreakCommand",
                    "CharacterModeCommand",
                    "EndUtteranceCommand",
                    "IndexCommand",
                    "LangChangeCommand",
                    "PhonemeCommand",
                    "PitchCommand",
                    "RateCommand",
                    "VolumeCommand",
                    "BaseProsodyCommand",
                    "BaseProsodyCommand.__init__",
                    "BaseProsodyCommand.offset",
                    "BaseProsodyCommand.multiplier",
                )
            ],
        ),
        global_plugin_category,
        _speech_hooks_category(tree),
        settings_category,
        voice_manager_category,
        updater_category,
        runtime_category,
    ]


def _audio_category(tree: SourceTree) -> CategoryResult:
    result = CategoryResult("Audio output")
    nvwave = tree.tree("nvwave")
    result.require(nvwave is not None, "Missing nvwave module")
    exports = [name for name in ("WavePlayer", "WinmmWavePlayer", "WasapiWavePlayer") if tree.has("nvwave", name)]
    players = [name for name in exports if isinstance(tree.node("nvwave", name), ast.ClassDef)]
    result.require("WavePlayer" in exports, "nvwave does not export WavePlayer")
    result.require(bool(players), "No concrete supported WavePlayer class found")
    checked_init = False
    first_init: ast.AST | None = None
    for player in players:
        for method in ("feed", "sync", "idle", "stop", "pause", "close"):
            result.require(tree.has("nvwave", f"{player}.{method}"), f"Missing nvwave.{player}.{method}")
        feed_node = tree.node("nvwave", f"{player}.feed")
        result.require(
            _positional_names(feed_node)[:2] == ("self", "data") and "onDone" in _parameters(feed_node),
            f"nvwave.{player}.feed{_signature(feed_node)} lacks (self, data, ..., onDone) signature",
        )
        init = tree.node("nvwave", f"{player}.__init__")
        if init is not None:
            checked_init = True
            if first_init is None:
                first_init = init
            params = _parameters(init)
            for param in ("channels", "samplesPerSec", "bitsPerSample", "outputDevice", "wantDucking", "purpose"):
                result.require(param in params, f"{player}.__init__ lacks {param}")
    result.require(checked_init, "No concrete WavePlayer defines __init__ with required parameters")
    result.require(
        _references_identifier(tree.node("nvwave", "AudioPurpose"), "SPEECH"),
        "Missing nvwave.AudioPurpose.SPEECH",
    )
    result.require(
        all(tree.has("nvwave", f"{player}.DEFAULT_DEVICE_KEY") for player in players),
        "Missing DEFAULT_DEVICE_KEY on concrete nvwave WavePlayer class",
    )
    has_trim_api = any(tree.has("nvwave", f"{player}.startTrimmingLeadingSilence") for player in players)
    set_volume_players = [player for player in players if tree.has("nvwave", f"{player}.setVolume")]
    result.require(tree.has("nvwave", "isInError"), "Missing nvwave.isInError")
    result.details.append(f"exports={', '.join(exports) or '<none>'}; concrete={', '.join(players) or '<none>'}")
    result.details.append(
        f"constructor={_signature(first_init)}; startTrimmingLeadingSilence={'present' if has_trim_api else 'absent'}; "
        f"setVolume={', '.join(set_volume_players) or '<none>'}"
    )
    result.details.append(
        "error API=isInError; legacy audioDeviceError="
        + ("present" if tree.has("nvwave", "audioDeviceError") else "absent")
    )
    config_text = tree.text("config.configSpec")
    sections = []
    current_section = ""
    for line in config_text.splitlines():
        section_match = re.match(r"^\[([^][]+)\]$", line.strip())
        if section_match:
            current_section = section_match.group(1)
        elif re.match(r"^\s*outputDevice\s*=", line) and current_section in {"audio", "speech"}:
            sections.append(current_section)
    # Newer configSpec files build sections as Python dictionaries rather than INI text.
    if not sections and re.search(r"(?m)^\s*outputDevice\s*=", config_text):
        sections.append("audio" if '"audio"' in config_text or "'audio'" in config_text else "speech")
    result.require(bool(sections), "Could not locate outputDevice in configSpec")
    result.details.append(f"outputDevice section={','.join(sections) or '<unknown>'}")
    return result


def _high_risk_category(tree: SourceTree) -> CategoryResult:
    result = CategoryResult("High-risk signatures")
    set_synth = tree.node("synthDriverHandler", "setSynth")
    result.require(set_synth is not None, "Missing synthDriverHandler.setSynth")
    params = _parameters(set_synth)
    result.require(bool(params & {"name", "synthName"}), "setSynth has no recognized synth-name parameter")
    result.require("isFallback" in params, "setSynth lacks isFallback")
    unknown = params - {"name", "synthName", "isFallback", "_leftToTry"}
    result.require(not unknown, f"setSynth has unreviewed parameters: {sorted(unknown)}")
    internal_set_synth = tree.node("synthDriverHandler", "_setSynth")
    if internal_set_synth is not None:
        sub_params = _parameters(internal_set_synth)
        result.require(bool(sub_params & {"name", "synthName"}), "_setSynth has no recognized synth-name parameter")
        unknown_sub = sub_params - {"name", "synthName", "_leftToTry"}
        result.require(not unknown_sub, f"_setSynth has unreviewed parameters: {sorted(unknown_sub)}")
    find_next_synth = tree.node("synthDriverHandler", "findAndSetNextSynth")
    result.require(find_next_synth is not None, "Missing synthDriverHandler.findAndSetNextSynth")
    find_next_params = _parameters(find_next_synth)
    result.require(
        "currentSynthName" in find_next_params and not (find_next_params - {"currentSynthName", "_leftToTry"}),
        f"Unexpected synthDriverHandler.findAndSetNextSynth{_signature(find_next_synth)}",
    )
    driver_terminate = tree.node("driverHandler", "Driver.terminate")
    result.require(driver_terminate is not None, "Missing driverHandler.Driver.terminate")
    result.require(
        _parameters(driver_terminate) == {"self"},
        f"Unexpected driverHandler.Driver.terminate{_signature(driver_terminate)}",
    )
    auto_load = tree.node("autoSettingsUtils.autoSettings", "AutoSettings.loadSettings")
    result.require(auto_load is not None, "Missing AutoSettings.loadSettings")
    result.require(
        _parameters(auto_load) == {"self", "onlyChanged"},
        f"Unexpected AutoSettings.loadSettings{_signature(auto_load)}",
    )
    refresh = tree.node("gui.settingsDialogs", "AutoSettingsMixin.refreshGui")
    result.require(refresh is not None, "Missing AutoSettingsMixin.refreshGui")
    result.require(_parameters(refresh) == {"self"}, f"Unexpected AutoSettingsMixin.refreshGui{_signature(refresh)}")
    has_modern_msg = tree.has("gui.message", "MessageDialog")
    if has_modern_msg:
        for symbol in ("DialogType", "DefaultButton", "ReturnCode", "Button"):
            result.require(tree.has("gui.message", symbol), f"Missing gui.message.{symbol}")
        result.require(
            _references_identifier(tree.node("gui.message", "Button"), "defaultFocus"),
            "Missing gui.message.Button.defaultFocus",
        )
        for member in ("WARNING", "ERROR", "STANDARD"):
            result.require(
                _references_identifier(tree.node("gui.message", "DialogType"), member),
                f"Missing gui.message.DialogType.{member}",
            )
        for enum_name in ("DefaultButton", "ReturnCode"):
            enum_node = tree.node("gui.message", enum_name)
            for member in ("OK", "CANCEL", "YES", "NO"):
                result.require(
                    _references_identifier(enum_node, member),
                    f"Missing gui.message.{enum_name}.{member}",
                )
        msg_init = tree.node("gui.message", "MessageDialog.__init__")
        result.require(
            {"self", "parent", "message", "title", "dialogType", "buttons"} <= _parameters(msg_init),
            f"Unexpected gui.message.MessageDialog.__init__{_signature(msg_init)}",
        )
        has_wx_call_on_main = tree.has("gui.message", "wxCallOnMain") or tree.has("gui.guiHelper", "wxCallOnMain")
        result.require(has_wx_call_on_main, "Missing wxCallOnMain alongside gui.message.MessageDialog")
    has_appx = tree.has("config", "isAppX")
    result.details.extend(
        (
            f"setSynth{_signature(set_synth)}",
            f"AutoSettingsMixin.refreshGui{_signature(refresh)}",
            f"messageApi={'MessageDialog' if has_modern_msg else 'legacy messageBox'}; isAppX={'present' if has_appx else 'absent'}",
        )
    )
    return result


def _addon_guard_category() -> CategoryResult:
    result = CategoryResult("Add-on compatibility guards")
    driver_path = ADDON_ROOT / "synthDrivers" / "googleTtsForNvda" / "__init__.py"
    language_utils_path = ADDON_ROOT / "synthDrivers" / "googleTtsForNvda" / "language_utils.py"
    plugin_path = ADDON_ROOT / "globalPlugins" / "googleTtsForNvda" / "__init__.py"
    settings_path = ADDON_ROOT / "globalPlugins" / "googleTtsForNvda" / "settings.py"
    ui_utils_path = ADDON_ROOT / "globalPlugins" / "googleTtsForNvda" / "uiUtils.py"
    voice_manager_path = ADDON_ROOT / "globalPlugins" / "googleTtsForNvda" / "voiceManager.py"
    modules = {
        path: ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for path in (driver_path, language_utils_path, plugin_path, settings_path, ui_utils_path, voice_manager_path)
    }
    wave_player_resolver = _qualified_member(modules[driver_path], "_wave_player_class")
    result.require(
        wave_player_resolver is not None
        and _references_identifier(wave_player_resolver, "nvwave")
        and _references_identifier(wave_player_resolver, "WavePlayer"),
        "synthDrivers.__init__._wave_player_class must dynamically resolve nvwave.WavePlayer for NVDA 2024.1-2024.4",
    )
    result.require(
        not _references_identifier(modules[voice_manager_path], "list_usable_installed_packages")
        and _references_identifier(modules[voice_manager_path], "physically_installed_packages")
        and _references_identifier(modules[voice_manager_path], "usable_installed_packages"),
        "voiceManager.py must refresh installed packages via voice_store.physically_installed_packages/usable_installed_packages",
    )
    unicode_norm_fn = _qualified_member(modules[plugin_path], "_nvda_unicode_normalization_enabled")
    result.require(
        unicode_norm_fn is not None and _references_identifier(unicode_norm_fn, "unicodeNormalization"),
        "globalPlugins._nvda_unicode_normalization_enabled must safely probe unicodeNormalization for NVDA 2024.1-2024.2",
    )
    has_guarded_suppress_import = any(
        isinstance(node, ast.Try) and _references_identifier(node, "SuppressUnicodeNormalizationCommand")
        for node in modules[plugin_path].body
    )
    result.require(
        has_guarded_suppress_import,
        "globalPlugins.__init__ must guard SuppressUnicodeNormalizationCommand import for NVDA 2024.1-2024.2",
    )
    current_output_device = _qualified_member(modules[driver_path], "SynthDriver._current_output_device")
    result.require(
        _has_literal_string_sequence(current_output_device, ("audio", "speech")),
        "SynthDriver._current_output_device does not probe audio then speech",
    )
    audio_device_error = _qualified_member(modules[driver_path], "SynthDriver._audio_device_error")
    result.require(
        _has_literal_string_sequence(audio_device_error, ("isInError", "audioDeviceError")),
        "SynthDriver._audio_device_error does not prefer isInError with a guarded legacy fallback",
    )
    feed_silence = _qualified_member(modules[driver_path], "SynthDriver._feed_silence")
    result.require(
        _references_identifier(feed_silence, "startTrimmingLeadingSilence"),
        "SynthDriver._feed_silence must disable WASAPI leading-silence trimming via startTrimmingLeadingSilence(False)",
    )
    language_token_signal = _qualified_member(modules[driver_path], "SynthDriver._language_token_signal")
    result.require(
        _calls_name(language_token_signal, "language_script_signal")
        or _calls_name(language_token_signal, "_language_token_signal")
        or _calls_name(language_token_signal, "language_token_signal"),
        "SynthDriver._language_token_signal does not call the pure language_profiles fallback",
    )
    result.require(
        _qualified_member(modules[language_utils_path], "call_compat") is not None
        and _references_identifier(modules[driver_path], "_call_compat")
        and _references_identifier(modules[plugin_path], "_call_compat"),
        "Missing call_compat/_call_compat helper in language_utils, driver, or global plugin",
    )
    shared_msg_box = _qualified_member(modules[language_utils_path], "show_message_box")
    popup_guard = _qualified_member(modules[language_utils_path], "_main_frame_popup_guard")
    ui_msg_box = _qualified_member(modules[ui_utils_path], "show_message_box")
    has_popup_guard = (
        _references_identifier(shared_msg_box, "prePopup") and _references_identifier(shared_msg_box, "postPopup")
    ) or (
        _calls_name(shared_msg_box, "_main_frame_popup_guard")
        and _references_identifier(popup_guard, "prePopup")
        and _references_identifier(popup_guard, "postPopup")
    )
    show_legacy_fn = _find_nested_def(shared_msg_box, "_show_legacy")
    result.require(
        show_legacy_fn is not None and _calls_name(show_legacy_fn, "_main_frame_popup_guard"),
        "language_utils.show_message_box._show_legacy must wrap legacy gui.messageBox with _main_frame_popup_guard",
    )
    result.require(
        _references_identifier(shared_msg_box, "IsMainThread")
        and _references_identifier(shared_msg_box, "wxCallOnMain")
        and has_popup_guard
        and (
            (_references_identifier(ui_msg_box, "IsMainThread") and _references_identifier(ui_msg_box, "wxCallOnMain"))
            or _calls_name(ui_msg_box, "_shared_show_message_box")
            or _calls_name(ui_msg_box, "show_message_box")
        ),
        "show_message_box must check wx.IsMainThread, wrap MessageDialog with prePopup/postPopup, and marshal via wxCallOnMain",
    )
    is_appx_fn = _qualified_member(modules[ui_utils_path], "is_windows_store_nvda")
    result.require(
        _calls_name(is_appx_fn, "getattr")
        and _references_identifier(is_appx_fn, "isAppX")
        and not _has_attribute_access(is_appx_fn, "isAppX"),
        "uiUtils.is_windows_store_nvda must probe config.isAppX with getattr() rather than direct attribute access",
    )
    open_synth_dialog_fn = _qualified_member(modules[ui_utils_path], "open_synthesizer_dialog")
    result.require(
        _references_identifier(open_synth_dialog_fn, "SynthesizerSelectionDialog")
        and _references_identifier(open_synth_dialog_fn, "SynthesizerDialog"),
        "uiUtils.open_synthesizer_dialog must support both SynthesizerSelectionDialog and SynthesizerDialog",
    )
    driver_msg_box = _qualified_member(modules[driver_path], "_show_message_box")
    result.require(
        _calls_name(driver_msg_box, "show_message_box"),
        "synthDrivers._show_message_box must delegate to uiUtils/language_utils.show_message_box",
    )
    load_settings_fn = _qualified_member(modules[driver_path], "SynthDriver.loadSettings")
    result.require(
        _calls_name(load_settings_fn, "_reload_voice_dict") and _calls_name(load_settings_fn, "super"),
        "SynthDriver.loadSettings must call super().loadSettings() and _reload_voice_dict()",
    )
    terminate_fn = _qualified_member(modules[driver_path], "SynthDriver.terminate")
    result.require(
        _calls_name(terminate_fn, "super") and _references_identifier(terminate_fn, "terminate"),
        "SynthDriver.terminate must invoke super().terminate() for NVDA 2027.1+ and pre_configSave cleanup",
    )
    reg_queued_fn = _qualified_member(modules[driver_path], "SynthDriver._register_speech_queued_hook")
    unreg_queued_fn = _qualified_member(modules[driver_path], "SynthDriver._unregister_speech_queued_hook")
    result.require(
        reg_queued_fn is not None
        and unreg_queued_fn is not None
        and _references_identifier(reg_queued_fn, "pre_speechQueued")
        and _references_identifier(reg_queued_fn, "_manager")
        and _calls_name(terminate_fn, "_unregister_speech_queued_hook"),
        "SynthDriver must guard pre_speechQueued with SpeechManager._manager.speak fallback (NVDA 2024.1-2024.4) and unregister in terminate()",
    )
    speech_filter_ext_fn = _qualified_member(modules[plugin_path], "_speech_filter_extension")
    reg_speech_filter_fn = _qualified_member(modules[plugin_path], "_register_auto_language_speech_filter")
    resolve_dict_fn = _qualified_member(modules[plugin_path], "_resolve_nvda_voice_speech_dict")
    result.require(
        speech_filter_ext_fn is not None
        and _references_identifier(speech_filter_ext_fn, "filter_speechSequence")
        and _calls_name(reg_speech_filter_fn, "_speech_filter_extension"),
        "globalPlugins._register_auto_language_speech_filter must guard missing speech.extensions.filter_speechSequence (NVDA 2024.1)",
    )
    result.require(
        _references_identifier(resolve_dict_fn, "getDictionaryDefinition")
        and _references_identifier(resolve_dict_fn, "_speechDictDefinitions")
        and _references_identifier(resolve_dict_fn, "dictionaries"),
        "globalPlugins._resolve_nvda_voice_speech_dict must support getDictionaryDefinition, _speechDictDefinitions, and dictionaries",
    )
    for secure_fn_name in ("_open_voice_manager", "_open_google_tts_settings"):
        secure_fn = _qualified_member(modules[plugin_path], secure_fn_name)
        result.require(
            _references_identifier(secure_fn, "secure") or _calls_name(secure_fn, "is_secure_mode"),
            f"globalPlugins.{secure_fn_name} must block opening dialogs in secure mode",
        )
    patch_auto_fn = _qualified_member(modules[plugin_path], "_patch_auto_language_voice_dictionary")
    wrapped_speak_fn = _find_nested_def(patch_auto_fn, "wrapped_speak_with_auto_profile")
    result.require(
        _references_identifier(wrapped_speak_fn, "_autoLanguageSpeechFilterRegistered")
        and _calls_name(wrapped_speak_fn, "_filter_auto_language_speech_sequence"),
        "globalPlugins.wrapped_speak_with_auto_profile must apply _filter_auto_language_speech_sequence fallback when filter_speechSequence is unavailable",
    )
    iter_spelling_fn = _find_nested_def(patch_auto_fn, "_iter_spelling_or_char_desc_with_auto_profile")
    end_utterance_helper = _qualified_member(modules[plugin_path], "_is_end_utterance_command")
    result.require(
        _references_identifier(iter_spelling_fn, "EndUtteranceCommand")
        or (
            _calls_name(iter_spelling_fn, "_is_end_utterance_command")
            and _references_identifier(end_utterance_helper, "EndUtteranceCommand")
        ),
        "globalPlugins._iter_spelling_or_char_desc_with_auto_profile must keep EndUtteranceCommand at the end of sequence",
    )
    is_voice_dict_fn = _qualified_member(modules[plugin_path], "_is_voice_dictionary_dialog")
    result.require(
        _references_identifier(is_voice_dict_fn, "speechDict")
        and _references_identifier(is_voice_dict_fn, "VoiceDictionaryDialog"),
        "globalPlugins._is_voice_dictionary_dialog must recognize gui.speechDict.VoiceDictionaryDialog",
    )
    iter_chunks_fn = _qualified_member(modules[driver_path], "SynthDriver._iter_speech_chunks")
    result.require(
        _references_identifier(iter_chunks_fn, "GoogleTtsProfileLangCommand")
        and _references_identifier(modules[plugin_path], "GoogleTtsProfileLangCommand"),
        "globalPlugins and SynthDriver._iter_speech_chunks must support GoogleTtsProfileLangCommand",
    )
    result.require(
        _qualified_member(modules[language_utils_path], "ensure_nvda_logger_methods") is not None
        and _qualified_member(modules[language_utils_path], "is_debug_for_synth_driver") is not None,
        "Missing NVDA logging helpers ensure_nvda_logger_methods / is_debug_for_synth_driver in language_utils",
    )
    speech_proc_path = ADDON_ROOT / "synthDrivers" / "googleTtsForNvda" / "speech_processing.py"
    watcher_path = ADDON_ROOT / "synthDrivers" / "googleTtsForNvda" / "watcher.py"
    for shared_log_path in (speech_proc_path, watcher_path):
        shared_tree = ast.parse(shared_log_path.read_text(encoding="utf-8-sig"), filename=str(shared_log_path))
        result.require(
            _calls_name(shared_tree, "get_nvda_logger") and not _calls_name(shared_tree, "getLogger"),
            f"{shared_log_path.name} must use get_nvda_logger() so NVDA does not filter its logs as external",
        )
    bad_exc_calls: list[str] = []
    for py_path in ADDON_ROOT.rglob("*.py"):
        if "websocketClientRepo" in py_path.parts:
            continue
        py_tree = ast.parse(py_path.read_text(encoding="utf-8-sig"), filename=str(py_path))
        for node in ast.walk(py_tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "exception"
                and len(node.args) > 1
            ):
                bad_exc_calls.append(f"{py_path.name}:{node.lineno}")
    result.require(
        not bad_exc_calls,
        "log.exception() must not pass positional formatting args unsupported by NVDA Logger.exception: "
        + ", ".join(bad_exc_calls),
    )
    entry_points = {
        driver_path: (
            "SynthDriver.__init__",
            "SynthDriver.check",
            "SynthDriver.getConfigSpec",
            "SynthDriver._get_initialSettingsRingSetting",
            "SynthDriver.isSupported",
            "SynthDriver._getAvailableVoices",
            "SynthDriver._getAvailableVariants",
            "SynthDriver._get_availableLanguages",
            "SynthDriver._get_availableNotices",
            "SynthDriver._get_availablePausemodes",
            "SynthDriver.terminate",
            "SynthDriver.speak",
            "SynthDriver.cancel",
            "SynthDriver.pause",
            "SynthDriver.loadSettings",
            "SynthDriver.languageIsSupported",
            "SynthDriver._on_speech_queued",
        ),
        plugin_path: (
            "_set_synth_with_google_tts_voice_prompt",
            "_internal_set_synth_with_google_tts_voice_prompt",
            "_VoiceDictionarySynthProxy.isSupported",
            "_patch_read_only_text_setting._get_setting_maker",
            "_patch_read_only_text_setting._update_value_for_control",
            "_patch_read_only_text_setting._on_discard",
            "_patch_read_only_text_setting._refresh_gui",
            "_patch_read_only_text_setting._voice_make_settings",
            "_patch_voice_dictionary_dialog.popup_settings_dialog",
            "_patch_google_tts_voice_dictionary_loading.load_voice_dictionary_for_google_tts_variant",
            "_filter_auto_language_speech_sequence",
            "_patch_auto_language_voice_dictionary.make_speak_with_auto_profile.wrapped_speak_with_auto_profile",
            "_patch_auto_language_voice_dictionary.speak_with_auto_profile",
            "_patch_auto_language_voice_dictionary.make_speak_without_pauses_with_auto_profile.wrapped_speak_without_pauses_with_auto_profile",
            "_patch_auto_language_voice_dictionary.process_text_with_auto_voice_dictionary",
            "_patch_auto_language_voice_dictionary.get_spelling_speech_with_auto_profile",
            "_patch_auto_language_voice_dictionary.get_single_char_description_with_auto_profile",
            "_patch_auto_language_voice_dictionary.should_use_spelling_functionality_with_auto_profile",
            "_patch_auto_language_voice_dictionary.should_make_lang_change_command_with_auto_profile",
            "_patch_auto_language_voice_dictionary._make_should_switch_voice_wrapper.should_switch_voice_with_auto_profile",
            "GlobalPlugin.__init__",
            "GlobalPlugin._on_post_nvda_startup",
            "GlobalPlugin.terminate",
            "GlobalPlugin.on_open_voice_manager",
            "GlobalPlugin.script_openVoiceManager",
            "GlobalPlugin.script_openSettings",
        ),
        settings_path: (
            "GoogleTtsSettingsPanel.makeSettings",
            "GoogleTtsSettingsPanel.postInit",
            "GoogleTtsSettingsPanel.onPanelActivated",
            "GoogleTtsSettingsPanel.onDiscard",
            "GoogleTtsSettingsPanel.onSave",
            "GoogleTtsSettingsPanel._refresh_update_controls",
            "GoogleTtsSettingsPanel.on_runtime_choice_changed",
            "GoogleTtsSettingsPanel.on_keep_browser_runtime_ready_changed",
            "GoogleTtsSettingsPanel.on_check_for_updates",
            "GoogleTtsSettingsPanel.on_donate",
            "GoogleTtsSettingsPanel.on_auto_update_check_changed",
            "GoogleTtsSettingsPanel._on_destroy",
            "GoogleTtsSettingsPanel.on_auto_language_detection_changed",
            "GoogleTtsSettingsPanel.on_auto_language_profile_changed",
            "GoogleTtsSettingsPanel.on_auto_language_profile_enabled_changed",
        ),
    }
    checked = 0
    for path, qualifiedNames in entry_points.items():
        module = modules[path]
        displayPath = path.relative_to(REPO_ROOT)
        for qualifiedName in qualifiedNames:
            node = _qualified_member(module, qualifiedName)
            result.require(node is not None, f"Missing add-on NVDA entry point {displayPath}:{qualifiedName}")
            if node is None:
                continue
            result.require(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)),
                f"Add-on NVDA entry point {displayPath}:{qualifiedName} is not a function definition",
            )
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            checked += 1
            result.require(
                node.args.vararg is not None and node.args.kwarg is not None,
                f"{displayPath}:{qualifiedName}{_signature(node)} must preserve *args and **kwargs",
            )
    nestedEntryPoints = (
        (
            driver_path,
            "SynthDriver._schedule_ui_callback",
            "_on_post_startup",
        ),
        (
            driver_path,
            "SynthDriver._register_speech_queued_hook",
            "wrapped_manager_speak",
        ),
        (
            plugin_path,
            "_patch_read_only_text_setting",
            "_make_control",
        ),
        (
            plugin_path,
            "_patch_auto_language_voice_dictionary",
            "initialize_say_all_with_auto_profile",
        ),
    )
    for path, parentName, nestedName in nestedEntryPoints:
        module = modules[path]
        displayPath = path.relative_to(REPO_ROOT)
        node = _find_nested_def(_qualified_member(module, parentName), nestedName)
        result.require(node is not None, f"Missing add-on NVDA entry point {displayPath}:{parentName}.{nestedName}")
        if node is not None:
            checked += 1
            result.require(
                node.args.vararg is not None and node.args.kwarg is not None,
                f"{displayPath}:{parentName}.{nestedName}{_signature(node)} must preserve *args and **kwargs",
            )
    speechFilterNode = _qualified_member(modules[plugin_path], "_filter_auto_language_speech_sequence")
    result.require(
        _first_positional_name(speechFilterNode) != "self",
        "_filter_auto_language_speech_sequence must not name its first parameter 'self' (NVDA HandlerRegistrar constraint)",
    )
    postStartupNode = _find_nested_def(
        _qualified_member(modules[driver_path], "SynthDriver._schedule_ui_callback"),
        "_on_post_startup",
    )
    result.require(
        postStartupNode is not None and _first_positional_name(postStartupNode) != "self",
        "SynthDriver._schedule_ui_callback._on_post_startup must not name its first parameter 'self' (NVDA HandlerRegistrar constraint)",
    )
    result.details.append(f"extensible add-on entry points checked={checked}")
    return result


def discover_trees(paths: list[Path]) -> list[Path]:
    found: set[Path] = set()
    for path in paths:
        path = path.resolve()
        if (path / "source" / "synthDriverHandler.py").is_file():
            found.add(path)
        elif path.is_dir():
            for marker in path.glob("*/source/synthDriverHandler.py"):
                found.add(marker.parent.parent)
    return sorted(found, key=lambda item: item.name.casefold())


def check_source_tree(
    tree: SourceTree,
    *,
    addon_guards: CategoryResult | None = None,
) -> tuple[list[CategoryResult], int]:
    results = _general_categories(tree)
    results.insert(1, _audio_category(tree))
    results.append(_high_risk_category(tree))
    results.append(addon_guards if addon_guards is not None else _addon_guard_category())
    if tree.parse_errors:
        results.append(CategoryResult("Source syntax", errors=list(tree.parse_errors)))
    errors = sum(len(result.errors) for result in results)
    return results, errors


def check_tree(root: Path, *, addon_guards: CategoryResult | None = None) -> tuple[list[CategoryResult], int]:
    return check_source_tree(SourceTree(root), addon_guards=addon_guards)


def _print_check_results(label: str, location: str, results: list[CategoryResult]) -> None:
    print(f"\n{label}: {location}")
    for result in results:
        print(f"  [{'PASS' if not result.errors else 'FAIL'}] {result.name}")
        for detail in result.details:
            print(f"         {detail}")
        for error in result.errors:
            print(f"         ERROR: {error}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        default=DEFAULT_NVDA_ROOTS,
        help="NVDA checkout or directory containing checkouts",
    )
    parser.add_argument(
        "--git-repo",
        type=Path,
        default=None,
        help="Optional NVDA git repository to check revisions from via --git-refs",
    )
    parser.add_argument(
        "--git-refs",
        nargs="+",
        default=(),
        help="Git revisions (tags, branches, commits) inside --git-repo to validate",
    )
    args = parser.parse_args()
    addon_guards = _addon_guard_category()
    total_errors = 0
    checked_count = 0
    if args.git_refs:
        git_repo = (args.git_repo or (REPO_ROOT.parent / "nvda")).resolve()
        if not (git_repo / ".git").exists():
            print(f"NVDA git repository not found: {git_repo}", file=sys.stderr)
            return 2
        for ref in args.git_refs:
            tree = GitSourceTree(git_repo, ref)
            results, errors = check_source_tree(tree, addon_guards=addon_guards)
            total_errors += errors
            checked_count += 1
            _print_check_results(f"{git_repo.name}@{ref}", str(git_repo), results)
    else:
        trees = discover_trees(args.paths)
        if not trees:
            print("No NVDA source trees found.", file=sys.stderr)
            return 2
        for root in trees:
            results, errors = check_tree(root, addon_guards=addon_guards)
            total_errors += errors
            checked_count += 1
            _print_check_results(root.name, str(root), results)
    print(f"\nChecked {checked_count} NVDA tree(s); {total_errors} error(s).")
    return 1 if total_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
