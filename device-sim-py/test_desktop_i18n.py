import os
import unittest
from unittest import mock

import desktop_i18n


class DesktopLanguageTests(unittest.TestCase):
    def test_windows_uses_display_language_instead_of_regional_locale(self):
        windows = mock.Mock()
        get_language = windows.kernel32.GetUserDefaultUILanguage
        get_language.side_effect = [0x0409, 0x0804, 0x0404]
        with mock.patch.object(desktop_i18n.sys, "platform", "win32"), \
                mock.patch.object(desktop_i18n.ctypes, "windll", windows, create=True), \
                mock.patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}, clear=True):
            self.assertEqual(desktop_i18n.desktop_language(), "en")
            self.assertEqual(desktop_i18n.desktop_language(), "zh")
            self.assertEqual(desktop_i18n.desktop_language(), "zh")

    def test_macos_uses_preferred_display_language(self):
        with mock.patch.object(desktop_i18n.sys, "platform", "darwin"), \
                mock.patch.object(desktop_i18n, "_macos_language",
                                  side_effect=["zh-Hant-TW", "en-GB", "ja-JP"]), \
                mock.patch.dict(os.environ, {"LANG": "en_US.UTF-8"}, clear=True):
            self.assertEqual(desktop_i18n.desktop_language(), "zh")
            self.assertEqual(desktop_i18n.desktop_language(), "en")
            self.assertEqual(desktop_i18n.desktop_language(), "en")

    def test_linux_honors_message_locale_and_english_fallback(self):
        with mock.patch.object(desktop_i18n.sys, "platform", "linux"):
            for environment, expected in (
                ({"LC_MESSAGES": "zh_CN.UTF-8", "LANG": "en_US.UTF-8"}, "zh"),
                ({"LC_ALL": "C.UTF-8", "LC_MESSAGES": "zh_CN.UTF-8"}, "en"),
                ({}, "en"),
            ):
                with self.subTest(environment=environment), \
                        mock.patch.dict(os.environ, environment, clear=True):
                    self.assertEqual(desktop_i18n.desktop_language(), expected)

    def test_translation_keeps_inserted_values_unchanged(self):
        message = "{title}\n音频　{audio}\n视频　{video}"
        values = {"title": "Media", "audio": "麦克风.pcm", "video": "{my-video}.h264"}
        self.assertEqual(desktop_i18n.translator("zh")(message, **values),
                         "Media\n音频　麦克风.pcm\n视频　{my-video}.h264")
        self.assertEqual(desktop_i18n.translator("en")(message, **values),
                         "Media\nAudio  麦克风.pcm\nVideo  {my-video}.h264")
