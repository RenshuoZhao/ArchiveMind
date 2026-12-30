"""Candidate exclusion and tamper detection; never commit or reset the workspace."""
import importlib.util
import json
from pathlib import Path

import pytest

_RELEASE_SCRIPT = Path(__file__).resolve().parents[3] / 'personnel-workflow/scripts/prepare_release_candidate.py'
if not _RELEASE_SCRIPT.is_file():
    pytest.skip("Optional private release candidate script not present in public checkout", allow_module_level=True)
spec = importlib.util.spec_from_file_location('release_candidate', _RELEASE_SCRIPT)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


@pytest.fixture
def candidate_source(tmp_path, monkeypatch):
    root = tmp_path / 'workspace'
    files = {'README.md': '根目录说明', release.JAVA + '/src/main/Example.java': 'class Example {}',
             release.AGENT + '/src/example.py': 'value = 1\n',
             release.AGENT + '/.env': 'do not copy this value',
             release.AGENT + '/privatecredentials/key.txt': 'do not copy this value'}
    for name, value in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding='utf-8')
    def git(_, *args):
        if args[0] == 'ls-files':
            return ('\0'.join(files) + '\0').encode()
        if args[0] == 'rev-parse':
            return ('a' * 40).encode()
        if args[0] == 'status':
            return ' M README.md\0?? personnel-workflow/src/main/Example.java\0'.encode()
        raise AssertionError(args)
    monkeypatch.setattr(release, 'git', git)
    return root, tmp_path / 'candidate'


def test_snapshot_excludes_credentials_and_preserves_source(candidate_source):
    root, output = candidate_source
    result = release.prepare(root, output)
    assert result['file_count'] == 3
    assert release.verify(output)['verified_source_files'] == 3
    assert not (output / 'source' / release.AGENT / '.env').exists()
    assert not (output / 'source' / release.AGENT / 'privatecredentials').exists()
    assert (root / release.AGENT / '.env').read_text() == 'do not copy this value'
    assert len(json.loads((output / 'changeset.json').read_text(encoding='utf-8'))) == 2


def test_existing_candidate_is_never_overwritten(candidate_source):
    root, output = candidate_source
    output.mkdir()
    marker = output / 'keep.txt'
    marker.write_text('keep')
    with pytest.raises(FileExistsError):
        release.prepare(root, output)
    assert marker.read_text() == 'keep'


@pytest.mark.parametrize('mutation', ['change', 'extra', 'missing', 'manifest'])
def test_snapshot_rejects_tampering(candidate_source, mutation):
    root, output = candidate_source
    release.prepare(root, output)
    target = output / 'source/README.md'
    if mutation == 'change':
        target.write_text('changed')
    elif mutation == 'extra':
        (output / 'source/extra.py').write_text('extra')
    elif mutation == 'missing':
        target.unlink()  # One fixture file, never a recursive delete.
    else:
        (output / 'source-manifest.json').write_text('{}')
    with pytest.raises((ValueError, FileNotFoundError)):
        release.verify(output)
