"""HTTPS email transport for hosts that refuse outbound SMTP.

Render's free plan blocks ports 25, 465 and 587, so the deployed service cannot
reach ``smtp.gmail.com`` at all: every permit notification failed with
``OSError: [Errno 101] Network is unreachable`` while the same credential sent
fine from a laptop. Port 443 is not blocked, so this backend posts the message
to Resend's API instead — same ``EmailMultiAlternatives`` objects the SMTP
backend would have sent, no SDK and no new dependency (``urllib`` is stdlib).

Two rules matter here:

* **raise on refusal.** ``permits.notifications._deliver`` records a failure by
  catching the exception and does not inspect the returned count; a backend
  that swallowed a 401 would log "sent" for a message that never left.
* **nothing secret in the error.** The API key travels only in the request
  header and never appears in the exception text written to
  ``PermitNotification.error``.

Attachments are not part of any permit email; a message that carried one would
raise rather than silently drop it.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

RESEND_ENDPOINT = 'https://api.resend.com/emails'


class ResendEmailBackend(BaseEmailBackend):
    """Send through Resend's ``POST /emails`` API (HTTPS, port 443)."""

    endpoint = RESEND_ENDPOINT

    def send_messages(self, email_messages) -> int:
        if not email_messages:
            return 0
        sent = 0
        for message in email_messages:
            try:
                self._send(message)
            except Exception:
                if not self.fail_silently:
                    raise
            else:
                sent += 1
        return sent

    def _send(self, message) -> None:
        api_key = (getattr(settings, 'RESEND_API_KEY', '') or '').strip()
        if not api_key:
            msg = 'RESEND_API_KEY is not configured — the HTTPS email backend cannot send.'
            raise RuntimeError(msg)

        payload: dict = {
            'from': message.from_email or settings.DEFAULT_FROM_EMAIL,
            'to': list(message.to),
            'subject': message.subject,
            'text': message.body,
        }
        html = _html_alternative(message)
        if html:
            payload['html'] = html
        if message.cc:
            payload['cc'] = list(message.cc)
        if message.bcc:
            payload['bcc'] = list(message.bcc)
        if message.reply_to:
            payload['reply_to'] = list(message.reply_to)

        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode('utf-8'),
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json',
            },
            method='POST',
        )
        timeout = getattr(settings, 'EMAIL_TIMEOUT', 20) or 20
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if not 200 <= response.status < 300:
                    msg = f'Resend API answered HTTP {response.status}'
                    raise RuntimeError(msg)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', 'replace')[:500]
            msg = f'Resend API refused the message (HTTP {exc.code}): {detail}'
            raise RuntimeError(msg) from exc
        except urllib.error.URLError as exc:
            msg = f'Resend API unreachable: {exc.reason}'
            raise RuntimeError(msg) from exc


def _html_alternative(message) -> str:
    """The ``text/html`` part of a multipart message, if it has one."""
    for content, mimetype in getattr(message, 'alternatives', []):
        if mimetype == 'text/html':
            return content
    return ''
