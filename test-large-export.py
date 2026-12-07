"""Reproduce Windows argument limits and verify 481-file snapshot export using real Git."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


HOME = Path(__file__).resolve().parent


def git(repo, *arguments):
    return subprocess.check_output(['git', '-C', str(repo), *arguments])


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(reproduce):
    powershell = shutil.which('pwsh')
    with tempfile.TemporaryDirectory(prefix='batch-long-') as temporary:
        root = Path(temporary)
        repo = root / 'repo'
        repo.mkdir()
        runtime = root / 'runtime'
        runtime.mkdir()
        script = runtime / 'Review-CodexBatch.ps1'
        shutil.copyfile(HOME / 'Review-CodexBatch.ps1', script)
        git(repo, 'init', '-q')
        names = [f'src/services/VeryLongReviewSourceFile_{index:04d}_' + 'x' * 60 + '.java' for index in range(480)]
        names[0] = 'src/services/中文 space ' + 'y' * 65 + '.java'
        before, after = {}, {}
        for index, name in enumerate(names):
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            content = f'// before {index}\r\n'.encode()
            before[name] = content
            path.write_bytes(content)
        git(repo, 'add', '.')
        git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'baseline')
        index_hash = sha(repo / '.git' / 'index')

        def snapshot(action):
            return subprocess.run([powershell, '-NoProfile', '-NonInteractive', '-File', str(script),
                                   action, str(repo), 'large-export'], capture_output=True, timeout=180)

        assert snapshot('Start').returncode == 0
        for index, name in enumerate(names[:-1]):
            content = f'// after {index}\r\n'.encode()
            after[name] = content
            (repo / name).write_bytes(content)
        (repo / names[-1]).unlink()
        added = 'src/services/New Binary Fixture.bin'
        after[added] = bytes(range(256)) * 4
        (repo / added).write_bytes(after[added])
        filenames = sorted(set(before) | set(after))
        assert len(filenames) == 481
        length = sum(len(name) + 3 for name in filenames)
        result = snapshot('Finish')
        folder = runtime / 'review-batches' / 'large-export'
        if reproduce:
            assert not (folder / 'review.json').exists(), 'Legacy export unexpectedly succeeded'
            assert result.returncode != 0
            print(f'REPRODUCED: 481 changed paths, approximately {length} command-line characters; legacy export failed.')
            print(result.stderr.decode('utf-8', errors='replace')[-1200:])
            return
        assert result.returncode == 0, result.stderr.decode('utf-8', errors='replace')
        manifest = json.loads((folder / 'review.json').read_text(encoding='utf-8-sig'))
        assert set(manifest['Files']) == set(filenames)
        # Check every exported byte against Git's actual blobs, including CRLF normalization and binary data.
        env = dict(__import__('os').environ,
                   GIT_OBJECT_DIRECTORY=str(folder / 'objects'),
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=str(repo / '.git' / 'objects'))
        for side, expected, tree in [('before', before, manifest['Baseline']), ('after', after, manifest['End'])]:
            for name in filenames:
                path = folder / side / name
                if name not in expected:
                    assert not path.exists(), path
                    continue
                blob = subprocess.check_output(['git', '-C', str(repo), 'cat-file', 'blob', f'{tree}:{name}'], env=env)
                assert path.read_bytes().replace(b'\r\n', b'\n') == blob.replace(b'\r\n', b'\n'), path
        assert (folder / 'after' / added).read_bytes() == after[added]
        assert sha(repo / '.git' / 'index') == index_hash
        assert not (repo / names[-1]).exists()
        for name, content in after.items():
            assert (repo / name).read_bytes() == content
        print(f'PASS: 481 changed paths ({length} legacy argument characters), Unicode/spaces, file add/delete, '
              'binary bytes, both snapshots, unchanged original index and source files.')


def run_retry():
    with tempfile.TemporaryDirectory(prefix='batch-retry-') as temporary:
        root = Path(temporary)
        repo, runtime = root / 'repo', root / 'runtime'
        repo.mkdir()
        runtime.mkdir()
        script = runtime / 'Review-CodexBatch.ps1'
        shutil.copyfile(HOME / 'Review-CodexBatch.ps1', script)
        signature = 'function Export-ReviewTree([string]$Tree, [string]$Directory) {'
        injected = signature + '\n    if (Test-Path (Join-Path $state "test-block-export")) { throw "Injected export failure" }'
        content = script.read_text(encoding='utf-8')
        assert signature in content
        script.write_text(content.replace(signature, injected), encoding='utf-8')
        git(repo, 'init', '-q')
        source = repo / 'Sample.java'
        source.write_text('baseline\n', encoding='utf-8')
        git(repo, 'add', '.')
        git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'baseline')
        index_hash = sha(repo / '.git' / 'index')

        def snapshot(action):
            return subprocess.run([shutil.which('pwsh'), '-NoProfile', '-NonInteractive', '-File',
                                   str(script), action, str(repo), 'retry-export'], capture_output=True, timeout=60)

        assert snapshot('Start').returncode == 0
        source.write_text('captured end\n', encoding='utf-8')
        folder = runtime / 'review-batches' / 'retry-export'
        blocker = folder / 'test-block-export'
        blocker.touch()
        assert snapshot('Finish').returncode != 0
        saved = json.loads((folder / 'pending-finish.json').read_text(encoding='utf-8-sig'))
        source.write_text('later user edit\n', encoding='utf-8')
        blocker.unlink()
        result = snapshot('Finish')
        assert result.returncode == 0, result.stderr
        manifest = json.loads((folder / 'review.json').read_text(encoding='utf-8-sig'))
        assert manifest['End'] == saved['Tree']
        assert (folder / 'after' / 'Sample.java').read_text() == 'captured end\n'
        assert source.read_text() == 'later user edit\n'
        assert sha(repo / '.git' / 'index') == index_hash
        print('PASS: failed export retry reuses the pinned end tree and excludes subsequent user edits.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--reproduce', action='store_true')
    parser.add_argument('--retry-only', action='store_true')
    args = parser.parse_args()
    if args.retry_only:
        run_retry()
    else:
        run(args.reproduce)
