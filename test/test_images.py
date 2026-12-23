"""Offline checks for the image build and its failure paths. Run deploy/test-images.sh for real image probes."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy'
WORKFLOW = ROOT / '.github/workflows/ci.yaml'


class ImageTests(unittest.TestCase):
    def source(self, path):
        self.assertTrue(path.is_file(), f'Missing {path.relative_to(ROOT)}')
        return path.read_text(encoding='utf-8')

    def test_k7_k8_official_browser_image_matches_backend(self):
        requirements = self.source(ROOT / 'backend/requirements.txt')
        versions = re.findall(r'(?mi)^playwright==([0-9.]+)(?=\s|$)', requirements)
        self.assertEqual(len(versions), 1)
        recipe = self.source(DEPLOY / 'Dockerfile.playwright')
        build = self.source(DEPLOY / 'build-images.sh')
        # A digest can be supplied by the build script via an ARG.
        pins = re.findall(
            r'mcr\.microsoft\.com/playwright(?::([^@\s]+))?@sha256:([a-f0-9]{64})\b', recipe + '\n' + build
        )
        self.assertTrue(pins, 'Pin the official Playwright image by digest')
        for tag, _ in pins:
            if tag and '$' not in tag:
                self.assertEqual(tag.split('-')[0].removeprefix('v'), versions[0])
        for version in re.findall(r'\bplaywright@([0-9]+\.[0-9]+\.[0-9]+)\b', recipe + '\n' + build):
            self.assertEqual(version, versions[0])
        # npx can try the registry on cold starts, even if a different package version was installed.
        for line in re.findall(r'(?im)^\s*(?:CMD|ENTRYPOINT)\s+(.+)$', recipe):
            if re.search(r'\bnpx\b', line):
                self.assertRegex(line, r'--(?:offline|no-install)\b')

    def test_k2_bge_revision_is_pinned(self):
        recipe = self.source(DEPLOY / 'Dockerfile.app')
        build = self.source(DEPLOY / 'build-images.sh')
        self.assertIn('BAAI/bge-m3', recipe + build)
        self.assertRegex(recipe + '\n' + build, r'(?im)^[^#\n]*(?:bge|revision)[^\n]*\b[a-f0-9]{40}\b')

    def test_k9_failed_docker_call_fails_the_script(self):
        for name in ('build-images.sh', 'test-images.sh'):
            with self.subTest(script=name), tempfile.TemporaryDirectory() as folder:
                script = DEPLOY / name
                self.source(script)
                stub = Path(folder, 'docker')
                log = Path(folder, 'calls')
                stub.write_text('#!/bin/sh\necho "$*" >> "$CALLS"\nexit 42\n')
                stub.chmod(0o700)
                result = subprocess.run(
                    ['bash', str(script)],
                    cwd=ROOT,
                    env={'PATH': folder + os.pathsep + os.environ['PATH'], 'HOME': folder, 'CALLS': str(log)},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertTrue(log.is_file(), result.stderr)
                self.assertNotEqual(result.returncode, 0, 'A failed Docker command was ignored')
                self.assertNotRegex(log.read_text(), r'(?m)^(?:push|login)\b|(?:^|\s)--push(?:\s|$)')


class ImageJobTests(unittest.TestCase):
    """The conditional image job of ci.yaml. Its real change filter runs on small temporary repositories."""

    RELEVANT = (
        'deploy/Dockerfile.app',
        'deploy/nested/new-file',
        'Dockerfile',
        '.dockerignore',
        'backend/requirements.txt',
        'backend/requirements-slim.txt',
        'backend/start.sh',
        'package.json',
        'package-lock.json',
        'test/test_images.py',
        '.github/workflows/ci.yaml',
    )
    UNRELATED = (
        'README.md',
        'docs/deploy/notes.md',
        'docs/Dockerfile',
        'src/app.html',
        'src/package.json',
        'backend/open_webui/main.py',
        'test/test_ci.py',
    )

    def setUp(self):
        self.jobs = yaml.safe_load(WORKFLOW.read_text(encoding='utf-8'))['jobs']
        self.assertIn('changes', list(self.jobs))
        self.filter = next(step for step in self.jobs['changes']['steps'] if step.get('id') == 'filter')
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name, 'repo')
        self.repo.mkdir()
        self.git('init', '-q')
        self.start = self.commit('README.md', 'deploy/old.sh')

    def git(self, *args):
        identity = ('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', '-c', 'commit.gpgsign=false')
        result = subprocess.run(['git', *identity, *args], cwd=self.repo, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, *paths):
        for path in paths:
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open('a', encoding='utf-8') as out:
                out.write('line\n')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'change')
        return self.git('rev-parse', 'HEAD')

    def decide(self, event, base, head):
        output = self.repo.parent / 'output'
        output.write_text('')
        result = subprocess.run(
            ['bash', '-e', '-c', self.filter['run']],
            cwd=self.repo,
            env={'PATH': os.environ['PATH'], 'EVENT': event, 'BASE': base, 'HEAD': head, 'GITHUB_OUTPUT': str(output)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(output.read_text(), ('images=true\n', 'images=false\n'))
        return output.read_text() == 'images=true\n'

    def test_k10_filter_separates_image_changes_from_other_changes(self):
        for event in ('pull_request', 'push'):
            for paths, expected in ((self.RELEVANT, True), (self.UNRELATED, False)):
                for path in paths:
                    with self.subTest(event=event, path=path):
                        base = self.git('rev-parse', 'HEAD')
                        self.assertEqual(self.decide(event, base, self.commit(path)), expected)

    def test_k10_filter_sees_every_commit_of_the_change(self):
        self.commit('deploy/Dockerfile.app')
        head = self.commit('README.md')
        for event in ('pull_request', 'push'):
            with self.subTest(event=event):
                self.assertTrue(self.decide(event, self.start, head))

    def test_k10_filter_sees_deleted_and_moved_files(self):
        self.git('mv', 'deploy/old.sh', 'old.sh')
        self.git('commit', '-q', '-m', 'move')
        moved = self.git('rev-parse', 'HEAD')
        self.assertTrue(self.decide('pull_request', self.start, moved))

    def test_k10_pull_request_ignores_changes_made_on_the_base_branch(self):
        self.git('checkout', '-q', '-b', 'feature')
        head = self.commit('src/app.html')
        self.git('checkout', '-q', '-b', 'moved-base', self.start)
        base = self.commit('deploy/Dockerfile.app')
        self.assertFalse(self.decide('pull_request', base, head))

    def test_k10_forced_push_is_compared_with_the_previous_tip(self):
        previous = self.commit('deploy/Dockerfile.app')
        self.git('checkout', '-q', '-b', 'rewritten', self.start)
        self.assertTrue(self.decide('push', previous, self.commit('README.md')))

    def test_k10_images_are_checked_when_the_change_is_unknown(self):
        head = self.commit('README.md')
        cases = {
            'manual run': ('workflow_dispatch', ''),
            'new branch': ('push', '0' * 40),
            'missing previous tip': ('push', 'a' * 40),
            'missing base': ('pull_request', 'a' * 40),
        }
        for name, (event, base) in cases.items():
            with self.subTest(name):
                self.assertTrue(self.decide(event, base, head))

    def test_k10_filter_receives_the_commits_of_the_event(self):
        self.assertEqual(
            self.filter['env'],
            {
                'EVENT': '${{ github.event_name }}',
                'BASE': '${{ github.event.pull_request.base.sha || github.event.before }}',
                'HEAD': '${{ github.event.pull_request.head.sha || github.sha }}',
            },
        )
        checkout = next(s for s in self.jobs['changes']['steps'] if s.get('uses', '').startswith('actions/checkout@'))
        self.assertEqual(checkout['with']['fetch-depth'], 0)

    def test_k10_image_job_depends_only_on_the_filter(self):
        changes, images = self.jobs['changes'], self.jobs['images']
        self.assertEqual(changes['outputs'], {'images': '${{ steps.filter.outputs.images }}'})
        self.assertNotIn('if', changes)
        self.assertEqual(images['needs'], 'changes')
        self.assertEqual(images['if'], "needs.changes.outputs.images == 'true'")
        # Images for the server are amd64. The arm64 runners have -arm in the label.
        self.assertRegex(images['runs-on'], r'^ubuntu-\d+\.\d+$')
        for job in (changes, images):
            self.assertNotIn('continue-on-error', job)
            for step in job['steps']:
                self.assertNotIn('continue-on-error', step)
        for step in images['steps']:
            self.assertNotIn('if', step)
        scripts = [re.findall(r'^bash deploy/(\w+)-images\.sh$', s.get('run', ''), re.M) for s in images['steps']]
        self.assertEqual(sum(scripts, []), ['build', 'test'])

    def test_k10_other_checks_never_wait_for_docker(self):
        for name in ('lint', 'tests', 'frontend'):
            with self.subTest(name):
                self.assertFalse({'if', 'needs'} & set(self.jobs[name]))
        self.assertFalse((ROOT / '.github/workflows/images.yaml').exists(), 'The image check belongs to ci.yaml')


if __name__ == '__main__':
    unittest.main()
