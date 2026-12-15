# Standalone Regression Tests

Google TTS For NVDA includes a standalone regression test suite across **20 test modules** that runs **without importing or installing NVDA**: isolated modules load via `test_support.py`, NVDA/wx integration hooks run under lightweight shims in `test_nvda_integration_shims.py`, and `bridgeHarness.js` executes under Node.js `node:vm` in `test_bridge_harness.py`. For the full production module and symbol code map covered by these suites, see [AGENTS.md](../AGENTS.md).

---

## Running the Tests

Run the complete test suite from the repository root:

```powershell
python -m unittest discover -s tests -v
```

Run an individual module, test class, or test method:

```powershell
python -m unittest tests.test_speech_processing -v
python -m unittest tests.test_nvda_integration_shims.RealNvdaIntegrationShimTests -v
python -m unittest tests.test_bridge_concurrency.EnsureConnectionCancellationTests.test_cancelled_connection_does_not_terminate_process_manager -v
```

---

## Test Suite Index

| Test Module | Tests | Classes | Coverage Summary |
| :--- | :---: | :---: | :--- |
| `test_audio_math.py` | 11 | 1 | Rate/pitch scaling, SeaNet/Lemonbalm rate protection & soft-knee boost, rate/pitch decoupling, non-finite/bool coercion, break/tail rate factors, and gain makeup. |
| `test_bridge_concurrency.py` | 36 | 6 | Connection lock fallback & connect-abort epoch fencing, in-flight catalog refresh/recycle, runtime-busy refcount locking (including preload vs speak isolation and `_begin_operation` concurrency), lock-free CDP connect/request/dispatcher error & cancel wakeups, sample-rate validation, and idle reconnect retries. |
| `test_bridge_harness.py` | 24 | 1 | Node.js `vm` runtime tests for `bridgeHarness.js`: engine discovery, binding checks, `utteranceId`, session-scoped stop & control-sequence/owner fencing, sync/trailing error guards, zero-delay scheduling, WASM timepoint extraction under WSOLA/Unicode/`emitMarks`/word fallback, WSOLA tempo & anti-aliased post-pitch, on-demand install coalescing, and audio drain. |
| `test_bridge_helpers.py` | 61 | 19 | Browser discovery & fallback order, Edge WebView2 checks, hidden `--no-proxy-server` startup & priority elevation, page-target matching, profile-lock fallback & cancellation (including pre-server abort and `skipRuntimes` propagation), bounded stderr capture/sanitization, safe path joining, local HTTP headers & Windows socket reuse, transient/recycle classification, memory counters, CDP error formatting, and config spec caching. |
| `test_build_i18n.py` | 40 | 2 | End-to-end POT extraction, PO creation/merge/rollback (including `#~` obsolete purge & pre-seed rollback), MO compilation, manifest sync, interactive CLI menu flow, and Markdown/HTML documentation build pipelines. |
| `test_build_i18n_helpers.py` | 244 | 26 | Strict PO parsing/escaping (including UTF-8 byte escapes, plural `msgstr[0]` gating, bare-keyword & comment rejection, charset lookup, shadowed `msgctxt`), header merge canonicalization, fuzzy/obsolete entries, stray-`%`/format-spec/HTML/brace/math checks, `languageSort.json` validation, Markdown↔HTML conversion (hard line breaks, indented fences, nested `<blockquote>` in `<li>`, unsafe URL sanitization), RTL rendering, and CLI/interactive recovery. |
| `test_dependency_isolation.py` | 11 | 1 | Vendored `websocket-client` isolation, `http_no_proxy` bypass, package-relative imports, pure-module zero-NVDA-import guard, global-plugin `speech`/`sayAll` guards, and CLD2/browser/WASM asset anchoring. |
| `test_generate_voices_json_helpers.py` | 29 | 8 | Version sorting, bundled engine discovery, `voices.json` selection & version alignment, textproto comment stripping, HTTPS redirect guards, `dependentVoiceId` resolution, and CLI argument parsing. |
| `test_language_profiles.py` | 70 | 4 | BCP 47 & NVDA locale mapping, display names & `languageSort.json` sorting, dialect redirects/aliases (including regional Spanish→`es-us` & `preferredLanguage` tie-breaking), NFC normalization (preserving `U+037E`/`U+0387`), CLDR currencies/units, numbers, single-char/spelling routing, clause boundaries, script ranges, URLs/domains, Latin exemplars, Han disambiguation, and emoji runs. |
| `test_make_update_manifest.py` | 10 | 4 | `manifest.ini` single-line & triple-quoted parsing, version sort keys, highest-version/`updateBuild` discovery, localized release notes extraction, validation guards, and atomic manifest output. |
| `test_nvda_integration_shims.py` | 44 | 1 | End-to-end `synthDrivers` & `globalPlugins` hooks under NVDA/wx shims: voice `.dic` loading/caching, auto-language speech/SayAll/spelling hooks (including NVDA 2024.1 fallback), `setSynth`/`_setSynth` prompts, `SynthSettingsRing` & `loadSettings` parity across profile switches, pause-gate blocking, modal/settings/Voice Manager/updater UI guards, plugin-reload standby refresh, fatal fallback, WavePlayer recovery & `_sync_player` callback flushing, pause-mode & `BreakCommand` integration, multi-sentence batching, `SayAll` indexing, and slow-consumer drain. |
| `test_performance.py` | 19 | 6 | Multi-segment batch limits, lead-buffer byte budget, pause-mode & rate-scaled timing constants, adaptive JS packet sizing constants, and multilingual segmentation / 24 kHz PCM shortener throughput benchmarks. |
| `test_segmentation_fuzz.py` | 11 | 2 | Property-based fuzzing across synthetic Unicode corpora (CJK, Thai, Arabic, Devanagari, emoji sequences, combining marks) verifying full coverage, length bounds, and indexed segment invariants. |
| `test_speech_processing.py` | 74 | 10 | Unit tests for `PcmSilenceShortener` (rate-scaled timings, noise floor, EOF glitch suppression, Mode 1 lead capping, punctuation-guided WASM-timepoint targeting, boundary reset/fallback), `PcmLeadBuffer`, byte-offset interpolation, pause-punctuation context helpers, multilingual latency segmentation (`segmentation_corpus.json`), and group/segment cache keys. |
| `test_standby_concurrency.py` | 26 | 6 | Standby generation fencing, early-refresh exception cleanup & watcher restart, cancellation, bridge claim/release/terminate lifecycle, unhealthy-bridge replacement, and lock-free catalog refresh & watcher shutdown. |
| `test_support.py` | — | — | Shared module loaders (`ensure_test_driver_package`, `load_module_from_path`, `load_driver_module`, `load_fresh_driver_module`), concurrency helper (`is_lock_free_from_other_thread`), fakes (`FakeCdpClient`, `FakeEngine`, `FakeProcessManager`, `FakeHttpResponse`, `FakeConf`), builders (`make_fake_bridge`, `make_test_voice_package`, `write_test_engine`), i18n/CLI fixtures (`temporary_doc_tree`, `temporary_po_file`, `temporary_manifest_file`, `interactive_options_for`, `patched_i18n_cli`, `captured_prints`), and PCM helpers (`pcm_bytes`, `pcm_samples`). |
| `test_synth_driver_helpers.py` | 18 | 4 | Pure rate-factor interpolation helpers (break/tail scaling) and language-word regex matching. |
| `test_unicode_data.py` | 42 | 11 | UCD/CLDR parsing, `likelySubtags` & parent-locale resolution, range merging, script aliases, no-space & grapheme-extend ranges, UCD category lookups, combining/currency/emoji/unit/Latin-exemplar extraction, normalization table generation, and `voices.json` engine version gating. |
| `test_updater_security.py` | 85 | 15 | SHA-256 verification, HTTPS-only & redirect-downgrade blocking, path traversal/reparse-point/TOCTOU/broken-junction `os.rmdir`/reserved-name guards, `MAX_UPDATE_PACKAGE_BYTES` size bounds, manifest & locale-fallback release notes parsing, and version/build comparison. |
| `test_voice_package_lifecycle.py` | 31 | 7 | Voice package download & HTTPS redirect guards, SHA-256 verification cache, copy/remove lifecycle, script-subtag & schema validation, and bundled `lemonbalm` support/dependencies. |
| `test_watcher.py` | 19 | 5 | Directory watcher start/stop/rapid-restart lifecycle, callbacks, handle cleanup on Win32 failure, error recovery, and live filesystem integration. |
| **Total** | **905** | **139** | **20 test modules** |

---

## NVDA Static API Contract Checks (`check_nvda_api_contracts.py`)

Verify static AST contracts against local NVDA source checkouts (auto-discovers sibling `../NVDA source code` and `../nvda` trees when omitted):

```powershell
python tests\check_nvda_api_contracts.py
python tests\check_nvda_api_contracts.py "C:\path\to\NVDA source code"
```

The checker inspects local NVDA source trees (e.g., `nvda`, `2024.4.2`, `2025.3.3`, `2026.3.2`) without importing NVDA across **10 categories**:
1. **Synth driver**: `Driver`, `SynthDriver` settings/methods (`_get_initialSettingsRingSetting`, `loadSettings`), `VoiceInfo`, `LanguageInfo`, `synthIndexReached`, `synthDoneSpeaking`, `getSynth`, `setSynth`, `findAndSetNextSynth`, `isDebugForSynthDriver`, `SynthSettingsRing.updateSupportedSettings`, `DriverSetting` / `AutoSettings` / `StringParameterInfo`, and `speech.commands` (`SynthParamCommand`, `BaseProsodyCommand`).
2. **Audio output**: concrete `nvwave` player classes (`WavePlayer` / `WinmmWavePlayer` / `WasapiWavePlayer`) constructor & playback methods (`startTrimmingLeadingSilence`, `DEFAULT_DEVICE_KEY`, `AudioPurpose.SPEECH`), `isInError` vs legacy `audioDeviceError`, and `outputDevice` config section (`audio` vs `speech`).
3. **Global plugin**: `GlobalPlugin`, `core.postNvdaStartup`, `core._hasShutdownBeenTriggered`, `gui.mainFrame` (`popupSettingsDialog`, `prePopup`, `postPopup`, `sysTrayIcon.toolsMenu`), `gui.blockAction` (`_Context`, `Context.MODAL_DIALOG_OPEN`), `gui.message.displayDialogAsModal`, and `gui.VoiceDictionaryDialog`.
4. **Speech hooks and language profiles**: `speech.extensions.speechCanceled` (`filter_speechSequence` or NVDA 2024.1 `speak()` fallback), `speech.speech` (`speak`, `processText`, `getSpellingSpeech`, `getSingleCharDescription`), `speech.sayAll` (`SayAllHandler`, `_SayAllHandler`, `initialize`), `speech.shortcutKeys.shouldUseSpellingFunctionality`, `speechDictHandler` (`loadVoiceDict`, `getDictionaryDefinition`, `_speechDictDefinitions`, `dictionaries`), and language switching (`speech.languageHandling` + `speech.manager.shouldSwitchVoice` + `SynthDriver.languageIsSupported` vs `speech.speak` config flags).
5. **Settings category**: `SettingsPanel`, `MultiCategorySettingsDialog`, `AutoSettingsMixin`, `VoiceSettingsPanel.makeSettings` (and its capital/spelling control attributes), `NVDASettingsDialog.categoryClasses`, `guiHelper`, `SelectOnFocusSpinCtrl`, and `EnhancedInputSlider`.
6. **Voice Manager**: `DPIScaledDialog`, `languageHandler` (`normalizeLanguage`, `getLanguageDescription`, `getLanguage`), `synthDriverHandler.getSynth`, `ui.message`, and `SynthesizerSelectionDialog` / `SynthesizerDialog`.
7. **Updater**: `gui.addonGui` (`installAddon`, `promptUserForRestart`), `ui.message`, and `addonHandler.initTranslation`.
8. **Browser runtime and standby**: `addonHandler.initTranslation`, `config` (`conf`, `ConfigManager.getConfigValidation`, `profiles`, `rootSection`, `AggregatedSection._cache`), `globalVars` (`appArgs`, `appDir`, `settingsRing`), and `logHandler` (`log`, `Logger.debugWarning`, `Logger.io`, `Logger.exception`).
9. **High-risk signatures**: `synthDriverHandler.setSynth` / `_setSynth` / `findAndSetNextSynth`, `driverHandler.Driver.terminate(self)`, `AutoSettings.loadSettings(self, onlyChanged)`, `AutoSettingsMixin.refreshGui(self)`, `gui.message` (`MessageDialog`, `DialogType`, `DefaultButton`, `ReturnCode`, `displayDialogAsModal`, `isModalMessageBoxActive`, `wxCallOnMain`) vs legacy `messageBox`, and `config.isAppX`.
10. **Add-on compatibility guards**: AST verification of **58** extensible `*args, **kwargs` entry points across `synthDrivers/__init__.py`, `globalPlugins/__init__.py`, and `settings.py`, `HandlerRegistrar` signatures, compatibility/logging/message-box helper usage (see [AGENTS.md](../AGENTS.md#9-automatic-language-detection--profiles-code-map)), `log.exception()` single-arg guard, secure-mode / `isAppX` / spelling-tail guards, and `SynthDriver` lifecycle & audio-output fallback delegation.

---

## Interactive Manual Release Checklist

Before tagging a release, complete the live NVDA + Chromium verification procedures in [`NVDA_CHROMIUM_MANUAL_CHECKLIST.md`](NVDA_CHROMIUM_MANUAL_CHECKLIST.md).
