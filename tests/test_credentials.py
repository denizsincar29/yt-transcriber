import os
import unittest
from unittest.mock import patch

from yt_transcriber.credentials import ACCOUNT, SERVICE, load_api_key, save_api_key


class CredentialTests(unittest.TestCase):
    def test_environment_overrides_storage(self):
        with (
            patch.dict(os.environ, {"DEEPGRAM_API_KEY": " env-test "}),
            patch("yt_transcriber.credentials.keyring.get_password") as get,
        ):
            self.assertEqual(load_api_key(), ("env-test", "environment"))
            get.assert_not_called()

    def test_saved_key(self):
        with (
            patch.dict(os.environ, {"DEEPGRAM_API_KEY": ""}),
            patch("yt_transcriber.credentials.keyring.get_password", return_value="stored-test") as get,
        ):
            self.assertEqual(load_api_key(), ("stored-test", "stored"))
            get.assert_called_once_with(SERVICE, ACCOUNT)

    def test_saved_key_verified(self):
        with (
            patch("yt_transcriber.credentials.keyring.set_password") as set_,
            patch("yt_transcriber.credentials.keyring.get_password", return_value="test"),
        ):
            self.assertTrue(save_api_key("test"))
            set_.assert_called_once_with(SERVICE, ACCOUNT, "test")

    def test_backend_no_op_is_failure(self):
        with (
            patch("yt_transcriber.credentials.keyring.set_password"),
            patch("yt_transcriber.credentials.keyring.get_password", return_value=None),
        ):
            self.assertFalse(save_api_key("test"))

    def test_backend_unavailable(self):
        with (
            patch.dict(os.environ, {"DEEPGRAM_API_KEY": ""}),
            patch("yt_transcriber.credentials.keyring.get_password", side_effect=RuntimeError),
            patch("yt_transcriber.credentials.keyring.set_password", side_effect=RuntimeError),
        ):
            self.assertEqual(load_api_key(), ("", ""))
            self.assertFalse(save_api_key("test"))
