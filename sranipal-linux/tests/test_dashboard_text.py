"""Render real dashboard textures offscreen with isolated labels and no VR runtime."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from sranipal_linux import dashboard_text
from sranipal_linux.calibration_dashboard import _render
from sranipal_linux.dashboard_locale import _ROUTES, load_dashboard_labels, steam_locale
from sranipal_linux.dashboard_settings import EyeSettings
from sranipal_linux.dashboard_settings_view import CALIBRATE_NOW, CONSENT, LEARN_MORE, render_settings
from sranipal_linux.dashboard_text import draw_text
from sranipal_linux.eye_agreement import run_agreement


class DashboardTextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, XDG_DATA_HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_all_supported_languages_fit_controls_and_disclosures(self):
        for token in _ROUTES:
            with self.subTest(token=token):
                locale = steam_locale(token)
                labels = load_dashboard_labels(locale)
                for page in ('landing', 'waiting', 'running', 'evaluation'):
                    frame = _render(page, labels['no_calibration'], standalone=True,
                                    locale=locale, labels=labels)
                    self.assertEqual(frame.shape, (486, 720, 4))
                render_settings(frame, 'agreement', detail=labels['browser_error'],
                                locale=locale, labels=labels)
                for left, top, right, bottom in ((46, 12, 674, 68), (46, 69, 674, 110),
                                                 (46, 111, 674, 155), LEARN_MORE,
                                                 (91, 219, 674, 286), (46, 402, 674, 478)):
                    self.assertTrue(np.any(frame[top:bottom, left:right, 0] != 29))
                self.assertTrue(np.all(frame[:, :, 3] == 255))

    def test_non_latin_glyphs_are_distinct_and_stay_in_the_given_rectangle(self):
        if not dashboard_text.has_text_shaping():
            self.skipTest('Pango is required to test localized glyphs')
        for language, word in (('ja', '視線'), ('zh-CN', '眼睛'), ('ko', '추적'), ('ru', 'гл')):
            images = []
            for char in word:
                frame = np.zeros((60, 60, 4), dtype=np.uint8)
                draw_text(frame, char, (10, 10, 50, 50), locale=language, size=26)
                images.append(frame[10:50, 10:50].copy())
                frame[10:50, 10:50] = 0
                self.assertFalse(np.any(frame))
            self.assertTrue(all(np.any(image) for image in images))
            self.assertFalse(np.array_equal(*images), language)

    def test_without_pango_japanese_profile_uses_english_controls_and_its_original_link(self):
        japanese, english = steam_locale('japanese'), steam_locale('english')
        settings = EyeSettings(self.root / 'user.ini')
        overlay, browser = Mock(), Mock(return_value=False)
        def click(box):
            point = box[:2]
            return [('down', point), ('up', point)]

        def clear_fonts():
            dashboard_text._fonts.cache_clear()
            dashboard_text._mask.cache_clear()
        clear_fonts()
        self.addCleanup(clear_fonts)
        with patch.object(dashboard_text.C, 'CDLL', side_effect=OSError('no Pango')):
            for page in ('landing', 'waiting', 'running', 'evaluation'):
                expected = _render(page, standalone=True, locale=english)
                np.testing.assert_array_equal(_render(page, standalone=True, locale=japanese), expected)

            labels = load_dashboard_labels(english)
            overlay.events.side_effect = [click(LEARN_MORE), click(CONSENT), click(CALIBRATE_NOW)]
            self.assertEqual(run_agreement(overlay, settings, locale=japanese, open_url=browser,
                                           sleep=lambda _: None), 0)
            normal, failed, checked = (call.args[0] for call in overlay.texture.call_args_list)
            for actual, state, error in ((normal, False, ''), (failed, False, labels['browser_error']),
                                         (checked, True, '')):
                expected = np.empty_like(actual)
                render_settings(expected, 'agreement', checked=state, detail=error, locale=english)
                np.testing.assert_array_equal(actual, expected)
            for top, bottom in ((12, 68), (69, 110), (111, 155), (219, 286)):
                self.assertTrue(np.any(normal[top:bottom, 91:674, 0] != 29))
            self.assertTrue(np.any(normal[402:] != failed[402:]))
            browser.assert_called_once_with(japanese.learn_more_url)
            overlay.show_dashboard.assert_called_once_with()
            self.assertEqual(settings.read().accepted, 1)

    def test_agreement_draws_the_selected_locale_and_browser_error(self):
        if not dashboard_text.has_text_shaping():
            self.skipTest('Pango is required to test localized UI text')
        locale = steam_locale('japanese')
        labels = load_dashboard_labels(locale)
        overlay = Mock()
        point = LEARN_MORE[:2]
        overlay.events.side_effect = [[('down', point), ('up', point)], [('quit', None)]]
        browser = Mock(return_value=False)
        settings = EyeSettings(self.root / 'settings.ini')

        self.assertEqual(run_agreement(overlay, settings, locale=locale,
                                       open_url=browser, sleep=lambda _: None), 1034)
        browser.assert_called_once_with(locale.learn_more_url)
        normal, failed = (call.args[0] for call in overlay.texture.call_args_list)
        expected = np.empty_like(normal)
        render_settings(expected, 'agreement', locale=locale, detail=labels['browser_error'])
        np.testing.assert_array_equal(failed, expected)
        np.testing.assert_array_equal(normal[:402], failed[:402])
        self.assertTrue(np.any(normal[402:] != failed[402:]))
        self.assertFalse(settings.path.exists())
