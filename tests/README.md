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
| `test_bridge_concurrency.py` | 34 | 6 | Connection lock fallback & connect-abort epoch fencing, in-flight catalog refresh/recycle, runtime-busy locking (including preload), lock-free CDP connect/request/dispatcher error & cancel wakeups, sample-rate validation, and idle reconnect retries. |
| `test_bridge_harness.py` | 22 | 1 | Node.js `vm` runtime tests for `bridgeHarness.js`: engine discovery, binding checks, `utteranceId` & control-sequence fencing, sync/trailing error guards, zero-delay scheduling, WASM timepoint extraction under WSOLA/Unicode/`emitMarks`/word fallback, WSOLA tempo & anti-aliased post-pitch, on-demand install coalescing, and audio drain. |
| `test_bridge_helpers.py` | 76 | 25 | Browser discovery & fallback order, Edge WebView2 checks, hidden `--no-proxy-server` startup & priority elevation, page-target matching, profile-lock fallback & cancellation, bounded stderr capture/sanitization, safe path joining, local HTTP headers & Windows socket reuse, transient/recycle classification, memory counters, CDP error formatting, and config spec caching. |
| `test_build_i18n.py` | 40 | 2 | End-to-end POT extraction, PO creation/merge/rollback, MO compilation, manifest sync, interactive CLI menu flow, and Markdown/HTML documentation build pipelines. |
| `test_build_i18n_helpers.py` | 232 | 26 | Strict PO parsing/escaping/syntax fallback, header merge canonicalization, fuzzy/obsolete entries, format/HTML/brace/math checks, `languageSort.json` validation, Markdown↔HTML conversion, RTL rendering, and CLI/interactive recovery. |
| `test_dependency_isolation.py` | 11 | 1 | Vendored `websocket-client` isolation, `http_no_proxy` bypass, package-relative imports, pure-module zero-NVDA-import guard, global-plugin `speech`/`sayAll` guards, and CLD2/browser/WASM asset anchoring. |
| `test_generate_voices_json_helpers.py` | 29 | 8 | Version sorting, bundled engine discovery, `voices.json` selection & version alignment, textproto comment stripping, HTTPS redirect guards, `dependentVoiceId` resolution, and CLI argument parsing. |
| `test_language_profiles.py` | 67 | 4 | BCP 47 & NVDA locale mapping, display names & `languageSort.json` sorting, dialect redirects/aliases, NFC normalization (preserving `U+037E`/`U+0387`), CLDR currencies/units, numbers, single-char/spelling routing, clause boundaries, script ranges, URLs/domains, Latin exemplars, Han disambiguation, and emoji runs. |
| `test_make_update_manifest.py` | 10 | 4 | `manifest.ini` single-line & triple-quoted parsing, version sort keys, highest-version/`updateBuild` discovery, localized release notes extraction, validation guards, and atomic manifest output. |
| `test_nvda_integration_shims.py` | 38 | 1 | End-to-end `synthDrivers` & `globalPlugins` hooks under NVDA/wx shims: voice `.dic` loading/caching (NVDA 2025.3+ & legacy APIs), auto-language speech/SayAll/spelling hooks (including NVDA 2024.1 `speak()` fallback), `terminate()` cleanup, UI/settings/Voice Manager/updater guards, logging/config compat, fatal fallback, driver pause-mode integration (`BreakCommand` padding & `BreakCommand(0)`, Mode 1/2 lead/punctuation/timepoint & `noiseFloor`-aware SeaNet cache parity), multi-sentence batching, `SayAll` `IndexCommand` progression, sample-offset `onDone` index sync, slow-consumer drain, and player serialization. |
| `test_performance.py` | 19 | 6 | Multi-segment batch limits, lead-buffer byte budget, pause-mode & rate-scaled timing constants, adaptive JS packet sizing constants, and multilingual segmentation / 24 kHz PCM shortener throughput benchmarks. |
| `test_segmentation_fuzz.py` | 11 | 2 | Property-based fuzzing across synthetic Unicode corpora (CJK, Thai, Arabic, Devanagari, emoji sequences, URLs, decimals, combining marks) verifying full coverage, length bounds, and indexed segment invariants. |
| `test_speech_processing.py` | 70 | 10 | Unit tests for `PcmSilenceShortener` (rate-scaled timings, gain-scaled noise floor, EOF glitch suppression, Mode 1 lead capping, punctuation-guided WASM-timepoint targeting with stop-closure preservation/chunk invariance/boundary reset/fallback, hidden-boundary seam trimming, hold caps), `PcmLeadBuffer`, byte-offset interpolation, Unicode pause-punctuation helpers, multilingual latency segmentation (`segmentation_corpus.json`, grapheme/ZWJ/Kana guards, no-space scripts, sentence terminators, abbreviations/URLs/domains), and group/segment cache keys. |
| `test_standby_concurrency.py` | 23 | 6 | Standby generation fencing, cancellation, bridge claim/release/terminate lifecycle, unhealthy-bridge replacement, and lock-free catalog refresh & watcher shutdown. |
| `test_support.py` | — | — | Shared module loaders (`load_module_from_path`, `load_driver_module`, `load_fresh_driver_module`), fakes (`FakeCdpClient`, `FakeEngine`, `FakeProcessManager`, `FakeHttpResponse`, `FakeConf`), builders (`make_fake_bridge`, `make_test_voice_package`, `write_test_engine`), i18n/CLI fixtures (`temporary_doc_tree`, `temporary_po_file`, `temporary_manifest_file`, `interactive_options_for`, `patched_i18n_cli`, `captured_prints`), and PCM helpers (`pcm_bytes`, `pcm_samples`). |
| `test_synth_driver_helpers.py` | 18 | 4 | Pure rate-factor interpolation helpers (break/tail scaling) and language-word regex matching. |
| `test_unicode_data.py` | 42 | 11 | UCD/CLDR parsing, `likelySubtags` & parent-locale resolution, range merging, script aliases, no-space & grapheme-extend ranges, UCD category lookups, combining/currency/emoji/unit/Latin-exemplar extraction, normalization table generation, and `voices.json` engine version gating. |
| `test_updater_security.py` | 81 | 15 | SHA-256 verification, HTTPS-only & redirect-downgrade blocking, path traversal/reparse-point/reserved-name guards, size bounds, manifest & locale-fallback release notes parsing, and version/build comparison. |
| `test_voice_package_lifecycle.py` | 29 | 7 | Voice package download & HTTPS redirect guards, SHA-256 verification cache, copy/remove lifecycle, script-subtag & schema validation, and bundled `lemonbalm` support/dependencies. |
| `test_watcher.py` | 19 | 5 | Directory watcher start/stop/rapid-restart lifecycle, callbacks, handle cleanup on Win32 failure, error recovery, and live filesystem integration. |
| **Total** | **882** | **145** | **20 test modules** |

---

## NVDA Static API Contract Checks (`check_nvda_api_contracts.py`)

Verify static AST contracts against local NVDA source checkouts (auto-discovers sibling `../NVDA source code` and `../nvda` trees when omitted):

```powershell
python tests\check_nvda_api_contracts.py
python tests\check_nvda_api_contracts.py "C:\path\to\NVDA source code"
```

The checker inspects local NVDA source trees (e.g., `nvda`, `2024.4.2`, `2025.3.3`, `2026.3.2`) without importing NVDA across **11 categories**:
1. **Synth driver**: `Driver.check`, `SynthDriver` settings/methods, `VoiceInfo`, `LanguageInfo`, `synthIndexReached`, `synthDoneSpeaking`, `getSynth`, `findAndSetNextSynth`, `isDebugForSynthDriver`, `SynthSettingsRing.updateSupportedSettings`, `DriverSetting` / `AutoSettings` (`isSupported`, `initSettings`, `saveSettings`, `_unregisterConfigSaveAction`) / `StringParameterInfo`, and `speech.commands`.
2. **Audio output**: concrete `nvwave` player classes (`WavePlayer` / `WinmmWavePlayer` / `WasapiWavePlayer`) constructor & playback methods, `isInError` vs legacy `audioDeviceError`, and `outputDevice` config section (`audio` vs `speech`).
3. **Global plugin**: `GlobalPlugin`, `core.postNvdaStartup`, `gui.mainFrame` / `blockAction` / `VoiceDictionaryDialog`.
4. **Speech hooks and language profiles**: `speech.extensions.speechCanceled` (`filter_speechSequence` or NVDA 2024.1 `speak()` fallback), `speech.speech` (`speak`, `processText`, `getSpellingSpeech`, `getSingleCharDescription`), `speech.sayAll` (`SayAllHandler`, `initialize`), `speech.shortcutKeys.shouldUseSpellingFunctionality`, `speechDictHandler.loadVoiceDict`, voice dictionary storage (`getDictionaryDefinition`, `_speechDictDefinitions`, `dictionaries`), and language switching (`speech.languageHandling` + `speech.manager.shouldSwitchVoice` + `SynthDriver.languageIsSupported` vs `speech.speak` config flags).
5. **Settings category**: `SettingsPanel`, `MultiCategorySettingsDialog`, `AutoSettingsMixin` (`_getSettingMaker`, `_updateValueForControl`, `onDiscard`), `VoiceSettingsPanel.makeSettings`, `NVDASettingsDialog.categoryClasses`, `guiHelper`, `SelectOnFocusSpinCtrl`, and `EnhancedInputSlider`.
6. **Voice Manager**: `DPIScaledDialog`, `languageHandler`, `ui.message`, and `SynthesizerSelectionDialog` / `SynthesizerDialog`.
7. **Updater**: `gui.addonGui` (`installAddon`, `promptUserForRestart`).
8. **Browser runtime and standby**: `addonHandler.initTranslation`, `config.conf`, `globalVars` (`appArgs`, `appDir`), and `logHandler` (`log`, `Logger.debugWarning`, `Logger.io`, `Logger.exception`).
9. **Shared NVDA state**: `languageHandler.getLanguage` plus cross-subsystem `addonHandler` / `config` / `logHandler` access.
10. **High-risk signatures**: `synthDriverHandler.setSynth` / `_setSynth`, `driverHandler.Driver.terminate(self)`, `AutoSettings.loadSettings(self, onlyChanged)`, `AutoSettingsMixin.refreshGui(self)`, `gui.message` (`MessageDialog`, `DialogType`, `DefaultButton`, `ReturnCode`, `isModalMessageBoxActive`, `wxCallOnMain`) vs legacy `messageBox`, and `config.isAppX`.
11. **Add-on compatibility guards**: AST verification of **56** extensible `*args, **kwargs` entry points across `synthDrivers/__init__.py`, `globalPlugins/__init__.py`, and `settings.py`, `HandlerRegistrar` signatures, compatibility/logging/message-box helper usage (see [AGENTS.md](../AGENTS.md#9-automatic-language-detection--profiles-code-map)), `log.exception()` single-arg guard, secure-mode / `isAppX` / spelling-tail guards, and `SynthDriver` lifecycle & audio-output fallback delegation.

---

## Interactive Manual Release Checklist

Before tagging a release, complete the live NVDA + Chromium verification procedures in [`NVDA_CHROMIUM_MANUAL_CHECKLIST.md`](NVDA_CHROMIUM_MANUAL_CHECKLIST.md).
