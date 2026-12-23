"""Run every test/**/test_*.py module in its own process: python test/run_tests.py

Fails when a module fails, runs no test, exceeds the time limit or skips a test that is not in ALLOWED_SKIPS.
The remaining modules still run.
"""

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Full test name (module.Class.test) -> the reason why it may be skipped.
ALLOWED_SKIPS = {}


def run_module(folder, name, report):
    """Child process: run one module and write what happened. Without a report the module did not finish."""
    # Not through PYTHONPATH, because the folder name may contain a colon.
    sys.path.insert(0, folder)
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromName(name))
    executed = result.testsRun - len(result.skipped)
    skipped = [test.id() for test, _ in result.skipped]
    Path(report).write_text(json.dumps({'executed': executed, 'skipped': skipped}), encoding='utf-8')
    sys.exit(not result.wasSuccessful())


def module_problems(path, timeout, allowed_skips):
    """Run the module and return the reasons why it fails the job."""
    code = 'import sys, run_tests; run_tests.run_module(*sys.argv[1:])'
    # Relative, because the path of the repository may contain a colon too.
    env = {'WEBUI_SECRET_KEY': 'test', **os.environ, 'PYTHONPATH': os.pathsep.join(['backend', 'test'])}
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder, 'report.json')
        process = subprocess.Popen(
            [sys.executable, '-c', code, str(path.parent), path.stem, str(report)],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            return [f'stopped after {timeout:g} s']
        finally:
            # The whole group, so that a browser or server started by a test does not outlive the module.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):  # macOS reports a group of finished processes as EPERM
                pass
            process.wait()
        if not report.exists():
            return [f'ended before the tests finished, exit code {process.returncode}']
        result = json.loads(report.read_text(encoding='utf-8'))
    problems = [f'failed, exit code {process.returncode}'] if process.returncode else []
    if result['executed'] < 1:
        problems.append('no test was executed')
    return problems + [f'skipped {name}' for name in result['skipped'] if not allowed_skips.get(name, '').strip()]


def main(argv=None, allowed_skips=ALLOWED_SKIPS):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT / 'test', help='folder with the test modules')
    parser.add_argument('--timeout', type=float, default=120, help='time limit for one module, in seconds')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    paths = sorted(root.rglob('test_*.py'))
    if not paths:
        print(f'No test_*.py in {root}')
        return 1
    failed = []
    for path in paths:
        name = path.relative_to(root)
        print(f'\n=== {name}', flush=True)
        started = time.monotonic()
        problems = module_problems(path, args.timeout, allowed_skips)
        print(f'=== {name}: {"FAILED" if problems else "ok"} in {time.monotonic() - started:.1f} s', flush=True)
        failed += [f'{name}: {problem}' for problem in problems]
    print(f'\n{len(paths)} modules', *(failed or ['all passed']), sep='\n')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
