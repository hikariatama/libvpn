import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('publish_draft', Path(__file__).with_name('publish-draft.py'))
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
SHA = 'a' * 40
MAIN = 'refs/heads/main'


class FakeGitHub:
    def __init__(self, *, releases=None, head=SHA, tag=None, assets=None):
        self.repository = 'hikariatama/libvpn'
        self.releases = releases if releases is not None else []
        self.head = head
        self.tag = tag
        self.assets = list(assets or [])
        self.mutations = []

    def pages(self, path):
        return iter(list(self.releases) if path == '/releases' else list(self.assets))

    def request(self, method, path, data=None, *, upload=None):
        if method == 'GET':
            if path == '/git/ref/heads/main':
                return {'object': {'sha': self.head, 'type': 'commit'}}
            if path.startswith('/git/ref/tags/'):
                return {'object': {'sha': self.tag, 'type': 'commit'}} if self.tag else None
            if path.startswith('/releases/'):
                return next((r for r in self.releases if f'/releases/{r["id"]}' == path), None)
            raise AssertionError(path)
        self.mutations.append((method, path, data))
        if method == 'DELETE':
            self.assets = [a for a in self.assets if f'/releases/assets/{a["id"]}' != path]
            return None
        if upload is not None:
            asset = {'id': 100 + len(self.mutations), 'name': upload.name, 'size': upload.stat().st_size,
                     'state': 'uploaded', 'digest': 'sha256:' + hashlib.sha256(upload.read_bytes()).hexdigest()}
            self.assets.append(asset)
            return asset
        if method == 'POST' and path == '/releases':
            created = dict(data, id=7, html_url='https://github.invalid/7', upload_url='https://uploads.github.invalid/7/assets{?name}')
            self.releases.append(created)
            return created
        if method == 'PATCH':
            current = self.request('GET', path)
            if current['draft'] and 'tag_name' not in data:
                current['tag_name'] = 'untagged-0123456789abcdef'
            current.update(data)
            return current
        raise AssertionError((method, path))


def draft(**fields):
    value = {'id': 1, 'tag_name': 'v0.0.3', 'name': 'libvpn v0.0.3', 'body': 'Edited by the owner', 'draft': True,
             'target_commitish': 'b' * 40, 'html_url': 'https://github.invalid/1',
             'upload_url': 'https://uploads.github.invalid/1/assets{?name}'}
    value.update(fields)
    return value


def artifacts(root, names=('app.dmg',)):
    for name in names:
        (Path(root) / name).write_bytes(b'verified build of ' + name.encode())
    return release.collect_artifacts(Path(root), list(names))


class FindTests(unittest.TestCase):
    def test_first_build_of_a_version_creates_a_draft(self):
        self.assertEqual(release.find(FakeGitHub(), '0.0.3', SHA, MAIN), ('create', None))

    def test_existing_draft_is_updated(self):
        self.assertEqual(release.find(FakeGitHub(releases=[draft()]), '0.0.3', SHA, MAIN), ('update', 1))

    def test_published_version_only_reports(self):
        github = FakeGitHub(releases=[draft(draft=False)], tag=SHA)
        self.assertEqual(release.find(github, '0.0.3', SHA, MAIN), ('none', None))
        self.assertEqual(github.mutations, [])

    def test_tag_without_published_release_is_an_error(self):
        for releases in ([], [draft()]):
            with self.assertRaisesRegex(RuntimeError, 'without a published release'):
                release.find(FakeGitHub(releases=releases, tag=SHA), '0.0.3', SHA, MAIN)

    def test_several_drafts_are_an_error(self):
        with self.assertRaisesRegex(RuntimeError, 'Several drafts'):
            release.find(FakeGitHub(releases=[draft(), draft(id=2)]), '0.0.3', SHA, MAIN)

    def test_stale_build_and_other_refs_are_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'newer commit'):
            release.find(FakeGitHub(head='b' * 40), '0.0.3', SHA, MAIN)
        with self.assertRaises(ValueError):
            release.find(FakeGitHub(), '0.0.3', SHA, 'refs/tags/v0.0.3')
        with self.assertRaises(ValueError):
            release.find(FakeGitHub(), 'v0.0.3', SHA, MAIN)


class DraftTests(unittest.TestCase):
    def test_missing_package_fails_before_publishing(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                release.collect_artifacts(Path(root), ['missing.zip'])

    def test_checksums_are_regenerated_on_every_step(self):
        with tempfile.TemporaryDirectory() as root:
            first = artifacts(root)
            second = release.collect_artifacts(Path(root), ['app.dmg'])
            self.assertEqual(set(second), {'app.dmg', 'SHA256SUMS'})
            self.assertEqual(first['SHA256SUMS'].read_text(), second['SHA256SUMS'].read_text())

    def test_new_draft_has_standard_title_notes_and_no_tag(self):
        github = FakeGitHub()
        notes = release.release_notes('0.0.3', SHA)
        with tempfile.TemporaryDirectory() as root:
            files = artifacts(root)
            release_id = release.create(github, '0.0.3', SHA, notes)
            release.upload(github, release_id, '0.0.3', SHA, files)
            checked = release.check(github, release_id, '0.0.3', SHA, files)
        self.assertTrue(checked['draft'])
        self.assertEqual(checked['name'], 'libvpn v0.0.3')
        self.assertEqual((checked['tag_name'], checked['target_commitish']), ('v0.0.3', SHA))
        self.assertTrue(notes.startswith('libvpn v0.0.3, built from aaaaaaa on main.'))
        self.assertIn('libvpn-0.0.3-macos-arm64.dmg — Apple silicon', notes)
        self.assertNotIn('{', notes)
        self.assertFalse(any('/git/refs' in path for _, path, _ in github.mutations))
        self.assertEqual({a['name'] for a in github.assets}, {'app.dmg', 'SHA256SUMS'})

    def test_existing_draft_keeps_title_and_notes_and_drops_stale_assets(self):
        github = FakeGitHub(releases=[draft()], assets=[{'id': 2, 'name': 'stale.zip', 'size': 1, 'state': 'uploaded'},
                                                         {'id': 3, 'name': 'app.dmg', 'size': 1, 'state': 'uploaded'}])
        with tempfile.TemporaryDirectory() as root:
            files = artifacts(root)
            release.upload(github, 1, '0.0.3', SHA, files)
            checked = release.check(github, 1, '0.0.3', SHA, files)
        self.assertEqual((checked['name'], checked['body']), ('libvpn v0.0.3', 'Edited by the owner'))
        self.assertEqual(checked['target_commitish'], SHA)
        self.assertEqual({a['name'] for a in github.assets}, {'app.dmg', 'SHA256SUMS'})
        self.assertEqual(checked['tag_name'], 'v0.0.3')
        self.assertIn(('PATCH', '/releases/1', {'tag_name': 'v0.0.3', 'target_commitish': SHA}), github.mutations)
        self.assertEqual(release.find(github, '0.0.3', SHA, MAIN), ('update', 1))

    def test_concurrent_publication_stops_before_asset_replacement(self):
        github = FakeGitHub(releases=[draft(draft=False)])
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(RuntimeError, 'no longer a draft'):
                release.upload(github, 1, '0.0.3', SHA, artifacts(root))
        self.assertEqual(github.mutations, [])

    def test_check_rejects_an_untagged_draft(self):
        github = FakeGitHub(releases=[draft(tag_name='untagged-0123456789abcdef', target_commitish=SHA)])
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(RuntimeError, 'v0.0.3 draft'):
                release.check(github, 1, '0.0.3', SHA, artifacts(root))

    def test_check_rejects_a_different_asset_list(self):
        github = FakeGitHub(releases=[draft(target_commitish=SHA)], assets=[{'id': 2, 'name': 'app.dmg', 'size': 1, 'state': 'uploaded'}])
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(RuntimeError, 'differ'):
                release.check(github, 1, '0.0.3', SHA, artifacts(root))


class AssetNameTests(unittest.TestCase):
    def test_assets_follow_the_release_standard(self):
        names = release.expected_assets('0.0.3')
        for arch in ('arm64', 'x86_64'):
            for ext in ('dmg', 'zip', 'json', 'sha256'):
                self.assertIn(f'libvpn-0.0.3-macos-{arch}.{ext}', names)
        self.assertEqual(len(names), 8)


if __name__ == '__main__':
    unittest.main()
