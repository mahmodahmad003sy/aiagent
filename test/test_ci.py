"""Acceptance tests for the CI runner (test/run_tests.py) and for the rules every GitHub workflow must follow.

K1-K8 in the names are the acceptance criteria of the CI task. No network access: the runner is started on small
temporary test folders, and commands from ci.yaml are replaced with stubs that only record how they were called.
"""

import copy
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / 'test' / 'run_tests.py'
WORKFLOWS = ROOT / '.github' / 'workflows'
CI = WORKFLOWS / 'ci.yaml'
INHERITED = ('docker', 'release', 'release-pypi', 'regression', 'backend', 'frontend')

# Workflows that may break a rule: the reason, and exactly which problems are accepted. Anything else still fails.
EXCEPTIONS = {
    'issue-label.yaml': (
        'Inherited issue labeler. It runs only when an issue is opened or edited, and only adds a label to it.',
        {'permissions: issues: write', 'action: actions/github-script@v7 is not pinned to a full commit SHA'},
    ),
}


# --- Workflow rules (K6, K7, K8) --------------------------------------------------------------------------------------

HOSTED_RUNNER = re.compile(r'(ubuntu|windows|macos)-(latest|slim|\d+(\.\d+)?)(-\w+)*')
PINNED_ACTION = re.compile(r'[\w.-]+/[\w./-]+@[0-9a-f]{40}|docker://[^@\s]+@sha256:[0-9a-f]{64}')
PUBLISHING_ACTION = re.compile(r'release|publish|deploy|gh-pages|-dispatch|push-to-|login', re.I)
PUBLISHING_SCRIPT = re.compile(r'\b(createRelease|uploadReleaseAsset|createDispatchEvent|createWorkflowDispatch)\b')
PUBLISHING_COMMAND = re.compile(
    r'\b(docker|podman|buildah)\b[^\n;&|]*\s(--push(?!=false)|push)(?=$|[\s=])'
    r'|\b(docker|podman|helm|oras|npm)\s+(registry\s+)?login\b'
    r'|\bimagetools\s+create\b|\btype=registry\b|\bpush=true\b'
    r'|\bskopeo\s+copy\b|\bcrane\s+(push|copy)\b|\b(helm|oras)\s+push\b'
    r'|\btwine\s+upload\b|\b(npm|pnpm|yarn|uv|poetry|hatch|flit|cargo)\s+(npm\s+)?publish\b|\bsemantic-release\b'
    r'|\bgh\s+release\s+(create|upload|edit)\b|\bgh\s+workflow\s+run\b|/dispatches\b|\bgit\s[^\n;&|]*\bpush\b',
    re.M,
)


def triggers(workflow):
    # PyYAML follows YAML 1.1 and reads the bare key `on` as True.
    on = workflow.get('on', workflow.get(True))
    if isinstance(on, str):
        on = [on]
    return {name: (on[name] if isinstance(on, dict) else None) or {} for name in on or ()}


def expressions(node, key=None):
    """Every place GitHub evaluates: `${{ ... }}` anywhere, and the whole value of `if`."""
    if isinstance(node, dict):
        for name, value in node.items():
            yield from expressions(value, name)
    elif isinstance(node, list):
        for value in node:
            yield from expressions(value)
    elif isinstance(node, str):
        yield from [node] if key == 'if' else re.findall(r'\$\{\{(.*?)\}\}', node, re.S)


def permission_problems(permissions):
    if permissions == 'read-all':
        return []
    if not isinstance(permissions, dict):
        return [f'permissions: {permissions}']
    return [f'permissions: {scope}: {level}' for scope, level in permissions.items() if level not in ('read', 'none')]


def uses_problems(uses):
    if uses.startswith('./.github/') or PINNED_ACTION.fullmatch(uses):
        return []
    return [f'action: {uses} is not pinned to a full commit SHA']


def step_problems(step):
    problems, uses, inputs = [], step.get('uses'), step.get('with') or {}
    if uses:
        problems += uses_problems(uses)
        name = uses.split('@')[0]
        if name.startswith('docker/') and str(inputs.get('push', 'false')).lower() != 'false':
            problems.append(f'publish: {name} with push: {inputs["push"]}')
        if name != 'docker/build-push-action' and PUBLISHING_ACTION.search(name):
            problems.append(f'publish: {name}')
        if PUBLISHING_SCRIPT.search(str(inputs.get('script', ''))):
            problems.append(f'publish: {name} calls the release or dispatch API')
        if PUBLISHING_COMMAND.search(str(inputs.get('outputs', ''))):
            problems.append(f'publish: {name} with outputs: {inputs["outputs"]}')
    script = re.sub(r'\\\n', ' ', step.get('run') or '')
    script = re.sub(r'^\s*#.*$', '', script, flags=re.M)
    problems += [f'publish: {found.group(0).strip()}' for found in PUBLISHING_COMMAND.finditer(script)]
    return problems


def workflow_problems(workflow):
    """Every reason why this loaded workflow (or composite action) must not be enabled, as 'rule: detail'."""
    if not isinstance(workflow, dict):
        return ['workflow: not a mapping']
    if 'runs' in workflow:  # a local composite action, called from a workflow through `uses: ./.github/...`
        return [problem for step in workflow['runs'].get('steps') or () for problem in step_problems(step)]
    jobs, problems = workflow.get('jobs') or {}, []
    if not jobs or not triggers(workflow):
        problems.append('workflow: no jobs or no triggers')
    if 'pull_request_target' in triggers(workflow):
        problems.append('trigger: pull_request_target gives a foreign PR the rights of this repository')
    if 'permissions' in workflow:
        problems += permission_problems(workflow['permissions'])
    elif not all('permissions' in job for job in jobs.values()):
        problems.append('permissions: missing, so the repository default applies')
    if any(re.search(r'\bsecrets\b', expression, re.I) for expression in expressions(workflow)):
        problems.append('secrets: used in an expression')
    for job in jobs.values():
        if 'permissions' in job:
            problems += permission_problems(job['permissions'])
        if 'secrets' in job:
            problems.append('secrets: passed to a reusable workflow')
        if 'uses' in job:
            problems += uses_problems(job['uses'])
        else:
            labels = job.get('runs-on')
            for label in labels if isinstance(labels, list) else [labels]:
                if not isinstance(label, str) or not HOSTED_RUNNER.fullmatch(label):
                    problems.append(f'runner: {label} is not a GitHub-hosted runner')
        for step in job.get('steps') or ():
            problems += step_problems(step)
    return problems


def load(path):
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def enabled_workflows(folder):
    """GitHub runs every .yml and .yaml file directly in the folder, whatever its name."""
    return {path.name: load(path) for path in sorted(folder.iterdir()) if path.suffix in ('.yml', '.yaml')}


def folder_problems(folder):
    found = {}
    for name, workflow in enabled_workflows(folder).items():
        accepted = EXCEPTIONS.get(name, ('', set()))[1]
        problems = sorted(set(workflow_problems(workflow)) - accepted)
        if problems:
            found[name] = problems
    return found


def inherited_file(stem):
    """The inherited workflow, whether it is still enabled or already renamed."""
    return next(path for path in sorted(WORKFLOWS.iterdir()) if path.name.split('.')[0] == stem)


class WorkflowRulesTests(unittest.TestCase):
    """The rules themselves, on a correct workflow and on one violation at a time."""

    GOOD = """
        name: Example
        on:
          pull_request:
          push:
            branches: [aiagent-dev]
        permissions:
          contents: read
        jobs:
          check:
            runs-on: ubuntu-latest
            steps:
              - uses: actions/checkout@08c6903cd8c0fde910a37f88322edcfb5dd907a8
              - uses: docker/build-push-action@263435318d21b8e681c14492fe198d362a7d2c83
                with:
                  push: false
              - run: |
                  # docker push is not used here
                  python -c 'import secrets; print(secrets.token_hex())'
                  docker build --tag local/push-service .
    """

    def rules(self, change):
        workflow = copy.deepcopy(yaml.safe_load(self.GOOD))
        change(workflow, workflow['jobs']['check'])
        return {problem.split(':')[0] for problem in workflow_problems(workflow)}

    def add_step(self, **step):
        return self.rules(lambda workflow, job: job['steps'].append(step))

    def test_k6_correct_workflow_has_no_problems(self):
        self.assertEqual(self.rules(lambda workflow, job: None), set())

    def test_k8_each_k6_violation_is_reported(self):
        sha = '@' + 'a' * 40
        cases = {
            'permissions deleted': ('permissions', lambda w, j: w.pop('permissions')),
            'permissions empty value': ('permissions', lambda w, j: w.update(permissions=None)),
            'write-all': ('permissions', lambda w, j: w.update(permissions='write-all')),
            'packages: write': ('permissions', lambda w, j: w['permissions'].update(packages='write')),
            'write in one job': ('permissions', lambda w, j: j.update(permissions={'id-token': 'write'})),
            'secret in step env': ('secrets', lambda w, j: j['steps'][2].update(env={'T': '${{ secrets.TOKEN }}'})),
            'secret in brackets': ('secrets', lambda w, j: w.update(env={'T': "${{ secrets['TOKEN'] }}"})),
            'all secrets': ('secrets', lambda w, j: w.update(env={'T': '${{ toJSON(secrets) }}'})),
            'secret in if': ('secrets', lambda w, j: j['steps'][2].update({'if': "secrets.TOKEN != ''"})),
            'action by tag': ('action', lambda w, j: j['steps'][0].update(uses='actions/checkout@v5')),
            'action by branch': ('action', lambda w, j: j['steps'][0].update(uses='actions/checkout@main')),
            'action by short SHA': ('action', lambda w, j: j['steps'][0].update(uses='actions/checkout@08c6903')),
            'image by tag': ('action', lambda w, j: j['steps'][0].update(uses='docker://alpine:3')),
            'own runner': ('runner', lambda w, j: j.update({'runs-on': 'self-hosted'})),
            'own runner in list': ('runner', lambda w, j: j.update({'runs-on': ['self-hosted', 'ubuntu-latest']})),
            'runner group': ('runner', lambda w, j: j.update({'runs-on': {'group': 'servers'}})),
            'runner from expression': ('runner', lambda w, j: j.update({'runs-on': '${{ vars.RUNNER }}'})),
            'pull_request_target': ('trigger', lambda w, j: w[True].update(pull_request_target=None)),
        }
        for name, (rule, change) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.rules(change), {rule})
        with self.subTest('foreign reusable workflow with inherited secrets'):
            called = {'uses': 'other/repo/.github/workflows/build.yml@main', 'secrets': 'inherit'}
            self.assertEqual(self.rules(lambda w, j: w['jobs'].update(call=called)), {'action', 'secrets'})
        with self.subTest('pinned reusable workflow'):
            called = {'uses': f'other/repo/.github/workflows/build.yml{sha}'}
            self.assertEqual(self.rules(lambda w, j: w['jobs'].update(call=called)), set())

    def test_k8_each_way_to_publish_is_reported(self):
        sha = '@' + 'a' * 40
        steps = [
            {'run': 'docker push ghcr.io/example/app'},
            {'run': 'docker buildx build \\\n  --tag example/app \\\n  --push .'},
            {'run': 'docker buildx imagetools create -t docker.io/example/app ghcr.io/example/app'},
            {'run': 'echo "$T" | docker login --username example --password-stdin'},
            {'run': 'python -m build\ntwine upload dist/*'},
            {'run': 'npm publish'},
            {'run': 'gh release create v1.0.0'},
            {'run': 'git push origin v1.0.0'},
            {'uses': f'docker/build-push-action{sha}', 'with': {'push': True}},
            {'uses': f'docker/build-push-action{sha}', 'with': {'push': "${{ github.event_name == 'push' }}"}},
            {'uses': f'docker/build-push-action{sha}', 'with': {'outputs': 'type=image,name=example/app,push=true'}},
            {'uses': f'docker/login-action{sha}'},
            {'uses': f'pypa/gh-action-pypi-publish{sha}'},
            {'uses': f'softprops/action-gh-release{sha}'},
            {'uses': f'actions/github-script{sha}', 'with': {'script': 'github.rest.repos.createDispatchEvent({})'}},
        ]
        for step in steps:
            with self.subTest(step=step):
                self.assertEqual(self.add_step(**step), {'publish'})

    def test_k8_publishing_workflow_is_caught_under_any_name(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            for stem in ('docker', 'release', 'release-pypi'):
                text = inherited_file(stem).read_text(encoding='utf-8')
                (folder / f'nightly-{stem}.yml').write_text(text, encoding='utf-8')
                (folder / f'{stem}.disabled').write_text(text, encoding='utf-8')
            # The exception belongs to the labeler, not to whatever is stored under its name.
            (folder / 'issue-label.yaml').write_text(inherited_file('docker').read_text(encoding='utf-8'))
            found = folder_problems(folder)
        self.assertEqual(
            set(found),
            {'nightly-docker.yml', 'nightly-release.yml', 'nightly-release-pypi.yml', 'issue-label.yaml'},
        )
        for name, problems in found.items():
            self.assertTrue(any(problem.startswith('publish') for problem in problems), (name, problems))


class RepositoryWorkflowTests(unittest.TestCase):
    """The rules on the real files of this branch."""

    def test_k6_k8_every_enabled_workflow_follows_the_rules(self):
        self.assertEqual(folder_problems(WORKFLOWS), {})

    def test_k6_local_actions_follow_the_rules(self):
        for path in (ROOT / '.github').rglob('action.y*ml'):
            self.assertEqual(workflow_problems(load(path)), [], path)

    def test_k7_push_and_version_tag_publish_nothing(self):
        publishing = {
            name: problems
            for name, workflow in enabled_workflows(WORKFLOWS).items()
            if {'push', 'create', 'release', 'workflow_run'} & set(triggers(workflow))
            and (problems := [p for p in workflow_problems(workflow) if p.startswith('publish')])
        }
        self.assertEqual(publishing, {})

    def test_k7_inherited_workflows_are_renamed_to_disabled(self):
        for stem in INHERITED:
            with self.subTest(stem):
                files = [path.name for path in WORKFLOWS.iterdir() if path.name.split('.')[0] == stem]
                self.assertTrue(files, f'{stem} was deleted instead of renamed')
                self.assertEqual([name for name in files if not name.endswith('.disabled')], [])

    def test_k8_every_inherited_workflow_would_be_rejected_if_enabled_again(self):
        for stem in INHERITED:
            with self.subTest(stem):
                self.assertTrue(workflow_problems(load(inherited_file(stem))))

    def test_k6_issue_labeler_exception_stays_narrow(self):
        # Protects what works today: the labeler stays enabled, but it can never run for code or publish anything.
        workflow = load(WORKFLOWS / 'issue-label.yaml')
        self.assertEqual(set(triggers(workflow)), {'issues'})
        self.assertEqual([p for p in workflow_problems(workflow) if p.startswith('publish')], [])
        for name, (reason, _) in EXCEPTIONS.items():
            self.assertTrue(reason.strip(), name)
            self.assertTrue((WORKFLOWS / name).is_file(), f'{name} no longer needs an exception')


# --- ci.yaml (K1-K6) --------------------------------------------------------------------------------------------------

NPM_CI = r'\bnpm ci\b'
VITEST = r'\bnpm run test:frontend\b|\bvitest\b'
BUILD = r'\bnpm run build\b(?!:)'
RUFF_CHECK = r'\bruff check\b'
RUFF_FORMAT = r'\bruff format\b'
RUN_TESTS = r'\brun_tests\.py\b'
REQUIRED = {'lint': RUFF_CHECK, 'tests': RUN_TESTS, 'npm ci': NPM_CI, 'vitest': VITEST, 'build': BUILD}
ALWAYS = {'always()', '!cancelled()', 'success()'}

# Stands in for every command of a step: records the call and fails when the call matches STUB_FAIL.
STUB = """#!/bin/bash
[[ "${BASH_SOURCE[0]}" != "$0" ]] && return 0
call="${0##*/} $*"
printf '%s\\n' "$call" >> "$STUB_LOG"
[[ -n "$STUB_FAIL" && "$call" =~ $STUB_FAIL ]] && exit 1
exit 0
"""


class CiWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(CI.is_file(), '.github/workflows/ci.yaml does not exist')
        self.workflow = load(CI)

    def steps(self, pattern):
        """(job, step) for every run step whose script mentions the command."""
        found = [
            (job, step)
            for job in self.workflow['jobs'].values()
            for step in job.get('steps') or ()
            if re.search(pattern, step.get('run') or '')
        ]
        self.assertTrue(found, f'no step runs {pattern}')
        return found

    def execute(self, job, step, fail=''):
        """Run the script of a step the way GitHub does, with stubs for all commands: exit code, calls, output."""
        script = re.sub(r'\$\{\{.*?\}\}', 'expression', step['run'], flags=re.S)
        shell = step.get('shell')
        for scope in (job, self.workflow):
            shell = shell or ((scope.get('defaults') or {}).get('run') or {}).get('shell')
        if shell in (None, 'sh'):
            options = ['-e']  # GitHub's default has no pipefail, so `command | tee log` hides a failure
        elif shell == 'bash':
            options = ['-eo', 'pipefail']
        else:
            self.assertRegex(shell, r'^(ba)?sh\b.*\{0\}', 'unknown shell')
            options = [part for part in shlex.split(shell)[1:] if part != '{0}']
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            work, bin_folder, log = folder / 'work', folder / 'bin', folder / 'log'
            work.mkdir()
            bin_folder.mkdir()
            log.touch()
            for name in re.findall(r'\bcd\s+([\w.-][\w./-]*)', script):
                (work / name).mkdir(parents=True, exist_ok=True)
            for word in set(re.findall(r'(?<![\w./-])[\w.-][\w./-]*', script)):
                path = (work if '/' in word else bin_folder) / word
                if '..' in word or word.endswith(('/', '.')) or path.exists():
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(STUB)
                path.chmod(0o755)
            env = {}
            for scope in (self.workflow, job, step):
                env.update({name: str(value) for name, value in (scope.get('env') or {}).items()})
            env.update(PATH=str(bin_folder), HOME=str(work), STUB_LOG=str(log), STUB_FAIL=fail)
            env.update({name: str(folder / name) for name in ('GITHUB_ENV', 'GITHUB_OUTPUT', 'GITHUB_STEP_SUMMARY')})
            result = subprocess.run(
                ['/bin/bash', *options, '-c', script],
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=20,
            )
            return result.returncode, log.read_text().splitlines(), result.stdout

    def calls(self, pattern):
        """The recorded calls of the command, with nothing failing."""
        found = []
        for job, step in self.steps(pattern):
            code, calls, output = self.execute(job, step)
            self.assertEqual(code, 0, output)
            found += [call for call in calls if re.search(pattern, call)]
        self.assertTrue(found, f'{pattern} is mentioned but never called')
        return found

    def test_k1_runs_on_every_pull_request(self):
        self.assertIn('pull_request', triggers(self.workflow))
        settings = triggers(self.workflow)['pull_request']
        self.assertFalse({'paths', 'paths-ignore', 'branches-ignore'} & set(settings), settings)
        self.assertIn(settings.get('branches', ['**']), (['**'], '**'))
        types = settings.get('types', ['opened', 'synchronize', 'reopened'])
        self.assertLessEqual({'opened', 'synchronize', 'reopened'}, set(types))

    def test_k1_runs_on_push_to_shared_branches_and_by_hand(self):
        self.assertIn('workflow_dispatch', triggers(self.workflow))
        settings = triggers(self.workflow).get('push') or {}
        self.assertFalse({'paths', 'paths-ignore', 'branches-ignore'} & set(settings), settings)
        branches = settings.get('branches') or []
        self.assertLessEqual({'aiagent-dev', 'widget', 'security', 'main'}, set(branches))
        self.assertEqual([name for name in branches if name.startswith('!')], [])

    def test_k1_required_steps_have_no_condition(self):
        # A condition such as github.event_name == 'push' would skip the step on a PR and still show green.
        for name, pattern in REQUIRED.items():
            for job, step in self.steps(pattern):
                for scope in (job, step):
                    with self.subTest(name):
                        condition = str(scope.get('if', 'always()')).replace('${{', '').replace('}}', '').strip()
                        self.assertIn(condition, ALWAYS)

    def test_k2_k3_k5_failure_of_each_required_command_fails_the_job(self):
        for name, pattern in REQUIRED.items():
            with self.subTest(name):
                self.calls(pattern)
                for job, step in self.steps(pattern):
                    # Bash 3.2 regular expressions have no \b and no lookahead.
                    fail = re.sub(r'\\b|\(\?!.*?\)', '', pattern).replace('\\.', '[.]')
                    code, calls, _ = self.execute(job, step, fail=fail)
                    self.assertNotEqual(code, 0, f'the step passes although it failed: {calls}')
                    self.assertFalse(step.get('continue-on-error'))
                    self.assertFalse(job.get('continue-on-error'))

    def test_k2_only_formatting_may_fail_without_failing_the_job(self):
        for name, job in self.workflow['jobs'].items():
            self.assertFalse(job.get('continue-on-error'), name)
            for step in job.get('steps') or ():
                if step.get('continue-on-error'):
                    self.assertRegex(step.get('run') or '', r'\bformat\b|\bprettier\b')

    def test_k2_lint_reports_undefined_names(self):
        def values(args, *names):
            found = []
            for position, arg in enumerate(args):
                option, _, value = arg.partition('=')
                if option in names:
                    found += (value or args[position + 1]).split(',')
            return found

        for call in self.calls(RUFF_CHECK):
            with self.subTest(call):
                args = shlex.split(call)
                selected = values(args, '--select')
                ignored = values(args, '--ignore', '--extend-ignore')
                self.assertTrue(not selected or {'ALL', 'F', 'F8', 'F82', 'F821'} & set(selected))
                self.assertFalse({'ALL', 'F', 'F8', 'F82', 'F821'} & set(ignored))
                self.assertNotIn('--exit-zero', args)
                self.assertTrue({'.', './', 'backend', 'backend/'} & set(args), 'the backend is not checked')

    def test_k2_formatting_is_reported_as_a_warning(self):
        for call in self.calls(RUFF_FORMAT):
            self.assertRegex(call, r'--(check|diff)\b', 'CI must not rewrite files')
        for job, step in self.steps(RUFF_FORMAT):
            code, _, output = self.execute(job, step, fail='ruff format')
            if not step.get('continue-on-error'):
                self.assertEqual(code, 0, 'unformatted files fail the job')
                self.assertIn('::warning', output)

    def test_k3_ci_does_not_weaken_the_runner(self):
        for call in self.calls(RUN_TESTS):
            with self.subTest(call):
                args = shlex.split(call.replace('=', ' '))
                if '--root' in args:
                    self.assertEqual(args[args.index('--root') + 1].strip('./'), 'test')
                if '--timeout' in args:
                    self.assertLessEqual(float(args[args.index('--timeout') + 1]), 120)

    def test_k4_test_job_provides_a_browser(self):
        for job, _ in self.steps(RUN_TESTS):
            text = json.dumps([self.workflow.get('env'), job], default=str)
            self.assertRegex(text, r'playwright install|PLAYWRIGHT_WS_URL')

    def test_k5_packages_are_installed_before_they_are_used(self):
        for pattern in (VITEST, BUILD):
            for job, _ in self.steps(pattern):
                calls = []
                for step in job['steps']:
                    if re.search(f'{NPM_CI}|{pattern}', step.get('run') or ''):
                        calls += self.execute(job, step)[1]
                used = next(index for index, call in enumerate(calls) if re.search(pattern, call))
                self.assertTrue(any(re.search(NPM_CI, call) for call in calls[:used]), calls)

    def test_k6_ci_needs_no_exception(self):
        self.assertNotIn('ci.yaml', EXCEPTIONS)
        self.assertEqual(workflow_problems(self.workflow), [])


# --- run_tests.py (K3, K4) --------------------------------------------------------------------------------------------

HEADER = """
import os, signal, subprocess, sys, time, unittest
from pathlib import Path

def mark(name, text=''):
    Path({marks!r}, name).write_text(text or str(os.getpid()))
"""


def passing(name):
    return f"""
class Passing(unittest.TestCase):
    def test_passes(self):
        mark({name!r})
"""


CALL_MAIN = """
import json, sys
sys.path.insert(0, sys.argv[1])
import run_tests
sys.exit(run_tests.main(sys.argv[3:], allowed_skips=json.loads(sys.argv[2])))
"""


class RunnerTests(unittest.TestCase):
    LIMIT = 40  # a runner that does not finish by then hangs itself

    def setUp(self):
        self.assertTrue(RUNNER.is_file(), 'test/run_tests.py does not exist')
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.number = 0

    def run_modules(self, files, timeout=20, allowed=None, name='tests'):
        """Write the modules to a new folder and run them: exit code, output, {mark: text}."""
        self.number += 1
        root = self.folder / str(self.number) / name
        marks = self.folder / str(self.number) / 'marks'
        root.mkdir(parents=True)
        marks.mkdir()
        for path, source in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(HEADER.format(marks=str(marks)) + source, encoding='utf-8')
        args = ['--root', str(root), '--timeout', str(timeout)]
        if allowed is None:
            command = [sys.executable, 'test/run_tests.py', *args]
        else:
            command = [sys.executable, '-c', CALL_MAIN, str(RUNNER.parent), json.dumps(allowed), *args]
        code, output = self.start(command, ROOT)
        return code, output, {path.name: path.read_text() for path in marks.iterdir()}

    def start(self, command, cwd):
        # Output goes to a file: a pipe would stay open for as long as an orphaned child process lives.
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True
            )
            try:
                process.wait(self.LIMIT)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                self.fail(f'the runner did not finish in {self.LIMIT} s')
            output.seek(0)
            return process.returncode, output.read().decode(errors='replace')

    def assert_fails_but_finishes(self, broken, timeout=20, allowed=None):
        """The job fails because of the broken module, and the modules before and after it still run."""
        files = {'test_a.py': passing('a'), 'test_broken.py': broken, 'test_c.py': passing('c')}
        code, output, marks = self.run_modules(files, timeout, allowed)
        self.assertNotEqual(code, 0, output)
        self.assertLessEqual({'a', 'c'}, set(marks), output)
        self.assertIn('test_broken', output)
        return output, marks

    def test_k3_runs_modules_in_all_subfolders_each_in_its_own_process(self):
        code, output, marks = self.run_modules(
            {
                'test_top.py': passing('top'),
                'security/shared.py': 'VALUE = 1\n',
                'security/test_neighbour.py': 'VALUE = 2\n' + passing('neighbour'),
                # Existing tests import helpers and other tests from their own folder.
                'security/test_inner.py': 'import shared, test_neighbour\nassert shared.VALUE == 1\n'
                + passing('inner'),
                'security/deep/test_deep.py': passing('deep'),
                'widget_browser.py': "mark('not a test module')\n",
            }
        )
        self.assertEqual(code, 0, output)
        self.assertEqual(set(marks), {'top', 'neighbour', 'inner', 'deep'})
        self.assertEqual(len(set(marks.values())), 4, 'modules share a process')

    def test_k3_default_root_is_the_test_folder(self):
        repository, marks = self.folder / 'repository', self.folder / 'marks'
        marks.mkdir()
        (repository / 'test' / 'inner').mkdir(parents=True)
        (repository / 'test' / 'run_tests.py').write_bytes(RUNNER.read_bytes())
        for name in ('test_top.py', 'inner/test_inner.py'):
            source = HEADER.format(marks=str(marks)) + passing(Path(name).stem)
            (repository / 'test' / name).write_text(source)
        code, output = self.start([sys.executable, 'test/run_tests.py'], repository)
        self.assertEqual(code, 0, output)
        self.assertEqual({path.name for path in marks.iterdir()}, {'test_top', 'test_inner'})

    def test_k3_folder_name_with_special_characters(self):
        # An absolute path with a colon cannot be passed through PYTHONPATH.
        files = {'inner/shared.py': '', 'inner/test_inner.py': 'import shared\n' + passing('inner')}
        code, output, marks = self.run_modules(files, name="it's a: folder")
        self.assertEqual(code, 0, output)
        self.assertEqual(set(marks), {'inner'})

    def test_k3_failed_module_fails_the_job_and_others_finish(self):
        case = 'class Broken(unittest.TestCase):\n    '
        broken = {
            'failed test': case + 'def test_x(self): self.fail()',
            'error in test': case + "def test_x(self): raise RuntimeError('x')",
            'import error': 'import module_that_does_not_exist\n' + passing('broken'),
            'syntax error': 'def broken(:\n',
            'error in setUpClass': case + 'setUpClass = classmethod(lambda cls: 1 / 0)\n    def test_x(self): pass',
            'error after the tests': passing('broken') + 'def tearDownModule(): raise RuntimeError()',
            'unexpected success': case + '@unittest.expectedFailure\n    def test_x(self): pass',
            'process killed': case + 'def test_x(self): os.kill(os.getpid(), signal.SIGKILL)',
            'one of two tests failed': passing('broken') + case + 'def test_x(self): self.fail()',
        }
        for name, source in broken.items():
            with self.subTest(name):
                self.assert_fails_but_finishes(source)

    def test_k3_module_without_executed_tests_fails_the_job(self):
        broken = {
            'empty module': '',
            'class without tests': 'class Empty(unittest.TestCase):\n    def helper(self): pass',
            'function outside a class': "def test_x():\n    mark('function')",
            'exit code 0 during import': 'sys.exit(0)\n' + passing('broken'),
            'exit code 0 during the first test': (
                'class Broken(unittest.TestCase):\n    def test_x(self): os._exit(0)\n' + passing('broken')
            ),
        }
        for name, source in broken.items():
            with self.subTest(name):
                self.assert_fails_but_finishes(source)

    def test_k3_expected_failure_is_not_a_failure(self):
        source = """
class Known(unittest.TestCase):
    @unittest.expectedFailure
    def test_known(self):
        mark('known')
        self.fail()
"""
        code, output, marks = self.run_modules({'test_known.py': source})
        self.assertEqual(code, 0, output)
        self.assertEqual(set(marks), {'known'})

    def test_k3_modules_with_the_same_name_are_both_run(self):
        failing = (
            "\nclass Failing(unittest.TestCase):\n    def test_x(self):\n        mark('failed')\n        self.fail()\n"
        )
        cases = {
            'both pass': (passing('one'), passing('two'), {'one', 'two'}, True),
            'first fails': (failing, passing('two'), {'failed', 'two'}, False),
            'second fails': (passing('one'), failing, {'one', 'failed'}, False),
        }
        for name, (one, two, expected, success) in cases.items():
            with self.subTest(name):
                code, output, marks = self.run_modules({'one/test_same.py': one, 'two/test_same.py': two})
                self.assertEqual(set(marks), expected, output)
                self.assertEqual(code == 0, success, output)

    def test_k3_hanging_module_is_stopped_and_others_finish(self):
        self.assert_fails_but_finishes(
            'class Hanging(unittest.TestCase):\n    def test_x(self): time.sleep(90)', timeout=3
        )

    def test_k3_stopped_module_leaves_no_child_processes(self):
        # A browser started by a test is such a child. It also keeps the output pipe of the module open.
        source = """
class Hanging(unittest.TestCase):
    def test_x(self):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'])
        mark('child', str(child.pid))
        time.sleep(90)
"""
        output, marks = self.assert_fails_but_finishes(source, timeout=4)
        self.assertIn('child', marks, output)
        pid = int(marks['child'])
        for _ in range(30):
            state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
            if not state or state.startswith('Z'):
                return
            time.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
        self.fail('the child process outlived the stopped module')

    def test_k3_time_limit_applies_to_each_module_separately(self):
        slow = 'time.sleep(1.5)\n'
        code, output, marks = self.run_modules({f'test_{n}.py': slow + passing(n) for n in 'abcd'}, timeout=5)
        self.assertEqual(code, 0, output)
        self.assertEqual(set(marks), set('abcd'))

    def test_k3_default_time_limit_is_120_seconds(self):
        # Waiting for it would take two minutes, so only the value in the source is checked.
        self.assertRegex(RUNNER.read_text(encoding='utf-8'), r'\b120\b')

    def test_k3_nothing_to_run_fails_with_a_message(self):
        cases = {'empty folder': {}, 'only helpers': {'widget_browser.py': passing('browser'), 'inner/shared.py': ''}}
        for name, files in cases.items():
            with self.subTest(name):
                code, output, marks = self.run_modules(files)
                self.assertNotEqual(code, 0)
                self.assertEqual(marks, {})
                self.assertIn('test_*.py', output)
                self.assertNotIn('Traceback', output)
        with self.subTest('missing folder'):
            code, _ = self.start([sys.executable, 'test/run_tests.py', '--root', str(self.folder / 'missing')], ROOT)
            self.assertNotEqual(code, 0)

    def test_k4_skipped_test_fails_the_job(self):
        case = 'class Skipped(unittest.TestCase):\n    '
        skipped = {
            'decorator': case + "@unittest.skip('x')\n    def test_x(self): pass",
            'inside the test': case + "def test_x(self): self.skipTest('no browser')",
            'in setUp': case + "def setUp(self): self.skipTest('no browser')\n    def test_x(self): pass",
            'whole class': "@unittest.skip('x')\n" + case + 'def test_x(self): pass',
            'in setUpClass': (
                case + '@classmethod\n    def setUpClass(cls): raise unittest.SkipTest()\n    def test_x(self): pass'
            ),
        }
        for name, source in skipped.items():
            with self.subTest(name):
                # The other class in the module passes, so the module does execute a test.
                _, marks = self.assert_fails_but_finishes(passing('same module') + source)
                self.assertIn('same module', marks)
        modules = {
            'in setUpModule': 'def setUpModule(): raise unittest.SkipTest()\n' + passing('broken'),
            'during import': "raise unittest.SkipTest('no browser')\n" + passing('broken'),
        }
        for name, source in modules.items():
            with self.subTest(name):
                self.assert_fails_but_finishes(source)

    def test_k4_listed_skip_is_allowed_also_in_a_subfolder(self):
        source = passing('ran') + "class Skipped(unittest.TestCase):\n    def test_x(self): self.skipTest('x')"
        allowed = {'test_module.Skipped.test_x': 'needs a real server'}
        for path in ('test_module.py', 'inner/test_module.py'):
            with self.subTest(path):
                code, output, marks = self.run_modules({path: source}, allowed=allowed)
                self.assertEqual(code, 0, output)
                self.assertEqual(set(marks), {'ran'})

    def test_k4_list_allows_only_the_named_skip(self):
        case = 'class Skipped(unittest.TestCase):\n    '
        skipped = case + "def test_x(self): self.skipTest('x')\n"
        name = 'test_broken.Skipped.test_x'
        cases = {
            'another test is listed': (skipped, {'test_broken.Skipped.test_other': 'reason'}),
            'only the module is listed': (skipped, {'test_broken': 'reason'}),
            'longer name is skipped': (skipped.replace('test_x', 'test_x_longer'), {name: 'reason'}),
            'second skip is not listed': (skipped + "    def test_y(self): self.skipTest('y')", {name: 'reason'}),
            'listed without a reason': (skipped, {name: ' '}),
            'listed test fails': (case + 'def test_x(self): self.fail()', {name: 'reason'}),
            'another test fails': (skipped + '    def test_y(self): self.fail()', {name: 'reason'}),
        }
        for label, (source, allowed) in cases.items():
            with self.subTest(label):
                self.assert_fails_but_finishes(passing('same module') + source, allowed=allowed)

    def test_k4_repository_list_has_full_names_and_reasons(self):
        code, output = self.start(
            [sys.executable, '-c', 'import json, run_tests; print(json.dumps(run_tests.ALLOWED_SKIPS))'], RUNNER.parent
        )
        self.assertEqual(code, 0, output)
        for name, reason in json.loads(output).items():
            self.assertRegex(name, r'^test_\w+\.\w+\.test_\w+$')
            self.assertTrue(isinstance(reason, str) and reason.strip(), name)


if __name__ == '__main__':
    unittest.main()
