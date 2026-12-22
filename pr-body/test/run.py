"""Run pr-body's script on sample descriptions: python3 pr-body/test/run.py"""
import json
import subprocess
import sys
from pathlib import Path

import yaml

here = Path(__file__).resolve().parent
action = yaml.safe_load((here.parent / 'action.yml').read_text())
script = action['runs']['steps'][0]['with']['script']
default_headings = action['inputs']['headings']['default']
template = (here / 'template.md').read_text().replace('\nTicket:\n', '\nTicket: -\n')
fence = '```'
all_four = '## What and why\n## Proof\n## Choices\n## Risk\n'

harness = """
const [script, body, headings, login] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = [];
const core = { setFailed: m => out.push('FAIL ' + m), info: m => out.push('OK ' + m) };
Object.assign(process.env, { TICKET_LABEL: 'Ticket', WORD_LIMIT: '200', HEADINGS: headings });
const context = { payload: { pull_request: { body, user: { login } } }, repo: { owner: 'Back-to-code', repo: 'x' } };
new Function('core', 'context', script)(core, context);
process.stdout.write(out.join('\\n'));
"""

cases = [
    ('the filled-in template passes', template, default_headings, 'OK'),
    ('a body without headings fails', 'Ticket: -\nText.', default_headings, 'FAIL Missing headings'),
    ('headings inside a code fence fail', f'Ticket: -\n{fence}md\n{all_four}{fence}\n', default_headings, 'FAIL Missing headings'),
    ('headings inside a tilde fence fail', f'Ticket: -\n~~~md\n{all_four}~~~\n', default_headings, 'FAIL Missing headings'),
    ('headings after an unclosed fence fail', f'Ticket: -\n{fence}\n{all_four}', default_headings, 'FAIL Missing headings'),
    ('headings after a closed fence still count', f'Ticket: -\n{fence}\ncode\n{fence}\n{all_four}', default_headings, 'OK'),
    ('a longer closing fence closes the block', f'Ticket: -\n{fence}\ncode\n{fence}`\n{all_four}', default_headings, 'OK'),
    ('a tilde line does not close a backtick fence', f'Ticket: -\n{fence}\n~~~\n{all_four}', default_headings, 'FAIL Missing headings'),
    ('headings inside <details> fail', f'Ticket: -\n<details>\n\n{all_four}</details>\n', default_headings, 'FAIL Missing headings'),
    ('headings inside nested <details> fail', f'Ticket: -\n<details>\n<details></details>\n{all_four}</details>\n', default_headings, 'FAIL Missing headings'),
    ('headings after nested <details> still count', f'Ticket: -\n<details>\n<details></details>\n</details>\n{all_four}', default_headings, 'OK'),
    ('an inline mention of <details> hides nothing', f'Ticket: -\nNotes go in a <details> block.\n{all_four}', default_headings, 'OK'),
    ('a Ticket line inside <details> does not count', f'<details>\nTicket: -\n</details>\n{all_four}', default_headings, 'FAIL Add a Ticket'),
    ('a <details> tag inside a code fence hides nothing', f'Ticket: -\n{fence}html\n<details>\n{fence}\n{all_four}', default_headings, 'OK'),
    ('one missing heading is named', 'Ticket: -\n## What and why\n### proof\n## Choices\n', default_headings, 'FAIL Missing heading "## Risk".'),
    ('an empty headings input turns the check off', 'Ticket: -\nText.', '', 'OK'),
]

bump = ('Bumps softprops/action-gh-release from 3.0.5 to 3.0.6.\n<details>\n<summary>Changelog</summary>\n'
        '<li>Outputs (<a href="https://redirect.github.com/softprops/action-gh-release/issues/900">#900</a>).</li>\n'
        '</details>\n')
authors = [
    ('a dependabot pull request passes', bump, 'dependabot[bot]', 'OK PR body: no rules for dependabot[bot]'),
    ('a renovate pull request passes', bump, 'renovate[bot]', 'OK PR body: no rules for renovate[bot]'),
    ('a person with the same body fails', bump, 'octocat', 'FAIL Issue #900 is named but not closed'),
    ('another bot with the same body fails', bump, 'github-actions[bot]', 'FAIL Issue #900 is named but not closed'),
]
runs = [(name, body, headings, 'octocat', expected) for name, body, headings, expected in cases]
runs += [(name, body, default_headings, login, expected) for name, body, login, expected in authors]

failed = 0
for name, body, headings, login, expected in runs:
    result = subprocess.run(['node', '-e', harness], input=json.dumps([script, body, headings, login]),
                            capture_output=True, text=True, check=False)
    output = result.stdout or result.stderr
    ok = output.startswith(expected)
    failed += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f'\n     expected {expected!r}, got {output!r}'))
sys.exit(1 if failed else 0)
