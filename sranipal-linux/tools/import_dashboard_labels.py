#!/usr/bin/env python3
"""Import verified 1.3.1.1 control labels from a private extracted SRanipal installer."""
import argparse
import json
import os
from pathlib import Path
import tempfile

from sranipal_linux.dashboard_locale import (
    AGE_KEYS, AGREEMENT_FIELDS, DASHBOARD_FIELDS, IMPORTABLE_LABELS, _catalog_path, _native_labels,
)
from verify_dashboard_locales import BUILDS, read_locale_assets


def extract_labels(root):
    locales = {}
    for app, (subdir, _, digest) in BUILDS.items():
        assets = read_locale_assets(root/'tools'/subdir/'resources.assets', digest)
        if set(assets) != set(_native_labels()):
            raise ValueError(f'Unexpected locales in the {app} resources')
        fields = AGREEMENT_FIELDS if app == 'agreement' else DASHBOARD_FIELDS
        for locale, document in assets.items():
            selection = locales.setdefault(locale, {})
            for key, source in fields.items():
                value = document[source]
                if not isinstance(value, str) or not value.strip() or len(value) > 1024:
                    raise ValueError(f'Unexpected {locale} value for {source}')
                selection[key] = value
            if app == 'dashboard':
                # FlowController concatenates prefix + number + singular/plural suffix.
                prefix = document['eye_dashboard_landing_time_prefix']
                for unit in AGE_KEYS:
                    selection['age_'+unit] = prefix+'{count}'+document['eye_dashboard_landing_'+unit+'_ago']
    if not all(set(words) == IMPORTABLE_LABELS for words in locales.values()):
        raise ValueError('Incomplete dashboard language import')
    return {'version':1, 'labels':locales}


def import_labels(root, destination):
    catalog = extract_labels(root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=destination.parent,
                                     prefix='.dashboard-labels-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(catalog, stream, indent=2, sort_keys=True, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary,destination)
        finally:
            temporary.unlink(missing_ok=True)
    return len(catalog['labels'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='Extracted SourceDir/SRanipal directory')
    parser.add_argument('--output', type=Path, default=_catalog_path(),
                        help='Destination (default: XDG user data directory, under sranipal-linux)')
    args = parser.parse_args()
    count = import_labels(args.root, args.output)
    print(f'Imported {len(IMPORTABLE_LABELS)} labels per locale for {count} locales into {args.output}')
