"""Private, silent Stock King notifications for an interactive Windows user session.

A submitted receipt means WinRT accepted Show or the matching event was already in
Action Center. Only center_confirmed indicates it was observed there, never that a
person has seen it. The caller owns durable claims, expiry and retry decisions.
"""
from __future__ import annotations

import base64
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import time
from uuid import uuid4
from xml.sax.saxutils import escape

_APP_ID = 'Stock King'
_MAX_TIMEOUT = 4.0
_WINDOWS = os.name == 'nt'
_SCOPE = Path(__file__).resolve().parent.parent.name
# Fixed scripts: the only variable data enters on stdin. The event ID itself,
# stock details and note text never become part of the command line or receipt.
_CHECK = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$stage = 'init'
try {
    if (-not [Environment]::UserInteractive -or [Diagnostics.Process]::GetCurrentProcess().SessionId -eq 0) {
        [Console]::WriteLine('blocked NoInteractiveSession')
        exit 0
    }
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null
    [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] | Out-Null
    $stage = 'payload'
    $parts = [Console]::In.ReadToEnd().Split([char]10)
    if ($parts.Count -ne 3 -or $parts[0] -cnotmatch '^[a-f0-9]{16}$' -or $parts[1] -notmatch '^[0-9]+$') {
        throw 'invalid payload'
    }
    $tag = $parts[0]
    $group = 'StockKingReview'
    $deadlineMs = [long]$parts[1]
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($parts[2])))
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    $toast.SuppressPopup = $true
    $toast.Group = $group
    $toast.Tag = $tag
    $stage = 'notifier'
    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Stock King')
    $setting = $notifier.Setting.ToString()
    if ($setting -ne 'Enabled') {
        [Console]::WriteLine("blocked $setting")
        exit 0
    }
"""
_DRY = "    [Console]::WriteLine('ready')"
_SEND = r"""
    function Get-CenterResult {
        try {
            $history = [Windows.UI.Notifications.ToastNotificationManager]::History
            foreach ($item in $history.GetHistory('Stock King')) {
                if ($item.Group -ceq $group -and $item.Tag -ceq $tag) { return 'present' }
            }
            return 'missing'
        } catch {
            return 'unavailable'
        }
    }
    $stage = 'lookup'
    if ((Get-CenterResult) -eq 'present') {
        [Console]::WriteLine('existing')
        exit 0
    }
    $stage = 'submit'
    if ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() -ge $deadlineMs) {
        [Console]::WriteLine('expired')
        exit 0
    }
    $notifier.Show($toast)
    [Console]::WriteLine('submitted')
    [Console]::Out.Flush()
    # Report a positive history match separately. A dismissed or slow toast
    # must not trigger a duplicate just because history was temporarily empty.
    $stage = 'receipt'
    $seen = Get-CenterResult
    foreach ($delay in 40,80,120) {
        if ($seen -ne 'missing' -or ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() + $delay) -ge $deadlineMs) { break }
        Start-Sleep -Milliseconds $delay
        $seen = Get-CenterResult
    }
    [Console]::WriteLine("center $seen")
"""
_END = r"""
} catch {
    $errorId = $_.Exception.GetBaseException().HResult
    [Console]::WriteLine("failed $stage $errorId")
    exit 1
}
"""


def _banner():
    try:
        import winreg
        key = r'SOFTWARE\Microsoft\Windows\CurrentVersion\Notifications\Settings' + '\\' + _APP_ID
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as settings:
            return bool(winreg.QueryValueEx(settings, 'ShowBanner')[0])
    except (ImportError, OSError):
        return None


def _powershell():
    path = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    return path if path.is_absolute() and path.is_file() else None


def _send(title: str, body: str, *, dry_run: bool, notice_id: str | None = None,
          deadline: datetime | None = None, timeout: float = _MAX_TIMEOUT) -> dict:
    start = time.monotonic()
    began = time.time()
    result = dict(app_id=_APP_ID, banner_enabled=None, center_confirmed=False,
                  center_status='not_checked', deduplicated=False)
    expires = None

    def receipt(status='failed', reason=None, *, transient=False, **extra):
        retry = (transient and not dry_run and (expires is None or time.time() < expires)
                 and (status != 'unknown' or notice_id is not None))
        if reason:
            extra['reason'] = reason
        return dict(result, status=status, submitted=status == 'submitted', retryable=retry,
                    elapsed_ms=round(1000 * (time.monotonic() - start)), **extra)

    if not isinstance(timeout, (float, int)) or isinstance(timeout, bool) or not 0 < timeout <= 1e6:
        return receipt(reason='invalid_timeout')
    budget = min(float(timeout), _MAX_TIMEOUT)
    if deadline is not None:
        try:
            if not isinstance(deadline, datetime) or deadline.utcoffset() is None:
                return receipt(reason='invalid_deadline')
            expires = deadline.timestamp()
        except (ValueError, OSError, OverflowError):
            return receipt(reason='invalid_deadline')
        budget = min(budget, expires - began)
    if budget <= 0:
        return receipt(reason='expired_before_submit')
    if notice_id is not None and (not isinstance(notice_id, str) or not notice_id.strip() or len(notice_id) > 512):
        return receipt(reason='invalid_notice_id')
    if any(not isinstance(t, str) or not t.strip() for t in (title, body)):
        return receipt(reason='invalid_text')
    xml = ('<toast><visual><binding template="ToastGeneric">'
           f'<text>{escape(title)}</text><text>{escape(body)}</text>'
           '</binding></visual><audio silent="true"/></toast>')
    if any(ord(c) < 32 and c not in '\t\r\n' or c in '\ufffe\uffff' for c in xml):
        return receipt(reason='invalid_text')
    try:
        raw = xml.encode('utf-8')
        # IDs are stable across retries with the same upstream event key. Legacy
        # callers with no ID rely on their SQLite claim, not on text equality.
        tag = sha256((_SCOPE + '\0' + (notice_id or uuid4().hex)).encode('utf-8')).hexdigest()[:16]
    except UnicodeEncodeError:
        return receipt(reason='invalid_text')
    if len(raw) > 5000:
        return receipt(reason='payload_too_large')
    if not _WINDOWS:
        return receipt(reason='windows_required')
    result.update(banner_enabled=_banner(), tag=tag)
    exe = _powershell()
    if not exe:
        return receipt(reason='windows_powershell_missing')
    script = _CHECK + (_DRY if dry_run else _SEND) + _END
    command = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    end = began + budget
    packet = f'{tag}\n{int(end*1000)}\n'.encode('ascii') + base64.b64encode(raw)
    remaining = min(end - time.time(), budget - (time.monotonic() - start))
    if remaining <= 0:
        return receipt(reason='expired_before_submit')
    try:
        proc = subprocess.run([str(exe), '-NoLogo', '-NoProfile', '-NonInteractive',
                               '-WindowStyle', 'Hidden', '-EncodedCommand', command],
                              input=packet, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              shell=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                              timeout=remaining, check=False)
        raw_reply, rc = proc.stdout, proc.returncode
    except subprocess.TimeoutExpired as exc:
        # Show may already have returned. Preserve the flushed submission
        # acknowledgement if available, even if history polling timed out.
        raw_reply, rc = exc.stdout or b'', None
    except OSError as exc:
        return receipt(reason='powershell_launch_failed', error_code=exc.errno, transient=True)
    lines = raw_reply.decode('ascii', errors='replace').strip().splitlines()
    head = lines[0] if lines else ''
    if dry_run and rc == 0 and lines == ['ready']:
        return receipt('ready')
    if not dry_run and head == 'existing' and rc == 0:
        return receipt('submitted', center_confirmed=True, deduplicated=True, center_status='present')
    if not dry_run and head == 'submitted':
        center = {'center present':'present', 'center missing':'missing',
                  'center unavailable':'unavailable'}.get(lines[1] if len(lines)>1 else '', 'unknown')
        return receipt('submitted', center_confirmed=center == 'present', center_status=center)
    if head == 'expired':
        return receipt(reason='expired_before_submit')
    if head.startswith('blocked '):
        setting = head[8:]
        return receipt(reason='session_unavailable' if setting == 'NoInteractiveSession' else 'notifications_disabled',
                       setting=setting)
    if head.startswith('failed '):
        stage = head.split(' ')[1]
        status = 'unknown' if stage in ('submit','receipt') else 'failed'
        return receipt(status, reason=head, exit_code=rc, transient=stage!='payload')
    return receipt('unknown', reason='timeout' if rc is None else 'no_acknowledgement',
                   exit_code=rc, transient=True)


def send_notice(title: str, body: str, *, notice_id: str | None = None,
                deadline: datetime | None = None, timeout: float = _MAX_TIMEOUT) -> dict:
    """Use one stable notice_id per event, and an aware cutoff for time-sensitive notices."""
    return _send(title, body, dry_run=False, notice_id=notice_id, deadline=deadline, timeout=timeout)


def check() -> dict:
    """Build an in-memory toast and check the notifier. The dry script has no Show call."""
    return _send('Stock King', '本地检查 <&> 中文', dry_run=True)


if __name__ == '__main__':
    outcome = check()
    print(json.dumps(outcome, ensure_ascii=True))
    raise SystemExit(0 if outcome['status'] == 'ready' else 1)
