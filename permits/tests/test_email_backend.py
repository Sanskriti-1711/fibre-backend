"""The HTTPS transport that carries permit mail off Render's free plan.

Render blocks outbound SMTP on the free tier, so the deployed sender posts to
Resend's API instead. Two properties are worth pinning down: the message really
becomes a JSON request on port 443, and a refusal raises so
``PermitNotification`` records a failure rather than a false "sent".
"""

from __future__ import annotations

import io
import json
from unittest import mock
from urllib.error import HTTPError

from django.core.mail import EmailMultiAlternatives
from django.test import SimpleTestCase, override_settings

from config.email_backend import ResendEmailBackend


def _message() -> EmailMultiAlternatives:
    message = EmailMultiAlternatives(
        subject='[Permits] 1 application sent for approval',
        body='plain body',
        from_email='onboarding@resend.dev',
        to=['reviewer@example.com'],
    )
    message.attach_alternative('<p>html body</p>', 'text/html')
    return message


@override_settings(RESEND_API_KEY='re_test_key', EMAIL_TIMEOUT=5)
class ResendBackendTests(SimpleTestCase):
    def test_it_posts_the_message_to_the_https_api(self):
        with mock.patch('urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.status = 200

            sent = ResendEmailBackend().send_messages([_message()])

        self.assertEqual(sent, 1)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, 'https://api.resend.com/emails')
        self.assertEqual(request.get_header('Authorization'), 'Bearer re_test_key')
        payload = json.loads(request.data)
        self.assertEqual(payload['to'], ['reviewer@example.com'])
        self.assertEqual(payload['subject'], '[Permits] 1 application sent for approval')
        self.assertEqual(payload['text'], 'plain body')
        self.assertEqual(payload['html'], '<p>html body</p>')
        self.assertEqual(urlopen.call_args.kwargs['timeout'], 5)

    def test_a_refusal_raises_so_the_delivery_log_records_it(self):
        refusal = HTTPError(
            'https://api.resend.com/emails',
            401,
            'Unauthorized',
            {},
            io.BytesIO(b'{"message":"API key is invalid"}'),
        )

        with mock.patch('urllib.request.urlopen', side_effect=refusal):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 401'):
                ResendEmailBackend().send_messages([_message()])

    @override_settings(RESEND_API_KEY='')
    def test_a_missing_key_fails_loudly_instead_of_pretending(self):
        with self.assertRaisesRegex(RuntimeError, 'RESEND_API_KEY'):
            ResendEmailBackend().send_messages([_message()])
