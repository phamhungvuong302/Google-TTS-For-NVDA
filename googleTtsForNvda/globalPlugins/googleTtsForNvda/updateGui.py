from __future__ import annotations

import contextlib
import sys
import threading
import weakref
from collections.abc import Callable

import addonHandler
import config
import languageHandler
import ui
import wx
from gui import guiHelper
from synthDrivers.googleTtsForNvda import audio_math, language_utils
from synthDrivers.googleTtsForNvda.bridge import (
    CONFIG_AUTO_UPDATE_CHECK,
    CONFIG_SECTION,
    DEFAULT_AUTO_UPDATE_CHECK,
)
from synthDrivers.googleTtsForNvda.bridge import (
    _set_config_value as _set_bridge_config_value,
)

from . import updater
from .uiUtils import (
    _from_dip,
    add_read_only_text_control,
    call_compat,
    dialog_parent,
    display_dialog_as_modal,
    is_modal_dialog_open,
    is_secure_mode,
    is_windows_store_nvda,
    nvda_translate,
    popup_parent_context,
    show_message_box,
    window_is_alive,
)
from .uiUtils import (
    resize_read_only_text_for_content as _resize_read_only_text_for_content,
)

log = language_utils.get_nvda_logger()

addonHandler.initTranslation()

_CHECK_MODE_MANUAL = "manual"
_CHECK_MODE_AUTOMATIC = "automatic"


def _focus_text_at_start(control: wx.TextCtrl) -> None:
    try:
        control.SetInsertionPoint(0)
        control.SetFocus()
    except RuntimeError:
        pass


def _is_nvda_shutting_down() -> bool:
    coreMod = sys.modules.get("core")
    return bool(getattr(coreMod, "_hasShutdownBeenTriggered", False))


def _message_box(message: str, style: int, parent: wx.Window | None = None) -> int:
    return show_message_box(
        message,
        _("Google TTS For NVDA update"),
        style,
        parent,
    )


def automatic_update_check_enabled() -> bool:
    try:
        value = config.conf[CONFIG_SECTION][CONFIG_AUTO_UPDATE_CHECK]
    except Exception:
        log.debugWarning("Could not read Google TTS For NVDA automatic update check setting.", exc_info=True)
        return DEFAULT_AUTO_UPDATE_CHECK
    return audio_math.coerce_bool(value, DEFAULT_AUTO_UPDATE_CHECK)


def set_automatic_update_check_enabled(enabled: bool) -> None:
    try:
        value = bool(enabled)
        config.conf[CONFIG_SECTION][CONFIG_AUTO_UPDATE_CHECK] = value
        _set_bridge_config_value(CONFIG_AUTO_UPDATE_CHECK, value)
    except Exception:
        log.debugWarning("Could not save Google TTS For NVDA automatic update check setting.", exc_info=True)


def _current_version_for_status() -> str:
    try:
        return updater.current_version()
    except updater.UpdateError:
        return nvda_translate("unknown")


def update_check_in_progress() -> bool:
    with _updateCheckLock:
        return _updateCheckInProgress


def update_status_message(autoCheckEnabled: bool | None = None) -> str:
    version = _current_version_for_status()
    with _updateCheckLock:
        inProgress = _updateCheckInProgress
        mode = _updateCheckMode
    if inProgress:
        if mode == _CHECK_MODE_AUTOMATIC:
            return _(
                "Current Google TTS For NVDA version: {version}. "
                "An automatic update check is running in the background. "
                "Manual checking will be available when it finishes."
            ).format(version=version)
        return _("Current Google TTS For NVDA version: {version}. Checking for updates now.").format(
            version=version,
        )
    if autoCheckEnabled is None:
        autoCheckEnabled = automatic_update_check_enabled()
    if autoCheckEnabled:
        return _(
            "Current Google TTS For NVDA version: {version}. "
            "Automatic update checks are on. Google TTS For NVDA will check once the next time NVDA starts. "
            "You can also check manually."
        ).format(version=version)
    return _(
        "Current Google TTS For NVDA version: {version}. "
        "Automatic update checks are off. Google TTS For NVDA will not check the next time NVDA starts. "
        "You can still check manually."
    ).format(version=version)


_updateStatusListenersLock = threading.Lock()
_updateStatusListeners: list[weakref.ReferenceType] = []


def register_update_status_listener(listener: Callable[..., object]) -> Callable[[], None]:
    try:
        listenerRef = weakref.WeakMethod(listener)
    except TypeError:
        listenerRef = weakref.ref(listener)
    with _updateStatusListenersLock:
        _updateStatusListeners.append(listenerRef)

    def unregister() -> None:
        with _updateStatusListenersLock, contextlib.suppress(ValueError):
            _updateStatusListeners.remove(listenerRef)

    return unregister


def _notify_update_status_changed() -> None:
    listeners: list[Callable[..., object]] = []
    with _updateStatusListenersLock:
        aliveRefs: list[weakref.ReferenceType] = []
        for listenerRef in _updateStatusListeners:
            listener = listenerRef()
            if listener is not None:
                aliveRefs.append(listenerRef)
                listeners.append(listener)
        _updateStatusListeners[:] = aliveRefs
    for listener in listeners:
        with contextlib.suppress(RuntimeError, TypeError, AttributeError, AssertionError):
            wx.CallAfter(listener)


class _UpdateAvailableDialog(wx.Dialog):
    def __init__(self, parent: wx.Window, result: updater.UpdateCheckResult) -> None:
        super().__init__(parent, title=_("Google TTS For NVDA update available"))
        mainSizer = wx.BoxSizer(wx.VERTICAL)
        helper = guiHelper.BoxSizerHelper(self, sizer=mainSizer)
        message = wx.StaticText(
            self,
            label=_(
                "Google TTS For NVDA {version} is available. You are using {currentVersion}.\n\n"
                "Choose Yes to download and install this update."
            ).format(version=result.update.version, currentVersion=result.currentVersion),
        )
        message.Wrap(_from_dip(self, 560))
        helper.addItem(message, flag=wx.EXPAND)
        notes = result.update.releaseNotes or _("No change log is available for this update.")
        information = _(
            "Download size: {size}. Minimum NVDA version: {minimumVersion}. Last tested NVDA version: {lastTestedVersion}.\n\n"
            "Changes in this version:\n{changes}"
        ).format(
            size=updater.format_size(result.update.size),
            minimumVersion=result.update.minimumNVDAVersion,
            lastTestedVersion=result.update.lastTestedNVDAVersion,
            changes=notes,
        )
        updateInformation = add_read_only_text_control(
            helper,
            _("Update information"),
            information,
            minLines=5,
            maxLines=15,
        )
        self._updateInformation = updateInformation
        buttonSizer = wx.BoxSizer(wx.HORIZONTAL)
        yesButton = wx.Button(self, id=wx.ID_YES)
        noButton = wx.Button(self, id=wx.ID_NO)
        buttonSizer.Add(yesButton, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.RIGHT)
        buttonSizer.Add(noButton)
        mainSizer.Add(buttonSizer, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL | wx.ALIGN_RIGHT)
        self.SetSizerAndFit(mainSizer)
        self.SetEscapeId(wx.ID_NO)
        yesButton.Bind(wx.EVT_BUTTON, lambda evt: self.EndModal(wx.ID_YES))
        noButton.Bind(wx.EVT_BUTTON, lambda evt: self.EndModal(wx.ID_NO))
        wx.CallAfter(self._focus_update_information)

    def _focus_update_information(self) -> None:
        _focus_text_at_start(self._updateInformation)


class _UpdateDownloadDialog(wx.Dialog):
    def __init__(self, parent: wx.Window, result: updater.UpdateCheckResult) -> None:
        super().__init__(parent, title=_("Downloading Google TTS For NVDA update"))
        self.cancelEvent = threading.Event()
        self.result: object | None = None
        self._finished = False
        self._lastUpdateProgressAnnouncement = 0
        self._responseLock = threading.Lock()
        self._activeResponse: object | None = None
        mainSizer = wx.BoxSizer(wx.VERTICAL)
        helper = guiHelper.BoxSizerHelper(self, sizer=mainSizer)
        message = wx.StaticText(
            self,
            label=_("Downloading Google TTS For NVDA {version}.").format(version=result.update.version),
        )
        message.Wrap(_from_dip(self, 520))
        helper.addItem(message, flag=wx.EXPAND)
        self.statusText = add_read_only_text_control(
            helper,
            _("Download status"),
            _("Preparing the update download..."),
            minLines=2,
            maxLines=5,
        )
        self.gauge = wx.Gauge(self, range=100)
        mainSizer.Add(self.gauge, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL | wx.EXPAND)
        buttonSizer = wx.BoxSizer(wx.HORIZONTAL)
        self.cancelButton = wx.Button(self, id=wx.ID_CANCEL)
        buttonSizer.Add(self.cancelButton)
        mainSizer.Add(buttonSizer, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL | wx.ALIGN_RIGHT)
        self.SetSizerAndFit(mainSizer)
        self.cancelButton.Bind(wx.EVT_BUTTON, self._on_cancel)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        wx.CallAfter(self._focus_status)

    def _focus_status(self) -> None:
        _focus_text_at_start(self.statusText)

    def _set_status(self, message: str, *, fit: bool = True) -> None:
        try:
            self.statusText.SetValue(message)
            if fit:
                _resize_read_only_text_for_content(self.statusText, minLines=2, maxLines=5)
                self.Layout()
                self.Fit()
        except RuntimeError:
            pass

    def update_progress(self, version: str, received: int, total: int) -> None:
        if self._finished or self.cancelEvent.is_set():
            return
        try:
            percent = int((received * 100) / max(1, total))
            percent = max(0, min(100, percent))
            self.gauge.SetValue(percent)
        except RuntimeError:
            return
        message = _("Downloading Google TTS For NVDA {version}: {percent}% ({received} of {total}).").format(
            version=version,
            percent=percent,
            received=updater.format_size(received),
            total=updater.format_size(total),
        )
        shouldFit = not getattr(self, "_hasFitProgressStatus", False)
        self._hasFitProgressStatus = True
        self._set_status(message, fit=shouldFit)
        announce = False
        if percent >= 100:
            if self._lastUpdateProgressAnnouncement < 100:
                self._lastUpdateProgressAnnouncement = 100
                announce = True
        elif percent >= self._lastUpdateProgressAnnouncement + 25:
            self._lastUpdateProgressAnnouncement = (percent // 25) * 25
            announce = True
        if announce:
            ui.message(message)

    def set_active_response(self, response: object | None) -> None:
        with self._responseLock:
            self._activeResponse = response
            shouldClose = response is not None and self.cancelEvent.is_set()
        if shouldClose:
            updater.abort_response(response)

    def _cancel_download(self, *, quiet: bool = False) -> None:
        if self._finished or self.cancelEvent.is_set():
            return
        self.cancelEvent.set()
        with self._responseLock:
            response = self._activeResponse
        if not quiet:
            with contextlib.suppress(RuntimeError):
                hasFocus = getattr(self.cancelButton, "HasFocus", None)
                if callable(hasFocus) and hasFocus():
                    setFocus = getattr(self.statusText, "SetFocus", None)
                    if callable(setFocus):
                        setFocus()
                self.cancelButton.Enable(False)
            message = _("Cancelling Google TTS For NVDA update download...")
            self._set_status(message)
            ui.message(message)
        updater.abort_response(response)

    def _on_cancel(self, evt: wx.CommandEvent) -> None:
        self._cancel_download()

    def _on_char_hook(self, evt: wx.KeyEvent) -> None:
        if evt.GetKeyCode() == wx.WXK_ESCAPE:
            self._cancel_download()
            return
        evt.Skip()

    def _on_close(self, evt: wx.CloseEvent) -> None:
        if self._finished:
            evt.Skip()
            return
        self._cancel_download()
        if evt.CanVeto():
            evt.Veto()
            return
        if self.IsModal():
            self.EndModal(wx.ID_CANCEL)
        else:
            evt.Skip()

    def finish(self, result: object) -> None:
        if self._finished:
            return
        self.result = result
        self._finished = True
        try:
            self.cancelButton.Enable(False)
            if self.IsModal():
                self.EndModal(wx.ID_OK if isinstance(result, updater.DownloadedUpdate) else wx.ID_CANCEL)
            else:
                self.Close()
        except RuntimeError:
            pass


class _UpdateCheckController:
    def __init__(self, mode: str, parent: wx.Window | None = None) -> None:
        self.mode = mode
        try:
            self._parentRef = weakref.ref(parent) if parent is not None else None
        except TypeError:
            self._parentRef = lambda: parent

    @property
    def manual(self) -> bool:
        return self.mode == _CHECK_MODE_MANUAL

    def _parent(self) -> wx.Window | None:
        parent = self._parentRef() if self._parentRef is not None else None
        return dialog_parent(parent)

    def start(self) -> None:
        if self.manual:
            ui.message(_("Checking for Google TTS For NVDA updates..."))
        else:
            log.info("Performing automatic Google TTS For NVDA update check.")
        locale = languageHandler.getLanguage()

        def run() -> None:
            try:
                result = updater.check_for_update(locale)
            except Exception as exc:
                result = exc
            try:
                wx.CallAfter(self._finish_check, result)
            except Exception:
                updater.cleanup_update_files()
                _finish_update_check()

        threading.Thread(target=run, name="googleTtsForNvda.updateCheck", daemon=True).start()

    def _reject_windows_store_update(
        self,
        updateCheckResult: updater.UpdateCheckResult,
        parent: wx.Window,
        *,
        showMessage: bool,
    ) -> None:
        updater.remove_update_manifest(updateCheckResult)
        try:
            if showMessage:
                _message_box(
                    _("Google TTS For NVDA updates cannot be installed in the Windows Store version of NVDA."),
                    wx.OK | wx.ICON_ERROR,
                    parent,
                )
        finally:
            _finish_update_check()

    def _finish_check(self, result: object) -> None:
        handedOff = False
        try:
            if _is_nvda_shutting_down():
                updater.cleanup_update_files()
                return
            if isinstance(result, BaseException):
                if self.manual:
                    log.warning(
                        "Google TTS For NVDA update check failed: %s",
                        result,
                        exc_info=(type(result), result, result.__traceback__),
                    )
                    _message_box(
                        _(
                            "Could not check for Google TTS For NVDA updates. Check your internet connection and try again."
                        ),
                        wx.OK | wx.ICON_ERROR,
                        self._parent(),
                    )
                else:
                    log.debugWarning(
                        "Automatic Google TTS For NVDA update check failed.",
                        exc_info=(type(result), result, result.__traceback__),
                    )
                updater.cleanup_update_files()
                return
            if not isinstance(result, updater.UpdateCheckResult):
                if self.manual:
                    _message_box(
                        _("Could not check for Google TTS For NVDA updates. The update response was not understood."),
                        wx.OK | wx.ICON_ERROR,
                        self._parent(),
                    )
                else:
                    log.warning("Automatic Google TTS For NVDA update check returned an unexpected result.")
                updater.cleanup_update_files()
                return
            if not result.available:
                updater.remove_update_manifest(result)
                if self.manual:
                    _message_box(
                        _("Google TTS For NVDA is up to date. Current version: {version}.").format(
                            version=result.currentVersion,
                        ),
                        wx.OK | wx.ICON_INFORMATION,
                        self._parent(),
                    )
                return
            parent = self._parent()
            if parent is None:
                updater.remove_update_manifest(result)
                return
            if is_windows_store_nvda():
                handedOff = True
                self._reject_windows_store_update(result, parent, showMessage=self.manual)
                return
            if not self.manual and is_modal_dialog_open():
                log.debug("Skipping automatic Google TTS For NVDA update prompt while a modal dialog is active.")
                updater.remove_update_manifest(result)
                return
            try:
                answer = self._show_update_available_dialog(parent, result)
            except Exception:
                log.debugWarning("Could not show the Google TTS For NVDA update prompt.", exc_info=True)
                updater.remove_update_manifest(result)
                return
            if answer == wx.ID_YES:
                handedOff = True
                self._start_download(result)
                return
            updater.remove_update_manifest(result)
        finally:
            if not handedOff:
                _finish_update_check()

    def _show_update_available_dialog(self, parent: wx.Window, result: updater.UpdateCheckResult) -> int:
        with popup_parent_context(parent) as dialogParent:
            dialog = _UpdateAvailableDialog(dialogParent or parent, result)
            try:
                return display_dialog_as_modal(dialog)
            finally:
                if window_is_alive(dialog):
                    with contextlib.suppress(RuntimeError):
                        dialog.Destroy()

    def _start_download(self, updateCheckResult: updater.UpdateCheckResult) -> None:
        handedOff = False
        try:
            if _is_nvda_shutting_down():
                updater.cleanup_update_files()
                return
            parent = self._parent()
            if parent is None:
                updater.cleanup_update_files()
                return
            if is_windows_store_nvda():
                handedOff = True
                self._reject_windows_store_update(updateCheckResult, parent, showMessage=True)
                return
            try:
                result = self._download_update_with_dialog(parent, updateCheckResult)
            except Exception as exc:
                result = exc
            handedOff = True
            self._finish_download(result, updateCheckResult, parent)
        finally:
            if not handedOff:
                _finish_update_check()

    def _download_update_with_dialog(self, parent: wx.Window, result: updater.UpdateCheckResult) -> object:
        with popup_parent_context(parent) as dialogParent:
            dialog = _UpdateDownloadDialog(dialogParent or parent, result)
            try:

                def run() -> None:
                    lastProgressBucket = -1

                    def progress(received: int, total: int) -> None:
                        nonlocal lastProgressBucket
                        percent = int((received * 100) / max(1, total))
                        progressBucket = percent // 5
                        if progressBucket == lastProgressBucket and received < total:
                            return
                        lastProgressBucket = progressBucket
                        with contextlib.suppress(RuntimeError, AttributeError, AssertionError):
                            wx.CallAfter(dialog.update_progress, result.update.version, received, total)

                    try:
                        downloadedUpdate: object = call_compat(
                            updater.download_update,
                            result.update,
                            progress=progress,
                            cancel_requested=dialog.cancelEvent.is_set,
                            on_response=dialog.set_active_response,
                        )
                    except Exception as exc:
                        downloadedUpdate = exc
                    try:
                        wx.CallAfter(dialog.finish, downloadedUpdate)
                    except Exception:
                        dialog.result = downloadedUpdate
                        dialog._finished = True

                worker = threading.Thread(target=run, name="googleTtsForNvda.updateDownload", daemon=True)

                def _start_worker() -> None:
                    if dialog._finished or dialog.cancelEvent.is_set() or not window_is_alive(dialog):
                        return
                    try:
                        worker.start()
                    except Exception as exc:
                        dialog.finish(exc)

                callAfter = getattr(wx, "CallAfter", None)
                if callable(callAfter):
                    callAfter(_start_worker)
                else:
                    _start_worker()
                if not dialog._finished:
                    display_dialog_as_modal(dialog)
                downloadResult = dialog.result
            finally:
                if dialog.result is None:
                    dialog._cancel_download(quiet=True)
                if window_is_alive(dialog):
                    with contextlib.suppress(RuntimeError):
                        dialog.Destroy()
        if downloadResult is None and dialog.cancelEvent.is_set():
            return updater.UpdateCancelled("The update download was cancelled.")
        return downloadResult

    def _finish_download(
        self,
        result: object,
        updateCheckResult: updater.UpdateCheckResult,
        parent: wx.Window,
    ) -> None:
        if _is_nvda_shutting_down():
            if isinstance(result, updater.DownloadedUpdate):
                updater.remove_downloaded_update(result)
            updater.cleanup_update_files()
            _finish_update_check()
            return
        if isinstance(result, updater.UpdateCancelled):
            updater.cleanup_update_files()
            _finish_update_check()
            return
        if isinstance(result, BaseException):
            updater.remove_update_manifest(updateCheckResult)
            log.warning(
                "Google TTS For NVDA update download failed: %s",
                result,
                exc_info=(type(result), result, result.__traceback__),
            )
            try:
                _message_box(
                    _(
                        "Could not download the Google TTS For NVDA update. Check your internet connection and try again."
                    ),
                    wx.OK | wx.ICON_ERROR,
                    parent,
                )
            finally:
                _finish_update_check()
            return
        if not isinstance(result, updater.DownloadedUpdate):
            updater.cleanup_update_files()
            log.warning("Google TTS For NVDA update download returned an unexpected result.")
            try:
                _message_box(
                    _("Could not download the Google TTS For NVDA update. The download result was not understood."),
                    wx.OK | wx.ICON_ERROR,
                    parent,
                )
            finally:
                _finish_update_check()
            return
        updater.remove_update_manifest(updateCheckResult)
        installError = False
        installed = False
        addonGui: object = None
        dialogParent = dialog_parent(parent)
        if dialogParent is None:
            log.warning("Skipping Google TTS For NVDA update installation because no parent window is alive.")
            updater.remove_downloaded_update(result)
            _finish_update_check()
            return
        try:
            try:
                with popup_parent_context(dialogParent) as resolvedParent:
                    from gui import addonGui as nvdaAddonGui

                    addonGui = nvdaAddonGui
                    installed = bool(nvdaAddonGui.installAddon(resolvedParent, str(result.path)))
            except Exception as exc:
                log.error("Could not install downloaded Google TTS For NVDA update: %s", exc, exc_info=True)
                installError = True
            finally:
                updater.remove_downloaded_update(result)
            if installError:
                _message_box(
                    _("The update was downloaded, but NVDA could not start the add-on installer."),
                    wx.OK | wx.ICON_ERROR,
                    dialogParent,
                )
                return
        finally:
            _finish_update_check()
        if installed:
            try:
                wx.CallAfter(addonGui.promptUserForRestart)
            except Exception:
                log.debugWarning("Could not show NVDA restart prompt after Google TTS For NVDA update.", exc_info=True)
        else:
            ui.message(_("Google TTS For NVDA update installation was cancelled or did not complete."))


_updateCheckLock = threading.Lock()
_updateCheckInProgress = False
_updateCheckMode: str | None = None


def _begin_update_check(mode: str) -> bool:
    global _updateCheckInProgress, _updateCheckMode
    with _updateCheckLock:
        if _updateCheckInProgress:
            return False
        _updateCheckInProgress = True
        _updateCheckMode = mode
    _notify_update_status_changed()
    return True


def _finish_update_check() -> None:
    global _updateCheckInProgress, _updateCheckMode
    with _updateCheckLock:
        _updateCheckInProgress = False
        _updateCheckMode = None
    _notify_update_status_changed()


def _start_update_check(mode: str, parent: wx.Window | None = None) -> bool:
    if is_secure_mode():
        return False
    if mode == _CHECK_MODE_AUTOMATIC and (not automatic_update_check_enabled() or is_windows_store_nvda()):
        return False
    if not _begin_update_check(mode):
        if mode == _CHECK_MODE_MANUAL:
            ui.message(_("Google TTS For NVDA is already checking for updates."))
        return False
    try:
        controller = _UpdateCheckController(mode, parent)
        controller.start()
    except Exception:
        _finish_update_check()
        raise
    return True


def start_manual_update_check(parent: wx.Window | None = None) -> bool:
    return _start_update_check(_CHECK_MODE_MANUAL, parent)


def start_automatic_update_check() -> bool:
    return _start_update_check(_CHECK_MODE_AUTOMATIC)
