"""Run pr-size's script on sample file lists: python3 pr-size/test/run.py"""
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

here = Path(__file__).resolve().parent
action = yaml.safe_load((here.parent / 'action.yml').read_text())
step = action['runs']['steps'][0]
defaults = {name: spec['default'] for name, spec in action['inputs'].items()}

harness = """
const [script, env, files] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = [];
const core = { setFailed: m => out.push('FAIL ' + m), info: m => out.push('OK ' + m) };
Object.assign(process.env, env);
const context = { payload: { pull_request: { number: 1 } }, repo: { owner: 'Back-to-code', repo: 'x' } };
const listFiles = () => {};
const github = {
  rest: { pulls: { listFiles } },
  paginate: async endpoint => {
    if (endpoint !== listFiles) throw new Error('unexpected endpoint');
    return files.map(([filename, additions, deletions]) => ({ filename, additions, deletions }));
  },
};
const AsyncFunction = (async () => {}).constructor;
new AsyncFunction('core', 'context', 'github', script)(core, context, github)
  .then(() => process.stdout.write(out.join('\\n')));
"""


def counts(lines, limit=600):
    return f'OK PR size: {lines} changed lines, limit is {limit}.'


def fails(lines, *largest, limit=600):
    head = f'FAIL PR size: {lines} changed lines, limit is {limit}. Split this pull request.\nLargest files:'
    return '\n'.join([head, *largest])


cases = [
    ('600 lines, added plus removed, pass', [('src/a.ts', 300, 100), ('src/b.ts', 150, 50)], {}, counts(600)),
    ('601 lines fail and list the largest files first', [('src/b.ts', 150, 50), ('src/a.ts', 300, 101)], {},
     fails(601, '   401  src/a.ts', '   200  src/b.ts')),
    ('a caller\'s limit replaces the default', [('src/a.ts', 11, 0)], {'limit': '10'},
     fails(11, '    11  src/a.ts', limit=10)),
    ('a caller\'s exclude replaces the default', [('src/a.gen.ts', 700, 0), ('tests/a.ts', 5, 0), ('go.sum', 3, 0)],
     {'exclude': '**/*.gen.ts\n'}, counts(8)),
]

left_out = [
    'composer.lock', 'web/package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'app/pubspec.lock', 'go.sum',
    'src/__snapshots__/a.txt', 'src/a.snap', 'phpstan-baseline.neon', 'eslint-suppressions.json',
    'tests/Feature/UserTest.php', 'packages/a/tests/helpers.ts', 'test/helpers/pump_app.dart', 'api/test/setup.ts',
    'src/__tests__/a.ts', '__mocks__/fs.js', 'src/__mocks__/api.ts', 'fixtures/user.json', 'src/fixtures/deep/user.json',
    'e2e/login.ts', 'web/e2e/pages/login.ts', 'src/a.test.ts', 'src/a.spec.tsx', 'login.e2e.ts', 'pkg/server_test.go',
    'docs/openapi.yaml', 'docs/img/flow/a.svg', 'README.md', 'src/pkg/NOTES.md',
]
cases += [(f'{path} does not count', [(path, 700, 0), ('src/a.ts', 1, 0)], {}, counts(1)) for path in left_out]

counted = [
    'src/latest.ts', 'src/contest/index.ts', 'src/test.ts', 'src/testing/index.ts', 'src/attest.spec', 'src/latest/tests.ts',
    'src/docs/index.ts', 'docs.ts', 'src/a.mdx',
]
cases += [(f'{path} counts', [(path, 7, 0)], {}, counts(7)) for path in counted]

failed = 0
for name, files, inputs, expected in cases:
    values = {**defaults, **inputs}
    env = {key: re.sub(r'\$\{\{ inputs\.([\w-]+) \}\}', lambda match: values[match[1]], text)
           for key, text in step['env'].items()}
    result = subprocess.run(['node', '-e', harness], input=json.dumps([step['with']['script'], env, files]),
                            capture_output=True, text=True, check=False)
    output = result.stdout or result.stderr
    ok = output == expected
    failed += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f'\n     expected {expected!r}, got {output!r}'))
sys.exit(1 if failed else 0)
