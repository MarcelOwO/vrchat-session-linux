from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import stat
from string import Formatter
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.dashboard_locale import (
    AGE_KEYS, AGREEMENT_FIELDS, DASHBOARD_FIELDS, DashboardLocale, IMPORTABLE_LABELS,
    _catalog_path, load_dashboard_labels, localized_calibration_age, steam_locale,
)


ROOT = Path(__file__).resolve().parents[1]
REFERENCE = Path(os.environ["SRANIPAL_ASSET_DIR"]) if os.getenv("SRANIPAL_ASSET_DIR") else None


class LabelCatalogTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.home = Path(private.name)
        env = patch.dict(os.environ, XDG_DATA_HOME=private.name, HOME=private.name)
        env.start()
        self.addCleanup(env.stop)
        evidence = json.loads((ROOT/'tests/fixtures/dashboard-locales.json').read_text())
        self.locales = [steam_locale(token) for token in evidence['agreement_routes']]

    def test_all_native_labels_and_template_arguments_cover_all_windows_locales(self):
        self.assertEqual(len(self.locales),18)
        english = load_dashboard_labels(steam_locale('english'))
        self.assertEqual(len(english),30)
        fmt = Formatter()
        for locale in self.locales:
            with self.subTest(locale=locale.resource):
                labels = load_dashboard_labels(locale)
                self.assertEqual(set(labels),set(english))
                for key,value in labels.items():
                    self.assertTrue(value.strip())
                    fields = [f for _,f,_,_ in fmt.parse(value) if f is not None]
                    want = (['count'] if key.startswith('age_') else
                            ['error'] if key in ('setup_error','save_error') else
                            ['status'] if key in ('calibration_result','eye_error') else [])
                    self.assertEqual(fields,want,key)
                if locale.resource!='en':
                    for key in ('data_notice','image_notice','consent','learn_more','look_at_targets'):
                        self.assertNotEqual(labels[key],english[key],key)
        self.assertEqual(load_dashboard_labels(DashboardLocale('unknown','unknown','')),english)

    def test_relative_times_and_old_datetime_use_selected_labels(self):
        now = datetime(2026,7,9,22,5)
        labels = load_dashboard_labels(steam_locale('german'))
        for delta,value in [(timedelta(seconds=-5),'vor 1 Minute'),(timedelta(minutes=15),'vor 15 Minuten'),
                            (timedelta(hours=1),'vor 1 Stunde'),(timedelta(days=7),'vor 7 Tagen'),
                            (timedelta(days=8),'01.07.2026 22:05')]:
            self.assertEqual(localized_calibration_age(now-delta,now,labels),value)

    def test_absolute_history_uses_steam_culture_instead_of_process_locale(self):
        when = datetime(2026,7,3,13,8)
        now = when + timedelta(days=9)
        for token,expected in (('english','7/3/2026 1:08 PM'),('latam','3/7/2026 1:08 p.m.'),
                               ('koreana','2026. 7. 3. 오후 1:08'),('tchinese','2026/7/3 下午1:08'),
                               ('finnish','3.7.2026 13.08')):
            with self.subTest(token=token):
                self.assertEqual(localized_calibration_age(when,now,load_dashboard_labels(steam_locale(token))),expected)

    def test_optional_import_overrides_only_matching_allowed_control_strings(self):
        french = steam_locale('french')
        words = load_dashboard_labels(french)
        catalog = _catalog_path()
        catalog.parent.mkdir()
        fake = {'fr':{'calibrate':'Sample label','consent':'invalid replacement','data_notice':'invalid replacement',
                      'age_minutes':'dans {count} unités','test':None,'learn_more':'x'*1025}}
        catalog.write_text(json.dumps({'version':1,'labels':fake}))
        selected = load_dashboard_labels(french)
        self.assertEqual(selected['calibrate'],'Sample label')
        self.assertEqual(selected['age_minutes'],'dans {count} unités')
        for key in ('consent','data_notice','test','learn_more'):
            self.assertEqual(selected[key],words[key])
        self.assertNotEqual(load_dashboard_labels(steam_locale('dutch'))['calibrate'],'Sample label')
        for broken in (b'{',b' '*1048577,b'\xff',b'{"version":7}',b'{"version":1,"labels":[]}'):
            catalog.write_bytes(broken)
            self.assertEqual(load_dashboard_labels(french),words)
        catalog.unlink()
        os.mkfifo(catalog)
        self.assertEqual(load_dashboard_labels(french),words)

    @unittest.skipUnless(REFERENCE and REFERENCE.is_dir(),'Private extracted 1.3.1.1 resources required')
    def test_offline_import_exact_fields_and_failed_replacement_preserves_prior_catalog(self):
        import sys
        with patch.object(sys,'path',[str(ROOT/'tools'),*sys.path]):
            from import_dashboard_labels import import_labels
            from verify_dashboard_locales import BUILDS, read_locale_assets
        catalog = _catalog_path()
        self.assertEqual(import_labels(REFERENCE,catalog),18)
        self.assertEqual(stat.S_IMODE(catalog.stat().st_mode),0o600)
        contents = catalog.read_bytes()
        with self.assertRaises(FileNotFoundError):
            import_labels(self.home/'missing',catalog)
        self.assertEqual(catalog.read_bytes(),contents)
        stored = json.loads(contents)['labels']
        for app,(subdir,_,digest) in BUILDS.items():
            resources = read_locale_assets(REFERENCE/'tools'/subdir/'resources.assets',digest)
            for locale in self.locales:
                original = resources[locale.resource]
                actual = load_dashboard_labels(locale)
                self.assertEqual(set(stored[locale.resource]), IMPORTABLE_LABELS)
                mapping = DASHBOARD_FIELDS if app == 'dashboard' else AGREEMENT_FIELDS
                for key,asset_key in mapping.items():
                    self.assertEqual(actual[key],original[asset_key])
                if app == 'dashboard':
                    for unit in AGE_KEYS:
                        prefix=original['eye_dashboard_landing_time_prefix']
                        suffix=original['eye_dashboard_landing_'+unit+'_ago']
                        self.assertEqual(actual['age_'+unit],prefix+'{count}'+suffix)
                for key in ('eye_eula_direction','eye_eula_learn_checkbox_label'):
                    self.assertNotIn(original[key], stored[locale.resource].values())
