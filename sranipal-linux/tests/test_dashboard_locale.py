"""Steam client language selection uses disposable local profiles and never starts Steam."""
from functools import partial
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sranipal_linux.dashboard_locale import dashboard_locale, steam_locale
from sranipal_linux.dashboard_settings import EyeSettings
from sranipal_linux.dashboard_settings_view import LEARN_MORE
from sranipal_linux.eye_agreement import launch_agreement, run_agreement


def registry(steam_contents):
    return ('"Registry" { "HKCU" { "Software" { "Valve" { '
            '"Steamsteamglobal" { "language" "italian" } "Steam" { '
            + steam_contents + ' } } } } }')


class DashboardLocaleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.registry = self.home/'.steam/registry.vdf'
        self.registry.parent.mkdir()
        env = patch.dict(os.environ, HOME=temp.name, XDG_RUNTIME_DIR=temp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_all_18_routes_match_the_original_managed_replay(self):
        manifest = Path(__file__).resolve().parents[1]/'tests/fixtures/dashboard-locales.json'
        routes = json.loads(manifest.read_text())['agreement_routes']
        self.assertEqual(len(routes),18)
        for token,expected in routes.items():
            with self.subTest(token=token):
                self.registry.write_text(registry(f'"Language" "{token}"'))
                locale = dashboard_locale()
                self.assertEqual((locale.resource,locale.culture,locale.learn_more_url),
                                 (expected['resource'],expected['culture'],expected['url']))

    def test_partial_or_unrecognized_values_fall_back_to_english_without_using_os_locale(self):
        with patch.dict(os.environ,LANGUAGE='de',LANG='de_DE.UTF-8'):
            self.assertEqual(dashboard_locale(),steam_locale('english'))
            for text in (registry(''),registry('"language" "GERMAN"'),registry('"language" "de"'),
                         registry('"language" "japanese "'),registry('"language" "portuguese"'),
                         registry(r'"language" "ge\rman"'),registry('"language" "https://example.org"'),
                         registry('"language" "german"')+'{',registry('"language" "german"')[:-1],
                         registry('"language" "german"')+'"unfinished',registry('"language" "\0"')):
                with self.subTest(text=text):
                    self.registry.write_text(text)
                    self.assertEqual(dashboard_locale(),steam_locale('english'))

    def test_nested_decoys_comments_and_escaped_quoted_values(self):
        self.registry.write_text(registry(
            r'"other" "Text with \"quotes\", \\ braces } and // comments in a string"'+'\n'
            '// "language" "italian"\n"Apps" { "language" "spanish" } \n'
            '"language" "latam" "Language" "russian"'))
        self.assertEqual(dashboard_locale(),steam_locale('latam'))

    def test_flatpak_when_native_profile_absent_and_bounded_invalid_files(self):
        flat = self.home/'.var/app/com.valvesoftware.Steam/.steam/registry.vdf'
        flat.parent.mkdir(parents=True)
        flat.write_text(registry('"language" "danish"'))
        self.assertEqual(dashboard_locale(),steam_locale('danish'))
        self.registry.write_bytes(b'\xff'*2)
        self.assertEqual(dashboard_locale(),steam_locale('english'))
        self.registry.write_bytes(b' '*(1024*1024+1))
        self.assertEqual(dashboard_locale(),steam_locale('english'))
        self.registry.unlink()
        os.mkfifo(self.registry)
        self.assertEqual(dashboard_locale(),steam_locale('english'))

    def test_actual_agreement_opens_only_selected_htc_route_after_a_click(self):
        self.registry.write_text(registry('"language" "japanese"'))
        fake_overlay = Mock()
        point = LEARN_MORE[:2]
        fake_overlay.events.side_effect = [(), (('down',point),('up',point)), (('quit',None),)]
        browser = Mock(return_value=True)
        def tick(_):
            if fake_overlay.events.call_count==1:
                browser.assert_not_called()
        with patch('sranipal_linux.openxr_dashboard.OpenXRDashboardOverlay',return_value=fake_overlay), \
                patch('sranipal_linux.eye_agreement.run_agreement',partial(run_agreement,open_url=browser,sleep=tick)):
            status = launch_agreement(EyeSettings(self.home/'test.ini'),None,backend='openxr')
        self.assertEqual(status,1034)
        browser.assert_called_once_with('https://www.htc.com/jp/terms/learn-more/')
