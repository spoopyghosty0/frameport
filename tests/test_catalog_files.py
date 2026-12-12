"""Every bundled catalog file parses (the loader skips broken files silently, so a typo would hide a game)."""
from pathlib import Path

import yaml

from frameport.recommend.catalog import CatalogEntry, catalog_dir


def test_every_catalog_file_parses():
    files = sorted((catalog_dir() / "games").glob("*.yaml"))
    assert files
    for f in files:
        d = yaml.safe_load(f.read_text(encoding="utf-8"))
        e = CatalogEntry.from_dict(d, "bundled")
        assert e.package == Path(f).stem, f


def test_entries_with_new_fields_name_the_app_they_need():
    """An older app skips an entry with a field it doesn't know; min_app names the app it needs (FIELD_MIN_APP)."""
    from frameport.recommend.catalog import needed_min_app

    for f in sorted((catalog_dir() / "games").glob("*.yaml")):
        d = yaml.safe_load(f.read_text(encoding="utf-8"))
        assert str(d.get("min_app") or "") == needed_min_app(d), f
