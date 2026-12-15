"""Hidden Unicode characters pasted into settings must not break WhatsApp."""

import os
import unittest
from unittest.mock import MagicMock, patch

from app.alerts import Detection, WhatsAppNotifier

PHONE_ID = "1234567890123456"
CONTACT = {"whatsapp_number": "919876543210"}
TRANSACTION = {"direction": "TEST", "amount": 0.0, "receiver": "demo"}


class HiddenCharacterTests(unittest.TestCase):
    def test_notifier_strips_invisible_marks_from_url_parts(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"messages":[{"id":"x"}]}'
        notifier = WhatsAppNotifier(
            access_token="\u2066token\u2069",
            phone_number_id="\u2066" + PHONE_ID + "\u2069",
        )
        with patch("app.alerts.urlopen", return_value=response) as urlopen:
            notifier.send_alert(1, TRANSACTION, Detection(0.0, "r", False), CONTACT)
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            f"https://graph.facebook.com/v21.0/{PHONE_ID}/messages",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer token")

    def test_config_strips_invisible_marks_from_environment(self):
        from app import _clean_env

        with patch.dict(os.environ, {"X_TEST": "\u2066 " + PHONE_ID + "\u2069\u200b"}):
            self.assertEqual(_clean_env("X_TEST"), PHONE_ID)


if __name__ == "__main__":
    unittest.main()
