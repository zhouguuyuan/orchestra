"""Retired entrypoints no longer discover old directories or generate services."""
import runpy

from orchestra import switcher


def test_import_retired_switcher_does_not_create_legacy_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('PRAXISMESH_GATEWAY_HOME', str(tmp_path / 'legacy'))
    namespace = runpy.run_path(switcher.__file__)
    assert 'generate_service_unit' not in namespace
    assert not list(tmp_path.iterdir())
