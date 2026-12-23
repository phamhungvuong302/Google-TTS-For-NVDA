# Standalone Regression Tests

Google TTS For NVDA includes a standalone regression test suite across **20 test modules** that runs **without importing or installing NVDA**: isolated modules load via `test_support.py`, NVDA/wx integration hooks run under shims in `test_nvda_integration_shims.py`, and `bridgeHarness.js` executes under Node.js `node:vm` in `test_bridge_harness.py`. For the full production module and symbol code map covered by these suites, see [AGENTS.md](../AGENTS.md).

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
| `test_bridge_concurrency.py` | 36 | 6 | Connection lock fallback & connect-abort epoch fencing, in-flight catalog refresh/recycle, runtime-busy locking (including preload vs speak isolation and `_begin_operation` concurrency), `allowReconnect=False` cold-start/recycle bypass, lock-free CDP connect/request/dispatcher error & cancel wakeups, sample-rate validation, and idle reconnect retries. |
| `test_bridge_harness.py` | 25 | 1 | Node.js `vm` runtime tests for `bridgeHarness.js`: engine discovery, binding checks, `utteranceId`, session-scoped stop & control-sequence/owner fencing, sync/trailing error guards, zero-delay scheduling, WASM timepoint extraction under WSOLA/Unicode/`emitMarks`/word fallback, WSOLA tempo & anti-aliased post-pitch, `DataView` worklet decoding & post-stop `empty` suppression, on-demand install coalescing, and audio drain. |
| `test_bridge_helpers.py` | 61 | 19 | Browser discovery & fallback order, Edge WebView2 checks, hidden `--no-proxy-server` startup & priority elevation, page-target matching, profile-lock fallback & cancellation (including pre-server abort and `skipRuntimes` propagation), bounded stderr capture/sanitization, safe path joining, local HTTP headers & Windows socket reuse, transient/recycle classification, memory counters, CDP error formatting, and config spec caching. |
| `test_build_i18n.py` | 40 | 2 | End-to-end POT extraction, PO creation/merge/rollback (including `#~` obsolete purge & pre-seed rollback), MO compilation, manifest sync, interactive CLI menu flow, and Markdown/HTML documentation build pipelines. |
| `test_build_i18n_helpers.py` | 246 | 26 | Strict PO parsing/escaping (UTF-8 byte & contiguous `\x` hex escapes, NUL rejection, plural `msgstr[0]`/`Plural-Forms` & `nplurals=1`/Slavic validation, duplicate/trailing `Content-Type` checks, bare-keyword & comment rejection, shadowed `msgctxt`), header merge canonicalization, fuzzy completeness & obsolete checks, stray-`%`/format-spec/numeric-flag/brace/math & full-document HTML security/unbalanced-comment checks (including Python 3.11–3.14 split-chunk handling), manifest `[section]`/quote parsing, `languageSort.json` validation, Markdown↔HTML conversion (hard line breaks, nested emphasis, blockquote `<br>`, indented fences in lists, nested `<blockquote>` in `<li>`, unsafe URL sanitization), RTL rendering, and CLI/interactive recovery. |
| `test_dependency_isolation.py` | 11 | 1 | Vendored `websocket-client` isolation, `http_no_proxy` bypass, package-relative imports, pure-module zero-NVDA-import guard, global-plugin `speech`/`sayAll` guards, and CLD2/browser/WASM asset anchoring. |
| `test_generate_voices_json_helpers.py` | 29 | 8 | Version sorting, bundled engine discovery, `voices.json` selection & version alignment, textproto comment stripping, HTTPS redirect guards, `dependentVoiceId` resolution, and CLI argument parsing. |
| `test_language_profiles.py` | 70 | 4 | BCP 47 & NVDA locale mapping, display names & `languageSort.json` sorting, dialect redirects/aliases (including regional Spanish→`es-us`, deterministic root fallback & `preferredLanguage` tie-breaking), NFC normalization (preserving `U+037E`/`U+0387`), CLDR currencies/units, numbers, single-char/spelling routing, clause boundaries, script ranges, URLs/domains, Latin exemplars, Han disambiguation, and emoji runs. |
| `test_make_update_manifest.py` | 10 | 4 | `manifest.ini` single-line & triple-quoted parsing, version sort keys, highest-version/`updateBuild` discovery, localized release notes extraction, validation guards, and atomic manifest output. |
| `test_nvda_integration_shims.py` | 49 | 1 | End-to-end `synthDrivers` & `globalPlugins` hooks under NVDA/wx shims: voice `.dic` loading/caching, auto-language speech/SayAll/spelling hooks (including NVDA 2024.1 fallback & `unicodeNormalization` `"default"` resolution), `setSynth`/`_setSynth` prompts & foreign/opaque wrapper reload safety, `SynthSettingsRing` & `loadSettings` parity across profile switches, queued-speech background prefetch across NVDA 2024.1–2027 hooks (COM-safe `_isCancelled`, `EndUtteranceCommand` param replay, live-cache dedup, epoch fencing), pause-gate blocking, modal/settings/Voice Manager/updater UI teardown & sync guards, plugin-reload standby refresh, fatal fallback, WavePlayer recovery & `_sync_player` callback flushing, pause-mode & `BreakCommand` integration, multi-sentence batching, `SayAll` indexing, and slow-consumer drain. |
| `test_performance.py` | 20 | 6 | Multi-segment batch limits, lead-buffer byte budget, pause-mode & rate-scaled timing constants, adaptive JS packet sizing constants, multilingual segmentation / 24 kHz PCM shortener throughput benchmarks, and regex backtracking guards. |
| `test_segmentation_fuzz.py` | 11 | 2 | Property-based fuzzing across synthetic Unicode corpora (CJK, Thai, Arabic, Devanagari, emoji sequences, combining marks) verifying full coverage, length bounds, and indexed segment invariants. |
| `test_speech_processing.py` | 74 | 10 | Unit tests for `PcmSilenceShortener` (rate-scaled timings, noise floor, EOF glitch suppression, Mode 1 lead capping, punctuation-guided WASM-timepoint targeting & `±5ms` window jitter boundaries, boundary reset/fallback), `PcmLeadBuffer`, byte-offset interpolation, pause-punctuation context helpers, multilingual latency segmentation (`segmentation_corpus.json`), and group/segment cache keys. |
| `test_standby_concurrency.py` | 28 | 6 | Standby generation fencing, early-refresh exception cleanup & watcher restart, thread-start failure & keep-ready toggle-off cleanup, cancellation, bridge claim/release/terminate lifecycle, unhealthy-bridge replacement, and lock-free catalog refresh & watcher shutdown. |
| `test_support.py` | — | — | Shared module loaders (`ensure_test_driver_package`, `load_module_from_path`, `load_driver_module`, `load_fresh_driver_module`), concurrency & thread helpers (`is_lock_free_from_other_thread`, `SyncThread`, `FailingThread`), fakes (`FakeCdpClient`, `FakeEngine`, `FakeProcessManager`, `FakeHttpResponse`, `FakeConf`), builders (`make_fake_bridge`, `make_test_voice_package`, `write_test_engine`), i18n/CLI fixtures (`temporary_doc_tree`, `temporary_po_file`, `temporary_manifest_file`, `interactive_options_for`, `patched_i18n_cli`, `captured_prints`), and PCM helpers (`pcm_bytes`, `pcm_samples`). |
| `test_synth_driver_helpers.py` | 18 | 4 | Pure rate-factor interpolation helpers (break/tail scaling) and language-word regex matching. |
| `test_unicode_data.py` | 42 | 11 | UCD/CLDR parsing, `likelySubtags` & parent-locale resolution, range merging, script aliases, no-space & grapheme-extend ranges, UCD category lookups, combining/currency/emoji/unit/Latin-exemplar extraction, normalization table generation, and `voices.json` engine version gating. |
| `test_updater_security.py` | 89 | 16 | SHA-256 verification, HTTPS-only & redirect-downgrade blocking, `abort_response()` socket shutdown, `minimumNVDAVersion` compatibility checks, path traversal/reparse-point/TOCTOU/`_remove_tree_no_follow`/reserved-name guards, `MAX_UPDATE_PACKAGE_BYTES` size bounds, manifest & locale-fallback release notes parsing, and version/build comparison. |
| `test_voice_package_lifecycle.py` | 31 | 7 | Voice package download & HTTPS redirect guards, SHA-256 verification cache, copy/remove lifecycle, script-subtag & schema validation, and bundled `lemonbalm` support/dependencies. |
| `test_watcher.py` | 19 | 5 | Directory watcher start/stop/rapid-restart lifecycle, callbacks, handle cleanup on Win32 failure, error recovery, and live filesystem integration. |
| **Total** | **920** | **140** | **20 test modules** |

---

## NVDA Static API Contract Checks (`check_nvda_api_contracts.py`)

Verify static AST contracts against local NVDA source checkouts or directly against NVDA git revisions (auto-discovers sibling `../NVDA source code` and `../nvda` trees when omitted):

```powershell
python tests\check_nvda_api_contracts.py
python tests\check_nvda_api_contracts.py "C:\path\to\NVDA source code"
python tests\check_nvda_api_contracts.py --git-repo "C:\path\to\nvda" --git-refs release-2024.1 release-2024.4.2 release-2025.3.3 release-2026.3.3 HEAD
```

The checker inspects NVDA source trees (reporting any `SyntaxError` explicitly instead of skipping) without importing NVDA across **10 categories**:
1. **Synth driver**: `Driver`, `SynthDriver` settings/methods (`_get_initialSettingsRingSetting`, `loadSettings`, `supportedCommands`), `VoiceInfo`, `LanguageInfo`, `synthIndexReached`, `synthDoneSpeaking`, `getSynth`, `setSynth`, `findAndSetNextSynth`, `isDebugForSynthDriver`, `SynthSettingsRing.updateSupportedSettings`, `DriverSetting` / `AutoSettings` / `StringParameterInfo`, and `speech.commands` (`SynthParamCommand`, `BaseProsodyCommand`).
2. **Audio output**: concrete `nvwave` player classes (`WavePlayer` / `WinmmWavePlayer` / `WasapiWavePlayer`) constructor & playback methods (`startTrimmingLeadingSilence`, `DEFAULT_DEVICE_KEY`, `AudioPurpose.SPEECH`), `isInError` vs legacy `audioDeviceError`, and `outputDevice` config section (`audio` vs `speech`).
3. **Global plugin**: `GlobalPlugin`, `core.postNvdaStartup`, `core._hasShutdownBeenTriggered`, `gui.mainFrame` (`popupSettingsDialog` signature, `prePopup`, `postPopup`, `sysTrayIcon.toolsMenu`), `gui.blockAction` (`_Context`, `Context.MODAL_DIALOG_OPEN`), `gui.message.displayDialogAsModal`, and `gui.VoiceDictionaryDialog`.
4. **Speech hooks and language profiles**: `speech.extensions` (`speechCanceled`, `filter_speechSequence` wiring or NVDA 2024.1 `speak()` fallback, `pre_speechQueued` or `SpeechManager.speak` fallback), `speech.speech` (`speak`, `processText`, `getSpellingSpeech`, `getSingleCharDescription`, `_manager` wiring), `speech.commands` (`BaseCallbackCommand`, `ConfigProfileTriggerCommand`, `_CancellableSpeechCommand.isCancelled`/`_isCancelled`, `SynthParamCommand.isDefault`, `SuppressUnicodeNormalizationCommand`), `speech.priorities` (`SpeechPriority`/`Spri` `0, 1, 2`), `speech.sayAll`, `speech.shortcutKeys.shouldUseSpellingFunctionality`, `speechDictHandler` (`loadVoiceDict`, `getDictionaryDefinition`, `_speechDictDefinitions`, `dictionaries`), and language switching (`speech.languageHandling` + `speech.manager.shouldSwitchVoice` + `SynthDriver.languageIsSupported` vs `speech.speak` config flags).
5. **Settings category**: `SettingsPanel`, `MultiCategorySettingsDialog`, `AutoSettingsMixin` (`_getSettingMaker` and `_updateValueForControl` signatures), `VoiceSettingsPanel.makeSettings` (and its capital/spelling control attributes), `NVDASettingsDialog.categoryClasses`, `guiHelper`, `SelectOnFocusSpinCtrl`, and `EnhancedInputSlider`.
6. **Voice Manager**: `DPIScaledDialog`, `languageHandler` (`normalizeLanguage`, `getLanguageDescription`, `getLanguage`), `synthDriverHandler.getSynth`, `ui.message`, and `SynthesizerSelectionDialog` / `SynthesizerDialog`.
7. **Updater**: `addonAPIVersion` (`CURRENT`, `getAPIVersionTupleFromString`), `gui.addonGui` (`installAddon`, `promptUserForRestart`), `ui.message`, and `addonHandler.initTranslation`.
8. **Browser runtime and standby**: `addonHandler.initTranslation`, `config` (`conf`, `ConfigManager.getConfigValidation`, `profiles`, `rootSection`, `AggregatedSection._cache`), `globalVars` (`appArgs`, `appDir`, `settingsRing`), and `logHandler` (`log`, `Logger.debugWarning`, `Logger.io`, `Logger.exception`).
9. **High-risk signatures**: `synthDriverHandler.setSynth` / `_setSynth` / `findAndSetNextSynth`, `driverHandler.Driver.terminate(self)`, `AutoSettings.loadSettings(self, onlyChanged)`, `AutoSettingsMixin.refreshGui(self)`, `gui.message` (`MessageDialog`, `DialogType`, `DefaultButton`, `ReturnCode`, `displayDialogAsModal`, `isModalMessageBoxActive`, `wxCallOnMain`) vs legacy `messageBox`, and `config.isAppX`.
10. **Add-on compatibility guards**: AST verification of **62** extensible `*args, **kwargs` entry points across `synthDrivers/__init__.py`, `globalPlugins/__init__.py`, and `settings.py` (including `_on_speech_queued` and `wrapped_manager_speak`), `HandlerRegistrar` constraints, compatibility/logging/message-box/dynamic `WavePlayer`/guarded `SuppressUnicodeNormalizationCommand`/installed-package helper usage (see [AGENTS.md](../AGENTS.md)), `log.exception()` single-arg guard, secure-mode / `isAppX` / spelling-tail / `pre_speechQueued` guards, and `SynthDriver` lifecycle & audio-output fallback delegation.

---

## Interactive Manual Release Checklist

Before tagging a release, complete the live NVDA + Chromium verification procedures in [`NVDA_CHROMIUM_MANUAL_CHECKLIST.md`](NVDA_CHROMIUM_MANUAL_CHECKLIST.md).
