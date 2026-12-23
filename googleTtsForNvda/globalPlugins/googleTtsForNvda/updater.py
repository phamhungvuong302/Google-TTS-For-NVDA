from __future__ import annotations

import contextlib
import errno
import hashlib
import http.client
import json
import os
import re
import socket
import stat
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

try:
    from synthDrivers.googleTtsForNvda.language_utils import get_nvda_logger

    log = get_nvda_logger()
except Exception:
    import logging

    logging.addLevelName(15, "DEBUGWARNING")
    log = logging.getLogger("googleTtsForNvda")
    if not hasattr(log, "debugWarning"):

        def _fallback_debug_warning(msg: Any, *args: Any, **kwargs: Any) -> Any:
            if not log.isEnabledFor(15):
                return None
            kwargs["stacklevel"] = int(kwargs.get("stacklevel", 1)) + 1
            return log.log(15, msg, *args, **kwargs)

        log.debugWarning = _fallback_debug_warning  # type: ignore[method-assign]

ADDON_ID = "googleTtsForNvda"
BUILD_INFO_FILE_NAME = "buildInfo.json"
UPDATE_CHANNEL = "stable"
UPDATE_MANIFEST_URL = "https://github.com/phamhungvuong302/Google-TTS-For-NVDA/releases/latest/download/stable.json"
MAX_UPDATE_MANIFEST_BYTES = 256 * 1024
MAX_UPDATE_PACKAGE_BYTES = 512 * 1024 * 1024
DOWNLOAD_CHUNK_SIZE = 64 * 1024


class UpdateError(Exception):
    """Raised when the stable update manifest cannot be used."""


class UpdateCancelled(UpdateError):
    """Raised when the user cancels an update download."""


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    url: str
    size: int
    sha256: str
    minimumNVDAVersion: str
    lastTestedNVDAVersion: str
    releaseNotes: str
    baseVersion: str = ""
    updateBuild: int = 0
    fileName: str = ""


@dataclass(frozen=True)
class UpdateCheckResult:
    currentVersion: str
    update: UpdateInfo
    available: bool
    manifestPath: Path
    currentUpdateBuild: int = 0


@dataclass(frozen=True)
class DownloadedUpdate:
    update: UpdateInfo
    path: Path


def _addon_manifest_path() -> Path:
    return _addon_root_path() / "manifest.ini"


def _addon_root_path() -> Path:
    return Path(__file__).resolve().parents[2]


def _build_info_path() -> Path:
    return _addon_root_path() / BUILD_INFO_FILE_NAME


def _strip_manifest_value(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] in ("'", '"'):
        quote = value[0]
        escaped = False
        chars: list[str] = []
        for idx in range(1, len(value)):
            ch = value[idx]
            if escaped:
                chars.append(ch)
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == quote:
                trailing = value[idx + 1 :].lstrip()
                if not trailing or trailing.startswith("#"):
                    return "".join(chars).strip()
                break
            chars.append(ch)
    if "#" in value:
        return value.split("#", 1)[0].strip()
    return value


def _iter_manifest_assignments(text: str) -> list[tuple[str, str]]:
    """Yield top-level key/raw-value manifest assignments while skipping triple-quoted bodies."""
    assignments: list[tuple[str, str]] = []
    tripleQuote: str | None = None
    for rawLine in text.splitlines():
        if tripleQuote is not None:
            pos = 0
            while pos < len(rawLine):
                ch = rawLine[pos]
                if ch == "\\":
                    pos += 2
                    continue
                if rawLine.startswith(tripleQuote, pos):
                    tripleQuote = None
                    break
                pos += 1
            continue
        stripped = rawLine.strip()
        if not stripped or stripped.startswith("#") or "=" not in rawLine:
            continue
        keyPart, valuePart = rawLine.split("=", 1)
        key = keyPart.strip()
        value = valuePart.strip()
        if value.startswith(('"""', "'''")):
            quote = value[:3]
            rest = value[3:]
            pos = 0
            closed = False
            while pos < len(rest):
                ch = rest[pos]
                if ch == "\\":
                    pos += 2
                    continue
                if rest.startswith(quote, pos):
                    closed = True
                    break
                pos += 1
            if not closed:
                tripleQuote = quote
            assignments.append((key, value))
            continue
        assignments.append((key, value))
    return assignments


def current_version() -> str:
    try:
        text = _addon_manifest_path().read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise UpdateError("Could not read the installed add-on manifest.") from exc
    for key, rawValue in _iter_manifest_assignments(text):
        if key == "version":
            version = _strip_manifest_value(rawValue)
            if version:
                return version
            break
    raise UpdateError("The installed add-on manifest does not contain a version.")


def _parse_bounded_int(
    value: Any,
    key: str,
    source: str,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    if isinstance(value, (bool, float)):
        raise UpdateError(f"The {source} has an invalid {key}.")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise UpdateError(f"The {source} has an invalid {key}.") from exc
    if number < minimum or (maximum is not None and number > maximum):
        raise UpdateError(f"The {source} has an invalid {key}.")
    return number


def _non_negative_int(value: Any, key: str, source: str) -> int:
    return _parse_bounded_int(value, key, source, minimum=0)


def _read_build_info_json() -> dict[str, Any]:
    try:
        text = _build_info_path().read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise UpdateError("Could not read the installed add-on build information.") from exc
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UpdateError("The installed add-on build information is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise UpdateError("The installed add-on build information is not a JSON object.")
    schema = data.get("schema")
    if schema is not None and (isinstance(schema, bool) or schema != 1):
        raise UpdateError("The installed add-on build information has an unsupported schema.")
    return data


def current_update_build(currentVersion: str | None = None) -> int:
    if currentVersion is None:
        currentVersion = current_version()
    data = _read_build_info_json()
    if not data:
        return 0
    baseVersion = data.get("baseVersion")
    if baseVersion is not None:
        if not isinstance(baseVersion, str) or not baseVersion.strip():
            raise UpdateError("The installed add-on build information has an invalid baseVersion.")
        strippedBaseVersion = baseVersion.strip()
        if strippedBaseVersion != currentVersion:
            try:
                if _is_newer_version(strippedBaseVersion, currentVersion) or _is_newer_version(
                    currentVersion,
                    strippedBaseVersion,
                ):
                    return 0
            except UpdateError:
                return 0
    value = data.get("updateBuild", 0)
    return _non_negative_int(value, "updateBuild", "installed add-on build information")


def _version_parts(version: str) -> tuple[int, ...]:
    parts = tuple(int(part) for part in re.findall(r"\d+", version))
    if not parts:
        raise UpdateError(f"Version has no numeric parts: {version}")
    return parts


def _version_comparison_key(version: str) -> tuple[tuple[int, ...], int, tuple[tuple[int, int | str], ...]]:
    stripped = version.strip()
    base = stripped.split("+", 1)[0]
    mainPart, sep, prePart = base.partition("-")
    if not sep:
        match = re.match(r"^\s*v?(\d+(?:\.\d+)*)(.*)$", base, flags=re.IGNORECASE)
        if match and match.group(2).strip("._ "):
            mainPart = match.group(1)
            prePart = match.group(2).strip("._ ")
    numericParts = _version_parts(mainPart)
    normalizedPre = prePart.strip()
    if not normalizedPre:
        return (numericParts, 1, ())
    preTokens: list[tuple[int, int | str]] = []
    for token in re.findall(r"\d+|[A-Za-z]+", normalizedPre):
        if token.isdigit():
            preTokens.append((0, int(token)))
        else:
            preTokens.append((1, token.casefold()))
    return (numericParts, 0, tuple(preTokens))


def _is_newer_version(latestVersion: str, currentVersion: str) -> bool:
    latestParts, latestIsRelease, latestPre = _version_comparison_key(latestVersion)
    currentParts, currentIsRelease, currentPre = _version_comparison_key(currentVersion)
    maxLength = max(len(latestParts), len(currentParts))
    latestParts += (0,) * (maxLength - len(latestParts))
    currentParts += (0,) * (maxLength - len(currentParts))
    return (latestParts, latestIsRelease, latestPre) > (currentParts, currentIsRelease, currentPre)


def _is_update_available(update: UpdateInfo, currentVersion: str, currentUpdateBuild: int) -> bool:
    baseVersion = update.baseVersion or update.version
    if _is_newer_version(baseVersion, currentVersion):
        return True
    if _is_newer_version(currentVersion, baseVersion):
        return False
    return update.updateBuild > currentUpdateBuild


def _required_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise UpdateError(f"The update manifest is missing {key}.")
    return value.strip()


def _optional_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise UpdateError(f"The update manifest has an invalid {key}.")
    return value.strip()


def _required_size(data: dict[str, Any]) -> int:
    return _parse_bounded_int(
        data.get("size"),
        "size",
        "update manifest",
        minimum=1,
        maximum=MAX_UPDATE_PACKAGE_BYTES,
    )


def _sha256(data: dict[str, Any]) -> str:
    value = _required_string(data, "sha256").lower()
    if value.startswith("sha256:"):
        value = value.split(":", 1)[1]
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise UpdateError("The update manifest has an invalid SHA256 hash.")
    return value


_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)


def _safe_update_file_name(fileName: str) -> str:
    fileName = fileName.strip()
    if (
        not fileName
        or "/" in fileName
        or "\\" in fileName
        or ":" in fileName
        or any(ch in '<>"|?*' for ch in fileName)
        or fileName in (".", "..")
        or any(ord(ch) < 32 for ch in fileName)
    ):
        raise UpdateError("The update manifest has an invalid fileName.")
    if not fileName.lower().endswith(".nvda-addon"):
        raise UpdateError("The update manifest has an invalid fileName.")
    stem = fileName[: -len(".nvda-addon")]
    if not stem or stem.endswith((".", " ")) or stem.split(".", 1)[0].rstrip(" .").upper() in _WINDOWS_RESERVED_NAMES:
        raise UpdateError("The update manifest has an invalid fileName.")
    return fileName


def _update_file_name(data: dict[str, Any], version: str) -> str:
    fileName = _optional_string(data, "fileName")
    if not fileName:
        fileName = f"{ADDON_ID}-{_safe_version_for_file_name(version)}.nvda-addon"
    return _safe_update_file_name(fileName)


def _locale_key(locale: str | None) -> str:
    return str(locale or "").strip().replace("-", "_")


def _release_notes(data: dict[str, Any], locale: str | None) -> str:
    localeKey = _locale_key(locale)
    byLocale = data.get("releaseNotesByLocale")
    if localeKey and isinstance(byLocale, dict):
        baseLocale = localeKey.split("_", 1)[0]
        lookupKeys = [localeKey]
        if baseLocale != localeKey:
            lookupKeys.append(baseLocale)
        for key in lookupKeys:
            value = byLocale.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        normalizedByLocale = {
            _locale_key(str(rawKey)).casefold(): rawValue
            for rawKey, rawValue in byLocale.items()
            if isinstance(rawKey, str) and isinstance(rawValue, str) and rawValue.strip()
        }
        for key in lookupKeys:
            matched = normalizedByLocale.get(key.casefold())
            if matched is not None:
                return matched.strip()
    value = data.get("releaseNotes")
    return value.strip() if isinstance(value, str) else ""


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        reparseFlag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if reparseFlag:
            st = os.lstat(path)
            if getattr(st, "st_file_attributes", 0) & reparseFlag:
                return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _ensure_safe_download_dir() -> Path:
    downloadDir = _update_download_dir()
    tempRoot = Path(tempfile.gettempdir())
    try:
        resolvedTempRoot = tempRoot.resolve()
    except OSError:
        resolvedTempRoot = tempRoot
    current = downloadDir
    while current != current.parent:
        if current in (tempRoot, resolvedTempRoot):
            break
        if _is_reparse_or_symlink(current):
            raise UpdateError("Could not use the update download folder because it is a symbolic link or junction.")
        with contextlib.suppress(OSError):
            if current.resolve() == resolvedTempRoot:
                break
        current = current.parent
    downloadDir.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_symlink(downloadDir):
        raise UpdateError("Could not use the update download folder because it is a symbolic link or junction.")
    return downloadDir


def _is_https_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme.lower() == "https" and bool(parsed.netloc)


def _parse_nvda_api_version(versionText: str) -> tuple[int, int, int] | None:
    text = versionText.strip()
    if not text:
        return None
    parts = text.split(".")
    if not 1 <= len(parts) <= 3 or any(not part.isdigit() for part in parts):
        return None
    numbers = [int(part) for part in parts]
    while len(numbers) < 3:
        numbers.append(0)
    return (numbers[0], numbers[1], numbers[2])


def _is_update_compatible_with_nvda(update: UpdateInfo) -> bool:
    """Return True unless the running NVDA API version is older than minimumNVDAVersion."""
    try:
        import addonAPIVersion
    except Exception:
        return True
    currentApi = getattr(addonAPIVersion, "CURRENT", None)
    if not isinstance(currentApi, tuple) or len(currentApi) < 2 or not all(isinstance(x, int) for x in currentApi):
        return True
    currentTuple = (currentApi[0], currentApi[1], currentApi[2] if len(currentApi) > 2 else 0)
    minTuple: tuple[int, int, int] | None = None
    parseFn = getattr(addonAPIVersion, "getAPIVersionTupleFromString", None)
    if callable(parseFn):
        try:
            parsed = parseFn(update.minimumNVDAVersion)
            if isinstance(parsed, tuple) and len(parsed) >= 2 and all(isinstance(x, int) for x in parsed):
                minTuple = (parsed[0], parsed[1], parsed[2] if len(parsed) > 2 else 0)
        except Exception:
            minTuple = None
    if minTuple is None:
        minTuple = _parse_nvda_api_version(update.minimumNVDAVersion)
    if minTuple is None:
        return False
    return minTuple <= currentTuple


def _parse_update_info(data: dict[str, Any], locale: str | None) -> UpdateInfo:
    addonId = _required_string(data, "addonId")
    if addonId != ADDON_ID:
        raise UpdateError("The update manifest is for another add-on.")
    channel = data.get("channel")
    if channel is not None and (not isinstance(channel, str) or channel != UPDATE_CHANNEL):
        raise UpdateError("The update manifest is not for the stable channel.")
    url = _required_string(data, "url")
    if not _is_https_url(url):
        raise UpdateError("The update download URL must use HTTPS.")
    version = _required_string(data, "version")
    baseVersion = _optional_string(data, "baseVersion") or version
    displayVersion = _optional_string(data, "displayVersion") or version
    return UpdateInfo(
        version=displayVersion,
        url=url,
        size=_required_size(data),
        sha256=_sha256(data),
        minimumNVDAVersion=_required_string(data, "minimumNVDAVersion"),
        lastTestedNVDAVersion=_required_string(data, "lastTestedNVDAVersion"),
        releaseNotes=_release_notes(data, locale),
        baseVersion=baseVersion,
        updateBuild=_non_negative_int(data.get("updateBuild", 0), "updateBuild", "update manifest"),
        fileName=_update_file_name(data, version),
    )


def _response_uses_https(response: Any, fallbackUrl: str) -> bool:
    finalUrl = getattr(response, "geturl", lambda: fallbackUrl)()
    if not isinstance(finalUrl, str) or not finalUrl:
        finalUrl = fallbackUrl
    return _is_https_url(finalUrl)


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP redirects that downgrade HTTPS update manifest or package URLs."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        resolvedUrl = urljoin(req.full_url, str(newurl))
        if not _is_https_url(resolvedUrl):
            if fp is not None:
                with contextlib.suppress(Exception):
                    fp.close()
            raise UpdateError("The update URL must use HTTPS.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_STDLIB_URLOPEN = urllib.request.urlopen
_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler())


def _open_https_url(request: urllib.request.Request, *, timeout: float) -> Any:
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    return _HTTPS_OPENER.open(request, timeout=timeout)


def fetch_update_manifest(
    manifestUrl: str = UPDATE_MANIFEST_URL,
    timeout: int = 20,
) -> tuple[dict[str, Any], Path]:
    if not _is_https_url(manifestUrl):
        raise UpdateError("The update manifest URL must use HTTPS.")
    manifestPath = _update_manifest_path()
    try:
        _ensure_safe_download_dir()
    except OSError as exc:
        raise UpdateError("Could not save the update manifest.") from exc
    if _is_reparse_or_symlink(manifestPath):
        raise UpdateError("The update manifest path cannot be a symbolic link.")
    with contextlib.suppress(OSError):
        _remove_file_if_present(manifestPath)
    request = urllib.request.Request(
        manifestUrl,
        headers={
            "Accept": "application/json",
            "User-Agent": f"{ADDON_ID}/{current_version()}",
        },
    )
    try:
        with _open_https_url(request, timeout=timeout) as response:
            if not _response_uses_https(response, manifestUrl):
                raise UpdateError("The update manifest URL must use HTTPS.")
            rawData = response.read(MAX_UPDATE_MANIFEST_BYTES + 1)
    except UpdateError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise UpdateError("Could not download the update manifest.") from exc
    if len(rawData) > MAX_UPDATE_MANIFEST_BYTES:
        raise UpdateError("The update manifest is too large.")
    try:
        data = json.loads(rawData.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError("The update manifest is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise UpdateError("The update manifest is not a JSON object.")
    tempPath: Path | None = None
    try:
        downloadDir = _ensure_safe_download_dir()
        if _is_reparse_or_symlink(manifestPath):
            raise UpdateError("The update manifest path cannot be a symbolic link.")
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=downloadDir,
            prefix=f"{manifestPath.name}.",
            suffix=".tmp",
            delete=False,
        ) as outFile:
            tempPath = Path(outFile.name)
            outFile.write(rawData)
        os.replace(os.fspath(tempPath), os.fspath(manifestPath))
        tempPath = None
    except OSError as exc:
        raise UpdateError("Could not save the update manifest.") from exc
    finally:
        if tempPath is not None:
            with contextlib.suppress(OSError):
                _remove_file_if_present(tempPath)
    return data, manifestPath


def check_for_update(locale: str | None, manifestUrl: str = UPDATE_MANIFEST_URL) -> UpdateCheckResult:
    currentVersion = current_version()
    currentUpdateBuild = current_update_build(currentVersion)
    manifest, manifestPath = fetch_update_manifest(manifestUrl)
    try:
        update = _parse_update_info(manifest, locale)
        available = _is_update_available(
            update, currentVersion, currentUpdateBuild
        ) and _is_update_compatible_with_nvda(update)
    except Exception:
        with contextlib.suppress(OSError):
            _remove_file_if_present(manifestPath)
        raise
    return UpdateCheckResult(
        currentVersion=currentVersion,
        update=update,
        available=available,
        manifestPath=manifestPath,
        currentUpdateBuild=currentUpdateBuild,
    )


def _safe_version_for_file_name(version: str) -> str:
    safeVersion = re.sub(r"[^A-Za-z0-9._-]+", "_", version).strip("._-")
    return safeVersion or "update"


def _update_download_dir() -> Path:
    return Path(tempfile.gettempdir()) / f"{ADDON_ID}-updates"


def _update_manifest_path() -> Path:
    return _update_download_dir() / "stable.json"


def _download_path_for_update(update: UpdateInfo) -> Path:
    fileName = update.fileName or f"{ADDON_ID}-{_safe_version_for_file_name(update.version)}.nvda-addon"
    return _update_download_dir() / _safe_update_file_name(fileName)


def _remove_file_if_present(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def _remove_update_dir_if_empty() -> None:
    try:
        _update_download_dir().rmdir()
    except FileNotFoundError:
        pass
    except OSError as exc:
        if exc.errno in (errno.ENOTEMPTY, errno.EEXIST) or getattr(exc, "winerror", None) == 145:
            return
        log.debugWarning("Could not clean temporary Google TTS For NVDA update files.", exc_info=True)


def _response_raw_socket(response: Any) -> socket.socket | None:
    current = response
    for _ in range(4):
        sock = getattr(current, "_sock", None)
        if isinstance(sock, socket.socket):
            return sock
        raw = getattr(current, "raw", None)
        if raw is not None and raw is not current:
            current = raw
            continue
        fp = getattr(current, "fp", None)
        if fp is not None and fp is not current:
            current = fp
            continue
        break
    return None


def abort_response(response: object | None) -> None:
    """Abort an active HTTP response without blocking on a buffered reader lock."""
    if response is None:
        return
    rawSock = _response_raw_socket(response)
    if rawSock is not None:
        # Use base socket.shutdown directly so SSLSocket._sslobj is not mutated
        # concurrently with the worker thread's recv/SSL_read, and let the worker's
        # `with response:` context own closing the OS socket handle.
        with contextlib.suppress(OSError):
            socket.socket.shutdown(rawSock, socket.SHUT_RDWR)
        return
    closeFn = getattr(response, "close", None)
    if callable(closeFn):
        with contextlib.suppress(Exception):
            closeFn()


def _raise_if_cancelled(cancel_requested: Callable[[], bool] | None) -> None:
    if cancel_requested is not None and cancel_requested():
        raise UpdateCancelled("The update download was cancelled.")


def download_update(
    update: UpdateInfo,
    progress: Callable[[int, int], None] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    timeout: int = 60,
    on_response: Callable[[Any], None] | None = None,
) -> DownloadedUpdate:
    _raise_if_cancelled(cancel_requested)
    if update.size <= 0:
        raise UpdateError("The update manifest has an invalid size.")
    if update.size > MAX_UPDATE_PACKAGE_BYTES:
        raise UpdateError("The update package is too large.")
    if not _is_https_url(update.url):
        raise UpdateError("The update download URL must use HTTPS.")
    try:
        downloadDir = _ensure_safe_download_dir()
    except UpdateError:
        raise
    except OSError as exc:
        raise UpdateError("Could not create the update download folder.") from exc
    targetPath = _download_path_for_update(update)
    if _is_reparse_or_symlink(targetPath):
        raise UpdateError("Could not prepare the update download file.")
    request = urllib.request.Request(
        update.url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": f"{ADDON_ID}/{current_version()}",
        },
    )
    partialPath: Path | None = None
    received = 0
    digest = hashlib.sha256()
    try:
        prepared = False
        try:
            _remove_file_if_present(targetPath)
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=downloadDir,
                prefix=f"{targetPath.name}.",
                suffix=".download",
                delete=False,
            ) as outFile:
                partialPath = Path(outFile.name)
                prepared = True
                _raise_if_cancelled(cancel_requested)
                with _open_https_url(request, timeout=timeout) as response:
                    if on_response is not None:
                        with contextlib.suppress(Exception):
                            on_response(response)
                    if not _response_uses_https(response, update.url):
                        raise UpdateError("The update download URL must use HTTPS.")
                    readChunk = getattr(response, "read1", None)
                    if not callable(readChunk):
                        readChunk = response.read
                    while True:
                        _raise_if_cancelled(cancel_requested)
                        chunk = readChunk(DOWNLOAD_CHUNK_SIZE)
                        _raise_if_cancelled(cancel_requested)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > update.size:
                            raise UpdateError("The downloaded update package is larger than expected.")
                        outFile.write(chunk)
                        digest.update(chunk)
                        if progress is not None:
                            progress(received, update.size)
                        _raise_if_cancelled(cancel_requested)
        except UpdateError:
            raise
        except OSError as exc:
            if not prepared:
                raise UpdateError("Could not prepare the update download file.") from exc
            _raise_if_cancelled(cancel_requested)
            raise UpdateError("Could not download the update package.") from exc
        except (http.client.HTTPException, ValueError) as exc:
            _raise_if_cancelled(cancel_requested)
            raise UpdateError("Could not download the update package.") from exc
        except Exception:
            _raise_if_cancelled(cancel_requested)
            raise
        finally:
            if on_response is not None:
                with contextlib.suppress(Exception):
                    on_response(None)
        if received != update.size:
            raise UpdateError("The downloaded update package size does not match the update manifest.")
        _raise_if_cancelled(cancel_requested)
        if digest.hexdigest().casefold() != update.sha256.casefold():
            raise UpdateError("The downloaded update package checksum does not match the update manifest.")
        _raise_if_cancelled(cancel_requested)
        _ensure_safe_download_dir()
        if _is_reparse_or_symlink(targetPath):
            raise UpdateError("The update download destination is not safe.")
        try:
            os.replace(os.fspath(partialPath), os.fspath(targetPath))
            partialPath = None
        except OSError as exc:
            raise UpdateError("Could not finalize the downloaded update package.") from exc
    finally:
        if partialPath is not None:
            with contextlib.suppress(OSError):
                _remove_file_if_present(partialPath)
    try:
        _raise_if_cancelled(cancel_requested)
    except UpdateCancelled:
        with contextlib.suppress(OSError):
            _remove_file_if_present(targetPath)
        raise
    return DownloadedUpdate(update=update, path=targetPath)


def remove_downloaded_update(downloadedUpdate: DownloadedUpdate) -> None:
    with contextlib.suppress(OSError):
        _remove_file_if_present(downloadedUpdate.path)
    _remove_update_dir_if_empty()


def remove_update_manifest(updateCheckResult: UpdateCheckResult) -> None:
    with contextlib.suppress(OSError):
        _remove_file_if_present(updateCheckResult.manifestPath)
    _remove_update_dir_if_empty()


def _remove_reparse_or_symlink(path: Path) -> None:
    if os.path.isdir(path):
        os.rmdir(path)
        return
    try:
        _remove_file_if_present(path)
    except PermissionError:
        # Broken Windows directory junctions return False from os.path.isdir()
        # because os.stat() fails on the dangling target; remove them via rmdir.
        with contextlib.suppress(FileNotFoundError):
            os.rmdir(path)


def _remove_tree_no_follow(path: Path) -> None:
    for entry in list(path.iterdir()):
        with contextlib.suppress(OSError):
            if _is_reparse_or_symlink(entry):
                _remove_reparse_or_symlink(entry)
            elif entry.is_dir():
                _remove_tree_no_follow(entry)
            else:
                _remove_file_if_present(entry)
    with contextlib.suppress(OSError):
        path.rmdir()


def cleanup_update_files() -> None:
    downloadDir = _update_download_dir()
    try:
        if _is_reparse_or_symlink(downloadDir):
            _remove_reparse_or_symlink(downloadDir)
        elif downloadDir.is_dir():
            _remove_tree_no_follow(downloadDir)
        else:
            _remove_file_if_present(downloadDir)
    except FileNotFoundError:
        pass
    except OSError:
        log.debugWarning("Could not clean temporary Google TTS For NVDA update files.", exc_info=True)


def format_size(size: int) -> str:
    try:
        from .uiUtils import format_size_auto
    except Exception:
        if size >= 1024 * 1024:
            return f"{size / (1024 * 1024):.1f} MB"
        if size >= 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size} bytes"
    return format_size_auto(size)
