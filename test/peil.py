"""Run the scripts of the reusable peil workflow against stub commands: python3 test/peil.py"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

source = (Path(__file__).resolve().parent.parent / '.github/workflows/peil.yml').read_text()
workflow = yaml.safe_load(source)
call = workflow[True]['workflow_call']  # PyYAML reads the key `on` as True.
jobs = workflow['jobs']

TOKEN = 'fake-peil-token-for-tests'
GITHUB_TOKEN = 'fake-github-token-for-tests'
HEAD = 'a' * 40
NEWER = 'b' * 40
MARKER = '<!-- peil-plan: peil.toml -->'
BOT = 'github-actions[bot]'
BUDGET = 60000
INSTALL_URL = 'https://peil.sh/install.sh'
CHECKOUT = 'actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1'
CHANGED = "steps.config.outputs.changed == 'true'"
PLAN_FAILED = "steps.plan.outputs.rc != '' && steps.plan.outputs.rc != '0'"
CONDITIONS = {
    None: lambda outputs: True,
    CHANGED: lambda outputs: outputs.get('config.changed') == 'true',
    PLAN_FAILED: lambda outputs: outputs.get('plan.rc', '') not in ('', '0'),
}
SHELLS = {None: ['-e'], 'bash': ['--noprofile', '--norc', '-eo', 'pipefail']}
TOOLS = ('cat', 'cp', 'env', 'git', 'head', 'jq', 'mkdir', 'rm', 'sh', 'tail', 'wc')

CURL = r'''
import json, os, pathlib, sys
box = pathlib.Path(BOX)
state = json.loads((box / 'state.json').read_text())
args, options, headers, url, flags = sys.argv[1:], {}, [], None, ''
while args:
    arg = args.pop(0)
    if arg == '-H':
        headers.append(args.pop(0))
    elif arg in ('-o', '-X', '--data-binary', '--connect-timeout', '--max-time', '--retry'):
        options[arg] = args.pop(0)
    elif arg.startswith('-'):
        flags += arg
    else:
        url = arg
method = options.get('-X', 'GET')
with open(box / 'calls.jsonl', 'a') as log:
    log.write(json.dumps({'method': method, 'url': url, 'options': options, 'headers': headers, 'env': dict(os.environ)}) + '\n')

def answer(text, status=0):
    if '-o' in options:
        pathlib.Path(options['-o']).write_text(text)
    else:
        sys.stdout.write(text)
    sys.exit(status)

def refuse(page='{"message": "refused"}'):
    # Without -f, curl prints the error page and exits 0.
    if 'f' in flags:
        sys.exit(22)
    answer(page)

if url == state['install_url']:
    script = (box / 'install.sh').read_text()
    if state['fail'] == 'download':
        refuse('# an error page that sh accepts\n')
    # A transfer that runs out of time leaves what it had received.
    answer(script, 28 if state['fail'] == 'download-timeout' else 0)
api = 'https://api.example.test/repos/Back-to-code/x'
path = url[len(api):] if url and url.startswith(api) else None
if path is None or headers != ['Authorization: Bearer ' + state['github_token']]:
    refuse()
comments = state['comments']
if (method, path) == ('GET', '/pulls/7'):
    if state['fail'] == 'head':
        refuse()
    answer(json.dumps({} if state['fail'] == 'head-missing' else {'head': {'sha': state['current']}}))
if method == 'GET' and path.startswith('/issues/7/comments?per_page=100&page='):
    if state['fail'] == 'list':
        refuse()
    page = int(path.rsplit('=', 1)[1])
    answer(json.dumps(comments[(page - 1) * 100:page * 100]))
if state['fail'] == 'write' or not options.get('--data-binary', '').startswith('@'):
    refuse()
body = json.loads(pathlib.Path(options['--data-binary'][1:]).read_text())['body']
if (method, path) == ('POST', '/issues/7/comments'):
    comments.append({'id': 9000 + len(comments), 'user': {'login': state['bot']}, 'body': body})
elif method == 'PATCH' and path.startswith('/issues/comments/'):
    [comment] = [c for c in comments if str(c['id']) == path.rsplit('/', 1)[1]]
    comment['body'] = body
else:
    refuse()
(box / 'state.json').write_text(json.dumps(state))
answer('{}')
'''

PEIL = r'''
import json, os, pathlib, sys
box = pathlib.Path(BOX)
state = json.loads((box / 'state.json').read_text())
with open(box / 'peil.jsonl', 'a') as log:
    log.write(json.dumps({'args': sys.argv[1:], 'token': os.environ.get('PEIL_API_TOKEN')}) + '\n')
config = sys.argv[sys.argv.index('--config') + 1]
if not os.path.exists(config):
    sys.exit(f'cannot read {config}')
sys.stdout.buffer.write((box / 'plan.out').read_bytes())
sys.stdout.flush()
if state['peil_exit']:
    sys.stderr.write('peil says why\n')
sys.exit(state['peil_exit'])
'''

# A failing install leaves a peil behind, so only its exit code can stop the job.
INSTALL = '''#!/bin/sh
env > "{box}/install.env"
mkdir -p "$PEIL_INSTALL_DIR"
cp "{box}/peil" "$PEIL_INSTALL_DIR/peil"
exit {status}
'''


class Failed(Exception):
    pass


def check(condition, message):
    if not condition:
        raise Failed(message)


def equal(actual, expected, what):
    check(actual == expected, f'{what}: expected {expected!r}, got {actual!r}')


def git(repo, *args):
    env = {'PATH': os.environ['PATH'], 'HOME': str(repo), 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
    for role in ('AUTHOR', 'COMMITTER'):
        env |= {f'GIT_{role}_NAME': 'test', f'GIT_{role}_EMAIL': 'test@example.test'}
    subprocess.run(['git', *args], cwd=repo, env=env, check=True, capture_output=True)


def pull_request_repo(path, ours, theirs):
    """The merge commit GitHub makes for a pull request: its base first, its head second."""
    path.mkdir()
    git(path, 'init', '-q', '-b', 'main')
    write_files(path, {'peil.toml': 'one', 'app.txt': 'one', 'base.txt': 'one'})
    git(path, 'checkout', '-q', '-b', 'topic')
    write_files(path, ours)
    git(path, 'checkout', '-q', 'main')
    write_files(path, theirs)
    git(path, 'merge', '-q', '--no-ff', '-m', 'merge', 'topic')


def write_files(repo, files):
    for name, text in files.items():
        if text is None:
            (repo / name).unlink()
        else:
            (repo / name).write_text(text)
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'change')


def comment(number, login, body):
    return {'id': number, 'user': {'login': login}, 'body': body}


class Run:
    """One job of the workflow, step by step, with stubs for everything that reaches the network."""

    def __init__(self, job, repo='changed', plan=b'1 monitor to create\n', peil_exit=0, token=TOKEN, comments=(),
                 current=HEAD, fail=None, without=None, depth=None):
        self.box = box = Path(tempfile.mkdtemp(dir=scratch))
        stubs = box / 'stubs'
        stubs.mkdir()
        for tool in TOOLS:
            if tool != without:
                (stubs / tool).symlink_to(shutil.which(tool))
        # peil reaches PATH only through install.sh and GITHUB_PATH.
        for path, text in ((stubs / 'curl', CURL), (box / 'peil', PEIL)):
            path.write_text(f'#!{sys.executable} -I\nBOX = {str(box)!r}\n{text}')
            path.chmod(0o755)
        (box / 'plan.out').write_bytes(plan)
        (box / 'install.sh').write_text(INSTALL.format(box=box, status=1 if fail == 'install' else 0))
        self.save({'install_url': INSTALL_URL, 'github_token': GITHUB_TOKEN, 'bot': BOT, 'comments': list(comments),
                   'current': current, 'fail': fail, 'peil_exit': peil_exit})
        self.temp = box / 'runner temp'
        self.temp.mkdir()
        checkout = jobs[job]['steps'][0]['with']
        clone = box / 'work'
        git(box, 'clone', '-q', '--depth', str(depth or checkout.get('fetch-depth', 1)),
            (scratch / repo).as_uri(), str(clone))
        self.values = {
            'inputs.config': 'peil.toml', 'secrets.PEIL_API_TOKEN': token, 'github.token': GITHUB_TOKEN,
            'github.api_url': 'https://api.example.test', 'github.repository': 'Back-to-code/x',
            'github.event.pull_request.number': '7', 'github.event.pull_request.head.sha': HEAD,
            'github.sha': 'c' * 40,
        }
        self.outputs, self.ran, self.log, self.failed_step = {}, [], '', None
        paths = [str(stubs)]
        for step in jobs[job]['steps'][1:]:
            if not CONDITIONS[step.get('if')](self.outputs):
                continue
            self.ran.append(step['name'])
            files = {name: box / name for name in ('GITHUB_OUTPUT', 'GITHUB_PATH')}
            for path in files.values():
                path.write_text('')
            env = {'PATH': ':'.join(paths), 'HOME': str(box), 'RUNNER_TEMP': str(self.temp),
                   'GIT_CONFIG_GLOBAL': os.devnull, 'LC_ALL': 'C'}
            env |= {name: str(path) for name, path in files.items()}
            for scope in (workflow, jobs[job], step):
                env |= {name: self.fill(str(text)) for name, text in scope.get('env', {}).items()}
            shell = step.get('shell', workflow.get('defaults', {}).get('run', {}).get('shell'))
            result = subprocess.run([shutil.which('bash'), *SHELLS[shell], '-c', step['run']], cwd=clone, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
            self.log += result.stdout.decode(errors='replace')
            if 'id' in step:
                lines = files['GITHUB_OUTPUT'].read_text().splitlines()
                self.outputs |= {f"{step['id']}.{line.split('=', 1)[0]}": line.split('=', 1)[1] for line in lines}
            paths = files['GITHUB_PATH'].read_text().split('\n')[:-1] + paths
            if result.returncode:
                self.failed_step = step['name']
                break
        self.comments = json.loads((box / 'state.json').read_text())['comments']
        self.calls = self.read_log('calls.jsonl')
        self.peil = self.read_log('peil.jsonl')
        self.writes = [call['method'] for call in self.calls if call['method'] != 'GET']
        self.installed = (box / 'install.env').exists()
        for call in self.calls:
            check(int(call['options'].get('--max-time', 0)) > 0, f"no time limit on {call['url']}")
            check(TOKEN not in json.dumps(call), f"the Peil token reaches curl for {call['url']}")
        if self.installed:
            installer = (box / 'install.env').read_text()
            check(TOKEN not in installer and GITHUB_TOKEN not in installer, 'a token reaches install.sh')
            check(f'PEIL_INSTALL_DIR={self.temp}/' in installer, 'peil is installed outside RUNNER_TEMP')
        for posted in self.comments:
            check(TOKEN not in posted['body'], 'the Peil token is in a comment')

    def save(self, state):
        (self.box / 'state.json').write_text(json.dumps(state))

    def fill(self, text):
        def value(match):
            if match[1].startswith('steps.'):
                _, step, _, name = match[1].split('.')
                return self.outputs.get(f'{step}.{name}', '')
            return self.values[match[1]]
        return re.sub(r'\$\{\{ (.+?) \}\}', value, text)

    def read_log(self, name):
        path = self.box / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def body(self):
        ours = [c['body'] for c in self.comments if c['user']['login'] == BOT and c['body'].startswith(MARKER)]
        equal(len(ours), 1, 'number of plan comments')
        return ours[0]

    def posted_plan(self):
        return self.body().split('\n```\n', 1)[1].rsplit('\n```', 1)[0]


cases = []


def case(name):
    def add(function):
        cases.append((name, function))
        return function
    return add


# The interface and the parts of a job that only GitHub can run.

@case('the inputs are config, runner and apply_branch, all optional')
def _():
    equal({name: (spec['type'], spec['default'], spec.get('required', False)) for name, spec in call['inputs'].items()},
          {'config': ('string', 'peil.toml', False), 'runner': ('string', 'self-hosted', False),
           'apply_branch': ('string', '', False)}, 'inputs')


@case('PEIL_API_TOKEN is the only secret, and optional')
def _():
    equal({name: spec['required'] for name, spec in call['secrets'].items()}, {'PEIL_API_TOKEN': False}, 'secrets')
    equal(set(re.findall(r'\bsecrets\b(?!:)[^\s})]*', source)), {'secrets.PEIL_API_TOKEN'}, 'uses of secrets')
    check('tojson' not in source.lower(), 'the workflow uses toJSON')


@case('only the plan and apply steps hold the Peil token')
def _():
    holders = [(job, step.get('name')) for job in jobs for step in jobs[job]['steps'] if 'secrets.' in json.dumps(step)]
    equal(holders, [('plan', 'plan-config'), ('apply', 'apply-config')], 'steps with the token')
    for scope in (workflow, *jobs.values()):
        check('env' not in scope, 'env is set for a whole job or workflow')


@case('the plan job runs on pull requests only and never applies')
def _():
    equal(jobs['plan']['if'], "github.event_name == 'pull_request'", 'if')
    check('peil apply' not in json.dumps(jobs['plan']), 'the plan job applies')


@case('the apply job runs on a push to apply_branch, or to the default branch without one')
def _():
    equal(jobs['apply']['if'], "github.event_name == 'push' && github.ref == format('refs/heads/{0}', "
          'inputs.apply_branch || github.event.repository.default_branch)', 'if')


@case('the apply job checks out the tip of the branch')
def _():
    equal(jobs['apply']['steps'][0],
          {'uses': CHECKOUT, 'with': {'ref': '${{ github.ref }}', 'persist-credentials': False}}, 'checkout')


@case('the plan job checks out the merge commit')
def _():
    equal(jobs['plan']['steps'][0],
          {'uses': CHECKOUT, 'with': {'fetch-depth': 2, 'persist-credentials': False}}, 'checkout')


@case('a new push cancels the plan of the same pull request and config only')
def _():
    equal(jobs['plan']['concurrency'], {
        'group': 'peil-plan-${{ github.repository }}-${{ github.event.pull_request.number }}-${{ inputs.config }}',
        'cancel-in-progress': True}, 'concurrency')


@case('applies of one config wait for each other')
def _():
    equal(jobs['apply']['concurrency'], {
        'group': 'peil-apply-${{ github.repository }}-${{ inputs.config }}', 'cancel-in-progress': False}, 'concurrency')
    check('concurrency' not in workflow, 'concurrency is set for the whole workflow')


@case('both jobs have the runner input, a time limit and minimum permissions')
def _():
    equal(workflow['name'], 'peil', 'name')
    equal(workflow['permissions'], {'contents': 'read'}, 'workflow permissions')
    equal(jobs['plan']['permissions'], {'contents': 'read', 'pull-requests': 'write'}, 'plan permissions')
    equal(jobs['apply']['permissions'], {'contents': 'read'}, 'apply permissions')
    equal({name: job['timeout-minutes'] for name, job in jobs.items()}, {'plan': 10, 'apply': 15}, 'time limits')
    equal({job['runs-on'] for job in jobs.values()}, {'${{ inputs.runner }}'}, 'runs-on')


@case('no script contains an expression, and every step with one has a kebab-case name')
def _():
    for step in (step for job in jobs.values() for step in job['steps'] if 'run' in step):
        check('${{' not in step['run'], f"{step.get('name')} interpolates in run")
        check(re.fullmatch(r'[a-z]+(-[a-z]+)*', step.get('name', '')), f"step name {step.get('name')!r}")


@case('a failure early in a pipe fails the step')
def _():
    equal(workflow['defaults'], {'run': {'shell': 'bash'}}, 'defaults')


@case('install, plan and comment run on a changed config only')
def _():
    equal({step['name']: step.get('if') for step in jobs['plan']['steps'][1:]}, {
        'check-config': None, 'install-peil': CHANGED, 'plan-config': CHANGED, 'comment-plan': CHANGED,
        'fail-on-failed-plan': PLAN_FAILED}, 'conditions')


# The change check.

@case('a changed config is planned and posted')
def _():
    run = Run('plan')
    equal(run.failed_step, None, 'failed step')
    equal(run.peil, [{'args': ['plan', '--config', 'peil.toml'], 'token': TOKEN}], 'peil calls')
    equal(run.writes, ['POST'], 'writes')
    equal(run.posted_plan(), '1 monitor to create', 'plan')
    check(HEAD in run.body(), 'the comment does not name the head commit')
    check('failed' not in run.body(), 'the comment says the plan failed')


for repo in ('unchanged', 'changed-on-base'):
    @case(f'a config that is {repo} installs and posts nothing, also without a token')
    def _(repo=repo):
        run = Run('plan', repo=repo, token='')
        equal((run.failed_step, run.ran), (None, ['check-config']), 'steps')
        equal(run.calls, [], 'network calls')


@case('a deleted config counts as changed and fails the job')
def _():
    run = Run('plan', repo='deleted')
    equal(run.failed_step, 'fail-on-failed-plan', 'failed step')
    check('cannot read peil.toml' in run.body(), 'the comment lacks the reason')


@case('a change check that cannot compare fails the job')
def _():
    run = Run('plan', depth=1)
    equal(run.failed_step, 'check-config', 'failed step')
    equal(run.outputs, {}, 'outputs')
    check('::error::Cannot compare peil.toml' in run.log, 'the log lacks the reason')


# Installing and starting peil.

for job in ('plan', 'apply'):
    for fail in ('download', 'download-timeout', 'install'):
        @case(f'{job}: a failure in {fail} stops the job before peil runs')
        def _(job=job, fail=fail):
            run = Run(job, fail=fail)
            equal(run.failed_step, 'install-peil', 'failed step')
            equal(run.peil, [], 'peil calls')
            equal(run.installed, fail == 'install', 'install.sh ran')
            equal([call['url'] for call in run.calls], [INSTALL_URL], 'network calls')

    @case(f'{job}: an empty token stops the job with its name')
    def _(job=job):
        run = Run(job, token='')
        equal(run.failed_step, f'{job}-config', 'failed step')
        equal(run.peil, [], 'peil calls')
        check('::error::PEIL_API_TOKEN is empty' in run.log, 'the log does not name PEIL_API_TOKEN')
        equal(run.writes, [], 'writes')


@case('a runner without jq stops the plan with its name')
def _():
    run = Run('plan', without='jq')
    equal((run.failed_step, run.peil), ('plan-config', []), 'failed step and peil calls')
    check('::error::jq is required' in run.log, 'the log does not name jq')


@case('apply applies the config and logs the commit')
def _():
    run = Run('apply')
    equal(run.failed_step, None, 'failed step')
    equal(run.peil, [{'args': ['apply', '--config', 'peil.toml', '--yes'], 'token': TOKEN}], 'peil calls')
    commit = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=run.box / 'work', capture_output=True, text=True).stdout
    check(f'Applying peil.toml at commit {commit}' in run.log, 'the log does not name the commit')


@case('a failed apply fails the job')
def _():
    run = Run('apply', peil_exit=3)
    equal((run.failed_step, len(run.peil)), ('apply-config', 1), 'failed step and number of peil calls')


# The comment.

@case('a failed plan is posted and fails the job')
def _():
    run = Run('plan', peil_exit=3)
    equal(run.failed_step, 'fail-on-failed-plan', 'failed step')
    check('**plan failed (exit 3)**' in run.body(), 'the comment does not say the plan failed')
    equal(run.posted_plan(), '1 monitor to create\npeil says why', 'plan')


@case('a second plan updates the comment')
def _():
    run = Run('plan', comments=[comment(1, 'octocat', 'Hello'), comment(2, BOT, f'{MARKER}\nold')])
    equal((run.failed_step, run.writes, len(run.comments)), (None, ['PATCH'], 2), 'result')
    equal(run.posted_plan(), '1 monitor to create', 'plan')


@case('the comment is found on page two')
def _():
    others = [comment(number, 'octocat', 'Hello') for number in range(1, 101)]
    run = Run('plan', comments=[*others, comment(500, BOT, f'{MARKER}\nold')])
    equal((run.failed_step, run.writes, len(run.comments)), (None, ['PATCH'], 101), 'result')


@case("a person's comment with the marker is left alone")
def _():
    theirs = comment(1, 'octocat', f'{MARKER}\nmine')
    run = Run('plan', comments=[theirs])
    equal((run.writes, run.comments[0]), (['POST'], theirs), 'result')
    run.body()


@case('our other comments, and those for another config, are left alone')
def _():
    others = [comment(1, BOT, f'See {MARKER}'), comment(2, BOT, '<!-- peil-plan: web/peil.toml -->\nother')]
    run = Run('plan', comments=others)
    equal((run.writes, run.comments[:2]), (['POST'], others), 'result')


@case('a plan of an old head leaves the comment alone')
def _():
    newer = comment(1, BOT, f'{MARKER}\nnewer')
    run = Run('plan', current=NEWER, comments=[newer])
    equal((run.failed_step, run.writes, run.comments), (None, [], [newer]), 'result')
    check('the comment stays as it is' in run.log, 'the log does not say so')


for fail in ('head', 'head-missing', 'list', 'write'):
    @case(f'a failure in {fail} on the GitHub API fails the job')
    def _(fail=fail):
        run = Run('plan', fail=fail)
        equal((run.failed_step, run.comments), ('comment-plan', []), 'result')
        equal(run.writes, ['POST'] if fail == 'write' else [], 'writes')


@case('a failed update fails the job')
def _():
    equal(Run('plan', fail='write', comments=[comment(1, BOT, MARKER)]).failed_step, 'comment-plan', 'failed step')


# Length and redaction.

line = 'x' * 99 + '\n'
CUT = 'Plan cut at 60,000 bytes.'


@case('a plan of exactly 60,000 bytes is posted whole')
def _():
    plan = line * (BUDGET // 100)
    run = Run('plan', plan=plan.encode())
    check(run.posted_plan() + '\n' == plan, 'the posted plan is not the whole plan')
    check(CUT not in run.body(), 'the comment says the plan is cut')


@case('a plan one byte over is cut to 60,000 with a line that says so')
def _():
    plan = line * (BUDGET // 100 - 1) + 'x' * 101
    run = Run('plan', plan=plan.encode())
    check(run.posted_plan() == plan[:BUDGET], 'the posted plan is not the first 60,000 bytes')
    check(run.body().rstrip().endswith(f'{CUT} The log of this job has all of it.'), 'the cut line is missing')
    check(plan in run.log, 'the log lacks the full plan')


@case('a plan too large for one argument is cut too')
def _():
    equal(len(Run('plan', plan=line.encode() * 30000).posted_plan()), BUDGET - 1, 'length')


@case('a cut inside a character drops that character')
def _():
    for before in (1, 2, 3):
        plan = line * (BUDGET // 100 - 1) + 'x' * (100 - before) + '\U0001f600 end\n'
        posted = Run('plan', plan=plan.encode()).posted_plan()
        check(posted == plan[:BUDGET - before], f'cut {before} bytes in, the plan ends with {posted[-5:]!r}')


@case('the token is redacted in the comment and the log')
def _():
    run = Run('plan', plan=f'url = {TOKEN}, again {TOKEN}\n'.encode())
    equal(run.posted_plan(), 'url = [redacted], again [redacted]', 'plan')
    check(TOKEN not in run.log, 'the token is in the log')


@case('a cut inside the token posts no part of it')
def _():
    plan = line * (BUDGET // 100 - 1) + 'x' * 95 + TOKEN + line
    posted = Run('plan', plan=plan.encode()).posted_plan()
    check(posted.endswith('x[reda'), f'the plan ends with {posted[-20:]!r}')


failed = 0
with tempfile.TemporaryDirectory() as directory:
    scratch = Path(directory).resolve()
    pull_request_repo(scratch / 'changed', {'peil.toml': 'two'}, {'base.txt': 'two'})
    pull_request_repo(scratch / 'unchanged', {'app.txt': 'two'}, {'base.txt': 'two'})
    pull_request_repo(scratch / 'changed-on-base', {'app.txt': 'two'}, {'peil.toml': 'two'})
    pull_request_repo(scratch / 'deleted', {'peil.toml': None}, {'base.txt': 'two'})
    for name, function in cases:
        try:
            function()
            problem = None
        except Exception as error:  # One broken case must not hide the others.
            problem = f'{type(error).__name__}: {error}'
        failed += problem is not None
        print(('ok   ' if problem is None else 'FAIL ') + name + ('' if problem is None else f'\n     {problem}'))
sys.exit(1 if failed else 0)
