from __future__ import annotations

import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

try:
    import addonHandler

    addonHandler.initTranslation()
except Exception:

    def _(message: str) -> str:
        return message


BASE_DIR = Path(__file__).resolve().parent
ENGINE_VERSION = "20261110.1"
ENGINE_ROOT = BASE_DIR / "WasmTtsEngine"
ENGINE_DIR = ENGINE_ROOT / ENGINE_VERSION
CATALOG_PATH = ENGINE_DIR / "voices.json"
REQUIRED_ENGINE_FILES = (
    "bindings_main.js",
    "bindings_main.wasm",
    "manifest.json",
    "offscreen_compiled.js",
    "streaming_worklet_processor.js",
    "voices.json",
    "background_compiled.js",
    "offscreen.html",
    "wasm_tts_manifest_v3.json",
    "_metadata/verified_contents.json",
    "EIGEN_LICENSE",
    "LICENSE",
    "VOICE_CATALOG_NOTICE.txt",
)
# The bundled engine either omits required runtime classes (locomel) or ships EdgeTPU-only
# primary models (darwinnrio) whose redundant packages would fall back to smaller CPU variants.
UNSUPPORTED_ENGINE_PACKAGE_ID_PARTS = ("locomel", "darwinnrio")
_INVALID_PACKAGE_ID_CHARS_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_WINDOWS_RESERVED_PACKAGE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)


def _is_valid_package_id(packageId: str) -> bool:
    if (
        not packageId
        or packageId in (".", "..")
        or packageId.startswith(".")
        or packageId.endswith(".")
        or ".." in packageId
        or _INVALID_PACKAGE_ID_CHARS_RE.search(packageId)
    ):
        return False
    return packageId.split(".", 1)[0].upper() not in _WINDOWS_RESERVED_PACKAGE_NAMES


class EngineLibraryError(RuntimeError):
    def __init__(
        self,
        kind: str,
        *,
        supportedVersion: str = ENGINE_VERSION,
        foundVersions: tuple[str, ...] = (),
        missingFiles: tuple[str, ...] = (),
        technicalDetail: str = "",
    ) -> None:
        super().__init__(technicalDetail or kind)
        self.kind = kind
        self.supportedVersion = supportedVersion
        self.foundVersions = foundVersions
        self.missingFiles = missingFiles
        self.technicalDetail = technicalDetail or kind


@dataclass(frozen=True)
class VoicePackage:
    id: str
    fileId: str
    url: str
    sha256Checksum: str
    compressedSize: int
    remote: bool
    speakers: tuple[dict[str, str], ...]
    dependentVoiceId: str = ""

    @property
    def fileName(self) -> str:
        return f"{self.id}.zvoice"

    @property
    def language(self) -> str:
        return package_id_to_language(self.id)


@dataclass(frozen=True)
class Speaker:
    id: str
    name: str
    language: str
    packageId: str
    speaker: str
    gender: str


def package_id_to_language(packageId: str) -> str:
    match = re.match(r"^([a-z]{2,3})(?:-([a-z]{4}))?-([a-z]{2})(?:-|$)", packageId, re.I)
    if not match:
        return packageId
    lang, script, region = match.group(1).lower(), match.group(2), match.group(3).upper()
    if script:
        return f"{lang}-{script.title()}-{region}"
    return f"{lang}-{region}"


def is_package_supported_by_engine(package: VoicePackage) -> bool:
    packageId = package.id.lower()
    return not any(part in packageId for part in UNSUPPORTED_ENGINE_PACKAGE_ID_PARTS)


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def inspect_engine_library() -> None:
    if not ENGINE_ROOT.is_dir():
        raise EngineLibraryError(
            "missing",
            technicalDetail=f"WASM TTS Engine folder was not found: {ENGINE_ROOT}",
        )
    foundVersions = tuple(sorted(child.name for child in ENGINE_ROOT.iterdir() if child.is_dir()))
    if not foundVersions:
        raise EngineLibraryError(
            "missing",
            technicalDetail=f"WASM TTS Engine folder is empty: {ENGINE_ROOT}",
        )
    if not ENGINE_DIR.is_dir():
        raise EngineLibraryError(
            "unsupportedVersion",
            foundVersions=foundVersions,
            technicalDetail=(
                f"Supported WASM TTS Engine version {ENGINE_VERSION} was not found. "
                f"Found versions: {', '.join(foundVersions)}"
            ),
        )
    missingFiles = tuple(name for name in REQUIRED_ENGINE_FILES if not (ENGINE_DIR / name).is_file())
    if missingFiles:
        raise EngineLibraryError(
            "incomplete",
            foundVersions=foundVersions,
            missingFiles=missingFiles,
            technicalDetail=f"WASM TTS Engine is missing files: {', '.join(missingFiles)}",
        )
    try:
        manifest = json.loads((ENGINE_DIR / "manifest.json").read_text(encoding="utf-8"))
        manifestVersion = str(manifest.get("version") or "").strip() if isinstance(manifest, dict) else ""
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EngineLibraryError(
            "incomplete",
            foundVersions=foundVersions,
            technicalDetail=f"WASM TTS Engine manifest could not be read: {exc}",
        ) from exc
    if manifestVersion != ENGINE_VERSION:
        raise EngineLibraryError(
            "unsupportedVersion",
            foundVersions=(manifestVersion or "unknown",),
            technicalDetail=(
                f"WASM TTS Engine manifest version {manifestVersion or 'unknown'} "
                f"does not match supported version {ENGINE_VERSION}."
            ),
        )


def _raise_invalid_catalog(
    path: Path | None,
    engineDetail: str,
    valueDetail: str,
    *,
    cause: Exception | None = None,
) -> NoReturn:
    if path is None:
        raise EngineLibraryError("invalidCatalog", technicalDetail=engineDetail) from cause
    if cause is not None:
        raise ValueError(valueDetail) from cause
    raise ValueError(valueDetail)


class VoiceCatalog:
    def __init__(self, packages: list[VoicePackage]) -> None:
        self.packages = sorted(packages, key=lambda pkg: (pkg.language.lower(), pkg.id.lower()))
        self._packageById = {package.id: package for package in self.packages}
        self.speakers = self._build_speakers()
        self._speakerById = {speaker.id: speaker for speaker in self.speakers}

    @classmethod
    def load(cls, path: Path | None = None) -> VoiceCatalog:
        catalogPath = path or CATALOG_PATH
        if path is None:
            inspect_engine_library()
        try:
            raw = json.loads(catalogPath.read_text(encoding="utf-8"))
        except OSError as exc:
            if path is None:
                raise EngineLibraryError(
                    "invalidCatalog",
                    technicalDetail=f"WASM TTS Engine voice catalog could not be opened: {exc}",
                ) from exc
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if path is None:
                raise EngineLibraryError(
                    "invalidCatalog",
                    technicalDetail=f"WASM TTS Engine voice catalog could not be read: {exc}",
                ) from exc
            raise
        if not isinstance(raw, list):
            _raise_invalid_catalog(
                path,
                "WASM TTS Engine voice catalog JSON must be a list.",
                "Voice catalog JSON must be a list.",
            )
        packages: list[VoicePackage] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            packageId = _safe_str(item.get("id")).strip()
            if not _is_valid_package_id(packageId):
                _raise_invalid_catalog(
                    path,
                    f"WASM TTS Engine voice catalog contains an invalid package id: {packageId!r}",
                    f"Invalid voice package id in catalog: {packageId!r}",
                )
            rawCompressedSize = item.get("compressedSize")
            try:
                if isinstance(rawCompressedSize, bool):
                    raise ValueError("Boolean compressedSize is invalid.")
                compressedSize = 0 if rawCompressedSize is None else int(rawCompressedSize)
            except (TypeError, ValueError) as exc:
                _raise_invalid_catalog(
                    path,
                    f"WASM TTS Engine voice catalog contains an invalid compressedSize: {rawCompressedSize!r}",
                    f"Invalid compressedSize in voice catalog: {rawCompressedSize!r}",
                    cause=exc,
                )
            if compressedSize < 0:
                _raise_invalid_catalog(
                    path,
                    f"WASM TTS Engine voice catalog contains a negative compressedSize: {rawCompressedSize!r}",
                    f"Negative compressedSize in voice catalog: {rawCompressedSize!r}",
                )
            speakers = item.get("speakers")
            if not isinstance(speakers, list):
                speakers = []
            packages.append(
                VoicePackage(
                    id=packageId,
                    fileId=_safe_str(item.get("fileId")),
                    url=_safe_str(item.get("url")),
                    sha256Checksum=_safe_str(item.get("sha256Checksum")),
                    compressedSize=compressedSize,
                    remote=bool(item.get("remote", True)),
                    speakers=tuple(s for s in speakers if isinstance(s, dict)),
                    dependentVoiceId=_safe_str(item.get("dependentVoiceId")),
                ),
            )
        return cls(packages)

    def _build_speakers(self) -> list[Speaker]:
        speakers: list[Speaker] = []
        seen: set[str] = set()
        for package in self.packages:
            for rawSpeaker in package.speakers:
                speakerCode = _safe_str(rawSpeaker.get("speaker"))
                rawName = _safe_str(rawSpeaker.get("name"))
                name = rawName if rawName.strip() else (speakerCode or package.id)
                gender = _safe_str(rawSpeaker.get("gender"))
                speakerKey = speakerCode or name
                if not package.id or not speakerKey:
                    continue
                speakerId = f"{package.id}:{speakerKey}"
                if speakerId in seen:
                    continue
                seen.add(speakerId)
                speakers.append(
                    Speaker(
                        id=speakerId,
                        name=name,
                        language=package.language,
                        packageId=package.id,
                        speaker=speakerCode,
                        gender=gender,
                    ),
                )
        return speakers

    def package_for_voice(self, voiceId: str) -> VoicePackage:
        speaker = self._speakerById[voiceId]
        return self._packageById[speaker.packageId]

    def speaker_for_voice(self, voiceId: str) -> Speaker:
        return self._speakerById[voiceId]

    def package_by_id(self, packageId: str) -> VoicePackage:
        return self._packageById[packageId]

    def language_for_voice(self, voiceId: str) -> str:
        return self._speakerById[voiceId].language

    def to_runtime_json(self) -> str:
        runtimePackages: list[dict[str, Any]] = []
        for package in self.packages:
            runtimePackages.append(
                {
                    "id": package.id,
                    "fileId": package.fileId,
                    "url": f"/{package.fileName}",
                    "sha256Checksum": package.sha256Checksum,
                    "compressedSize": package.compressedSize,
                    "speakers": list(package.speakers),
                    "remote": False,
                },
            )
            if package.dependentVoiceId:
                runtimePackages[-1]["dependentVoiceId"] = package.dependentVoiceId
        return json.dumps(runtimePackages, ensure_ascii=False)

    def voices_by_language(self) -> OrderedDict[str, list[Speaker]]:
        grouped: OrderedDict[str, list[Speaker]] = OrderedDict()
        for speaker in self.speakers:
            grouped.setdefault(speaker.language, []).append(speaker)
        return grouped


def engine_library_error_message(error: EngineLibraryError) -> str:
    """Build a user-facing error message for an EngineLibraryError.

    Shared by the synth driver and the global plugin so both produce
    identical wording without duplicating the translation strings.
    """
    if error.kind == "unsupportedVersion":
        found = ", ".join(error.foundVersions) if error.foundVersions else _("another version")
        return _(
            "Google TTS For NVDA could not be loaded because the WASM TTS Engine version is not supported.\n\n"
            "This add-on supports WASM TTS Engine version {supported}, but found: {found}.\n\n"
            "Install a Google TTS For NVDA package that includes the supported WASM TTS Engine."
        ).format(supported=error.supportedVersion, found=found)
    if error.kind == "missing":
        return _(
            "Google TTS For NVDA could not be loaded because the WASM TTS Engine library is missing.\n\n"
            "Reinstall Google TTS For NVDA with the included WASM TTS Engine library."
        )
    if error.kind == "incomplete":
        return _(
            "Google TTS For NVDA could not be loaded because the WASM TTS Engine library is incomplete.\n\n"
            "Reinstall Google TTS For NVDA with the complete WASM TTS Engine library."
        )
    return _(
        "Google TTS For NVDA could not be loaded because the WASM TTS Engine voice catalog could not be read.\n\n"
        "Reinstall Google TTS For NVDA with a supported WASM TTS Engine library."
    )
