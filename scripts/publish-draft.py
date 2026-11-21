#!/usr/bin/env python3
"""Find, create, fill and check the current version's GitHub draft release.

Never publishes a release and never creates a tag: publishing the draft creates the tag.
An existing draft keeps its title and notes; only its assets and target commit follow main.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SUMS = 'SHA256SUMS'


class GitHub:
    def __init__(self, repository, token, api_url='https://api.github.com'):
        self.repository = repository
        self.token = token
        self.api_url = api_url.rstrip('/')

    def request(self, method, path, data=None, *, upload=None):
        url = path if path.startswith('https://') else self.api_url + '/repos/' + self.repository + path
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
                   'X-GitHub-Api-Version': '2022-11-28'}
        if upload is not None:
            payload = upload.read_bytes()
            headers['Content-Type'] = 'application/octet-stream'
        else:
            payload = json.dumps(data).encode() if data is not None else None
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise RuntimeError(f'GitHub {method} request failed: HTTP {error.code}') from None

    def pages(self, path):
        page = 1
        while True:
            rows = self.request('GET', path + f'?per_page=100&page={page}')
            if not isinstance(rows, list):
                raise RuntimeError('GitHub did not return a list')
            yield from rows
            if len(rows) < 100:
                break
            page += 1


def check_inputs(version, sha):
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version) or not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ValueError('Invalid release version or commit')
    return 'v' + version


def expected_assets(version, root=ROOT):
    return [x['name'].replace('{version}', version) for x in json.loads((root / 'scripts/release-assets.json').read_text())]


def collect_artifacts(directory, expected):
    files = {}
    for path in directory.rglob('*'):
        if not path.is_file() or path == directory / SUMS:
            continue
        if path.is_symlink() or path.name in files:
            raise ValueError('Distribution contains symlinks or duplicate filenames')
        if path.stat().st_size == 0:
            raise ValueError('Distribution contains an empty file')
        files[path.name] = path
    if set(files) != set(expected):
        missing = sorted(set(expected) - set(files))
        extra = sorted(set(files) - set(expected))
        raise ValueError(f'Distribution mismatch: missing={missing}, unexpected={extra}')
    sums = directory / SUMS
    sums.write_text(''.join(hashlib.sha256(files[name].read_bytes()).hexdigest() + '  ' + name + '\n'
                            for name in sorted(files)))
    files[SUMS] = sums
    return files


def release_notes(version, sha, root=ROOT):
    template = (root / 'scripts/release-notes.md').read_text().strip()
    return template.replace('{version}', version).replace('{short_sha}', sha[:7])


def require_draft(github, release_id):
    current = github.request('GET', f'/releases/{release_id}')
    if not current or current.get('draft') is not True:
        raise RuntimeError('Release is no longer a draft; refusing further mutations')
    return current


def find(github, version, sha, ref):
    tag = check_inputs(version, sha)
    if ref != 'refs/heads/main':
        raise ValueError('Draft releases are built only from main')
    head = github.request('GET', '/git/ref/heads/main')
    if not head or head['object']['sha'] != sha:
        raise RuntimeError('A newer commit exists; its run updates the draft')
    matches = [r for r in github.pages('/releases') if r['tag_name'] == tag]
    if any(r.get('draft') is not True for r in matches):
        return 'none', None
    if github.request('GET', '/git/ref/tags/' + tag):
        raise RuntimeError(f'Tag {tag} exists without a published release')
    if len(matches) > 1:
        raise RuntimeError(f'Several drafts are named {tag}; delete all but one')
    return ('update', matches[0]['id']) if matches else ('create', None)


def create(github, version, sha, notes):
    tag = check_inputs(version, sha)
    release = github.request('POST', '/releases', {
        'tag_name': tag, 'target_commitish': sha, 'name': 'libvpn ' + tag, 'body': notes,
        'draft': True, 'prerelease': False, 'make_latest': 'false'})
    if not release or release.get('draft') is not True:
        raise RuntimeError('GitHub did not create a draft release')
    return release['id']


def upload(github, release_id, version, sha, files):
    tag = check_inputs(version, sha)
    release = require_draft(github, release_id)
    current = {a['name']: a for a in github.pages(f'/releases/{release_id}/assets')}
    for name, path in sorted(files.items()):
        if name in current:
            require_draft(github, release_id)
            github.request('DELETE', f'/releases/assets/{current[name]["id"]}')
        require_draft(github, release_id)
        url = release['upload_url'].split('{', 1)[0] + '?name=' + urllib.parse.quote(name)
        asset = github.request('POST', url, upload=path)
        digest = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
        if not asset or asset.get('size') != path.stat().st_size or asset.get('digest', digest) != digest:
            raise RuntimeError('Uploaded asset verification failed: ' + name)
    for name, asset in sorted(current.items()):
        if name not in files:
            require_draft(github, release_id)
            github.request('DELETE', f'/releases/assets/{asset["id"]}')
    require_draft(github, release_id)
    # Only the target follows main; the title and notes stay as the owner left them. A draft
    # PATCH without tag_name loses its tag (GitHub renames it untagged-...), so always resend it.
    updated = github.request('PATCH', f'/releases/{release_id}', {'tag_name': tag, 'target_commitish': sha})
    if not updated or updated.get('draft') is not True or updated.get('tag_name') != tag:
        raise RuntimeError('Release is no longer a draft of ' + tag)


def check(github, release_id, version, sha, files):
    tag = check_inputs(version, sha)
    release = github.request('GET', f'/releases/{release_id}')
    if (not release or release.get('draft') is not True or release.get('tag_name') != tag
            or release.get('target_commitish') != sha):
        raise RuntimeError(f'Release is not the {tag} draft of this commit')
    remote = {a['name']: (a['size'], a['state']) for a in github.pages(f'/releases/{release_id}/assets')}
    local = {name: (path.stat().st_size, 'uploaded') for name, path in files.items()}
    if remote != local:
        raise RuntimeError('GitHub release assets differ from the distribution')
    return release


def write(variable, line):
    target = os.environ.get(variable)
    if target:
        with open(target, 'a') as output:
            output.write(line + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('find', 'create', 'upload', 'check'))
    parser.add_argument('directory', nargs='?', type=Path, default=Path('artifacts'))
    args = parser.parse_args()
    version = os.environ.get('RELEASE_VERSION') or (ROOT / 'VERSION').read_text().strip()
    sha = os.environ['GITHUB_SHA']
    files = collect_artifacts(args.directory, expected_assets(version))
    github = GitHub(os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'])
    if args.action == 'find':
        action, release_id = find(github, version, sha, os.environ['GITHUB_REF'])
        if action == 'none':
            print(f'::notice::v{version} is already published; bump VERSION to release this commit')
        write('GITHUB_OUTPUT', 'action=' + action)
        if release_id:
            write('GITHUB_ENV', f'RELEASE_ID={release_id}')
        print(f'v{version}: {action}')
    elif args.action == 'create':
        release_id = create(github, version, sha, release_notes(version, sha))
        write('GITHUB_ENV', f'RELEASE_ID={release_id}')
        print(f'Created draft v{version} ({release_id}) at {sha}')
    elif args.action == 'upload':
        upload(github, int(os.environ['RELEASE_ID']), version, sha, files)
        print(f'Uploaded {len(files)} assets to draft v{version}')
    else:
        release = check(github, int(os.environ['RELEASE_ID']), version, sha, files)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as output:
                output.write(f"### [{release['name']}]({release['html_url']}) · draft at {sha[:7]}\n\n")
                output.write('| Asset | Bytes |\n| --- | ---: |\n')
                for name, path in sorted(files.items()):
                    output.write(f'| {name} | {path.stat().st_size} |\n')
        print(f'Draft v{version} at {sha}: {len(files)} assets')


if __name__ == '__main__':
    main()
