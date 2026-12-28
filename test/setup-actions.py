#!/usr/bin/env python3
"""Check the setup actions, and what they do against a broken cache server.

The first part reads the action.yml files and works out which steps run on each kind of
runner. The second runs the restore and save programs of actions/cache against a local
stub, then the actions' own emptying step.

ACTIONS_CACHE_DIR is a checkout of actions/cache at the SHA the setup actions pin.
"""

import concurrent.futures
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ACTIONS = ("setup-node", "setup-pnpm", "setup-php", "setup-go", "setup-dart", "setup-flutter")
INSTALL_STEPS = ("npm-ci", "pnpm-install", "composer-install", "go-mod-download", "dart-pub-get", "flutter-pub-get")
EMPTY = 'bash "$GITHUB_ACTION_PATH/../lib/empty-cache.sh"'
DETECT = ("detect-vm-cache", {"run": 'bash "$GITHUB_ACTION_PATH/../lib/vm-cache.sh"', "shell": "bash"})

failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


# ---------- which steps run ----------


def load(action):
    return yaml.safe_load((ROOT / action / "action.yml").read_text())["runs"]["steps"]


def evaluate(expression, context):
    """Work out an `if:` made of ==, !=, &&, ||, parentheses, strings and contexts."""
    tokens = re.findall(r"==|!=|&&|\|\||\(|\)|'[^']*'|[A-Za-z_][\w.-]*|\S", expression)
    words = []
    for token in tokens:
        if token in ("==", "!=", "(", ")"):
            words.append(token)
        elif token in ("&&", "||"):
            words.append("and" if token == "&&" else "or")
        elif token.startswith("'"):
            words.append(repr(token[1:-1]))
        elif token == "runner.environment" or token.startswith(("steps.", "env.")):
            words.append(repr(context.get(token, "")))
        else:
            raise ValueError(f"cannot read {token!r} in {expression!r}")
    return bool(eval(" ".join(words), {"__builtins__": {}}))


def label(step):
    return step.get("name") or step.get("id") or step["uses"].split("@")[0]


def simulate(steps, runner, variable, cache_hit="", env=None):
    """The steps that run, in order. Every cache step ends with `cache_hit`."""
    context = {"runner.environment": runner}
    context.update({f"env.{name}": value for name, value in (env or {}).items()})
    ran = []
    for step in steps:
        if "if" in step and not evaluate(step["if"], context):
            continue
        ran.append(step)
        name = step.get("id")
        if name == "vm":
            context["steps.vm.outputs.enabled"] = "true" if variable else ""
        elif step.get("uses", "").startswith("actions/cache@"):
            context[f"steps.{name}.outputs.cache-hit"] = cache_hit
        elif name:
            context[f"steps.{name}.outputs.dir"] = "/some/dir"
    return ran


def shown(step):
    """A step as the expected lists write it: its label and the values that matter."""
    values = {key: step[key] for key in ("with", "env", "working-directory", "continue-on-error", "shell") if key in step}
    if "uses" in step:
        values["uses"] = step["uses"].split("@")[0]
    if "run" in step and "\n" not in step["run"].strip():
        values["run"] = step["run"].strip()
    return label(step), values


def uses(action, name=None, **with_):
    return name or action, {"uses": action, **({"with": with_} if with_ else {})}


def shell(name, run=None, directory=False, **env):
    values = {"shell": "bash"}
    if run:
        values["run"] = run
    if directory:
        values["working-directory"] = "${{ inputs.working-directory }}"
    if env:
        values["env"] = env
    return name, values


def cache(name, path, key, restore=None):
    values = {"uses": "actions/cache", "continue-on-error": True, "with": {"path": path, "key": key}}
    if restore:
        values["with"]["restore-keys"] = restore
    return name, values


def empty(name, path):
    return shell(name, EMPTY, CACHE_PATHS=path)


def claim(name, folder):
    return shell(name, 'bash "$GITHUB_ACTION_PATH/../lib/claim-cache.sh"', CACHE_ID=folder)


def lock_hash(lock):
    return "${{ hashFiles(format('{0}/" + lock + "', inputs.working-directory)) }}"


# ----- setup-node -----
NODE = {"node-version": "${{ inputs.node-version }}"}
NODE_PLAIN = uses("actions/setup-node", **NODE, **{"package-manager-cache": False})
NODE_HOSTED = uses(
    "actions/setup-node", **NODE, cache="npm",
    **{"cache-dependency-path": "${{ inputs.working-directory }}/package-lock.json"},
)
NPM_CI = shell("npm-ci", "npm ci --prefer-offline --no-audit --no-fund", directory=True)
NPM_DIR = "${{ steps.npm-cache-dir.outputs.dir }}"
NPM_KEY = "node-cache-${{ runner.os }}-${{ steps.npm-cache-dir.outputs.arch }}-npm-" + lock_hash("package-lock.json")
NPM_VM = [
    NODE_PLAIN,
    shell("resolve-npm-cache-dir"),
    claim("claim-npm-cache", NPM_DIR),
    cache("restore-npm-cache", NPM_DIR, NPM_KEY),
    empty("empty-npm-cache", NPM_DIR),
    NPM_CI,
]

# ----- setup-pnpm -----
PNPM_START = [
    uses("actions/setup-node", **NODE),
    shell("enable-pnpm", PNPM_VERSION="${{ inputs.pnpm-version }}"),
]
PNPM_HOST_STORE = shell(
    "point-pnpm-at-host-store",
    'pnpm config set store-dir "$HOME/.local/share/pnpm/store" --location=global', directory=True,
)
STORE_DIR = "${{ steps.store.outputs.dir }}"
PNPM_CACHE = [
    shell("store", 'echo "dir=$(pnpm store path)" >> "$GITHUB_OUTPUT"', directory=True),
    cache("pnpm-cache", STORE_DIR, "pnpm-store-" + lock_hash("pnpm-lock.yaml"), "pnpm-store-"),
]
PNPM_INSTALL = shell("pnpm-install", "pnpm install --frozen-lockfile --prefer-offline", directory=True)
PNPM_VM = [PNPM_CACHE[0], claim("claim-pnpm-store", STORE_DIR), PNPM_CACHE[1], empty("empty-pnpm-store", STORE_DIR), PNPM_INSTALL]

# ----- setup-php -----
SELECT_PHP = shell("select-php")
HOSTED_PHP = uses(
    "shivammathur/setup-php", "setup-php",
    **{"php-version": "${{ inputs.php-version }}", "extensions": "${{ inputs.extensions }}",
       "coverage": "${{ inputs.coverage }}", "tools": "none"},
)
COMPOSER_DIR = "${{ steps.composer-cache-dir.outputs.dir }}"
COMPOSER_CACHE = [
    shell("resolve-composer-cache-dir", 'echo "dir=$(composer config --global cache-files-dir)" >> "$GITHUB_OUTPUT"'),
    cache(
        "restore-composer-cache", COMPOSER_DIR,
        "composer-dl-${{ inputs.php-version }}-" + lock_hash("composer.lock"),
        "composer-dl-${{ inputs.php-version }}-",
    ),
]
ANALYSIS_PATHS = "~/.cache/*phpstan*\n~/.cache/*rector*\n/tmp/phpstan\n/tmp/rector_cached_files\n"
ANALYSIS_PREFIX = "php-analysis-${{ inputs.php-version }}:${{ inputs.working-directory }}:${{ github.job }}/"
COMPOSER_INSTALL = ("composer-install", {
    "shell": "bash", "working-directory": "${{ inputs.working-directory }}", "env": {"XDEBUG_MODE": "off"},
})
PHP_VM = [
    COMPOSER_CACHE[0],
    claim("claim-composer-cache", COMPOSER_DIR),
    COMPOSER_CACHE[1],
    empty("empty-composer-cache", COMPOSER_DIR),
    claim("claim-php-analysis-cache", "php-analysis"),
    cache(
        "restore-php-analysis-cache", ANALYSIS_PATHS,
        ANALYSIS_PREFIX + "${{ github.run_id }}-${{ github.run_attempt }}", ANALYSIS_PREFIX,
    ),
    empty("empty-php-analysis-cache", ANALYSIS_PATHS),
    COMPOSER_INSTALL,
]

# ----- setup-go -----
GO_START = [
    uses("actions/setup-go", **{"go-version": "${{ inputs.go-version }}", "cache": False}),
    shell("create-module-cache-dir", "mkdir -p ~/go/pkg/mod"),
]
GO_KEY = "go-mod-" + lock_hash("go.sum")
LOCAL_CACHE = ("cache", {
    "uses": "j3hempsey-actions/local-cache",
    "with": {"path": "~/go/pkg/mod", "key": GO_KEY, "skip-failure": True},
    "env": {"CACHE_DIR": "/home/runner/.cache"},
})
GO_DOWNLOAD = shell("go-mod-download", "go mod download", directory=True)
GO_VM = [
    claim("claim-go-module-cache", "~/go/pkg/mod"),
    cache("restore-go-module-cache", "~/go/pkg/mod", GO_KEY, "go-mod-"),
    empty("empty-go-module-cache", "~/go/pkg/mod"),
    GO_DOWNLOAD,
]

# ----- setup-dart and setup-flutter -----
DART_SDK = uses("dart-lang/setup-dart", sdk="${{ inputs.sdk }}")
FLUTTER_SDK = [
    uses("subosito/flutter-action", "resolve-flutter-sdk", **{
        "flutter-version": "${{ inputs.flutter-version }}", "channel": "${{ inputs.channel }}",
        "cache-path": "${{ runner.tool_cache }}/flutter/:channel:-:version:-:arch:-:sha256:",
        "cache": False, "dry-run": True,
    }),
    shell(
        "install-checked-flutter-sdk", 'bash "$GITHUB_ACTION_PATH/../lib/flutter-sdk.sh"',
        CHANNEL="${{ steps.sdk.outputs.CHANNEL }}", VERSION="${{ steps.sdk.outputs.VERSION }}",
        ARCHITECTURE="${{ steps.sdk.outputs.ARCHITECTURE }}", SDK_DIR="${{ steps.sdk.outputs.CACHE-PATH }}",
    ),
    uses("subosito/flutter-action", **{
        "flutter-version": "${{ steps.sdk.outputs.VERSION }}", "channel": "${{ steps.sdk.outputs.CHANNEL }}",
        "cache-path": "${{ steps.sdk.outputs.CACHE-PATH }}", "cache": False,
    }),
]
PUB_DIR = "${{ steps.pub-cache-dir.outputs.dir }}"
PUB_VM = [
    shell("resolve-pub-cache-dir", 'echo "dir=${PUB_CACHE:-$HOME/.pub-cache}" >> "$GITHUB_OUTPUT"'),
    claim("claim-pub-cache", PUB_DIR),
    cache("restore-pub-cache", PUB_DIR,"pub-cache-" + lock_hash("pubspec.lock"), "pub-cache-"),
    empty("empty-pub-cache", PUB_DIR),
]
DART_GET = shell("dart-pub-get", "dart pub get", directory=True)
FLUTTER_GET = shell("flutter-pub-get", "flutter pub get", directory=True)

# action: (self-hosted, GitHub-hosted, self-hosted with the variable, GitHub-hosted with it).
# The first two are the steps from before RUNWAY_CACHE_URL; `detect-vm-cache` is left out
# of all four and checked on its own.
EXPECTED = {
    "setup-node": ([NODE_PLAIN, NPM_CI], [NODE_HOSTED, NPM_CI], NPM_VM, NPM_VM),
    "setup-pnpm": (
        [*PNPM_START, PNPM_HOST_STORE, PNPM_INSTALL],
        [*PNPM_START, *PNPM_CACHE, PNPM_INSTALL],
        [*PNPM_START, PNPM_HOST_STORE, *PNPM_VM],
        [*PNPM_START, *PNPM_VM],
    ),
    "setup-php": (
        [SELECT_PHP, COMPOSER_INSTALL],
        [HOSTED_PHP, *COMPOSER_CACHE, COMPOSER_INSTALL],
        [SELECT_PHP, *PHP_VM],
        [HOSTED_PHP, *PHP_VM],
    ),
    "setup-go": (
        [*GO_START, LOCAL_CACHE, GO_DOWNLOAD],
        [*GO_START, LOCAL_CACHE, GO_DOWNLOAD],
        [*GO_START, *GO_VM],
        [*GO_START, *GO_VM],
    ),
    "setup-dart": (
        [DART_SDK, DART_GET], [DART_SDK, DART_GET],
        [DART_SDK, *PUB_VM, DART_GET], [DART_SDK, *PUB_VM, DART_GET],
    ),
    "setup-flutter": (
        [*FLUTTER_SDK, FLUTTER_GET], [*FLUTTER_SDK, FLUTTER_GET],
        [*FLUTTER_SDK, *PUB_VM, FLUTTER_GET], [*FLUTTER_SDK, *PUB_VM, FLUTTER_GET],
    ),
}
SCENARIOS = (("self-hosted", False), ("github-hosted", False), ("self-hosted", True), ("github-hosted", True))


def check_step_lists():
    for action in ACTIONS:
        steps = load(action)
        for (runner, variable), expected in zip(SCENARIOS, EXPECTED[action]):
            where = f"{action} on {runner} {'with' if variable else 'without'} the variable"
            ran = simulate(steps, runner, variable)
            listed = [shown(step) for step in ran]
            check(DETECT in listed, f"{where}: the variable is not read")
            listed = [step for step in listed if step != DETECT]
            if listed != expected:
                got = "\n    ".join(map(str, listed))
                want = "\n    ".join(map(str, expected))
                failures.append(f"{where}: other steps than expected\n  got:\n    {got}\n  want:\n    {want}")

            cached = [s for s in ran if s.get("uses", "").startswith("actions/cache@")]
            if variable:
                check(cached, f"{where}: no actions/cache step")
                check(not any("local-cache" in s.get("uses", "") for s in ran), f"{where}: runs local-cache")
            elif runner == "self-hosted":
                check(not cached, f"{where}: runs actions/cache")

        check(label(steps[-1]) in INSTALL_STEPS, f"{action}: the install step is not last")
        check("if" not in steps[-1] and "continue-on-error" not in steps[-1], f"{action}: the install step is conditional")


def check_emptying():
    """Every cache step that runs with the variable is followed by its own emptying step."""
    for action in ACTIONS:
        steps = load(action)
        for runner in ("self-hosted", "github-hosted"):
            for step in simulate(steps, runner, True):
                if not step.get("uses", "").startswith("actions/cache@"):
                    continue
                name = f"{action} {label(step)}"
                check(step.get("continue-on-error") is True, f"{name}: a failure fails the action")
                emptiers = [
                    s for s in steps[steps.index(step) + 1:]
                    if s.get("run") == EMPTY and s["env"]["CACHE_PATHS"] == step["with"]["path"]
                ]
                if len(emptiers) != 1:
                    failures.append(f"{name}: no step empties its folder")
                    continue
                for hit in ("", "true", "false"):
                    runs = emptiers[0] in simulate(steps, runner, True, cache_hit=hit)
                    check(runs == (hit == ""), f"{name}: emptying on cache-hit {hit!r} is {runs}")
                check(emptiers[0] not in simulate(steps, runner, False), f"{name}: empties without the variable")


def check_npm_dir_step():
    resolve = next((s for s in load("setup-node") if s.get("id") == "npm-cache-dir"), {})
    for line in ('dir=$(npm config get cache)', "arch=$(node -p 'os.arch()')"):
        check(line in resolve.get("run", ""), f"setup-node: resolve-npm-cache-dir does not write {line}")


# ---------- two projects in one job ----------

# The folder each resolve step gives, under the home folder.
FOLDERS = {
    "setup-node": ("npm-cache-dir", ".npm"),
    "setup-pnpm": ("store", ".local/share/pnpm/store"),
    "setup-php": ("composer-cache-dir", ".composer/cache"),
    "setup-go": (None, "go/pkg/mod"),
    "setup-dart": ("pub-cache-dir", ".pub-cache"),
    "setup-flutter": ("pub-cache-dir", ".pub-cache"),
}
JOBS = [
    ("setup-node", "setup-node"), ("setup-pnpm", "setup-pnpm"), ("setup-php", "setup-php"),
    ("setup-go", "setup-go"), ("setup-dart", "setup-dart"), ("setup-flutter", "setup-flutter"),
    ("setup-dart", "setup-flutter"), ("setup-flutter", "setup-dart"),
]


def call_action(action, project, root, failing):
    """Run one call on a VM. The shell scripts are real; restore and install only write files.

    A missing entry restores nothing; a failing cache leaves a half-extracted file.
    """
    home, temp = root / "home", root / "tmp"
    resolve, folder = FOLDERS[action]
    folder = home / folder
    context = {"runner.environment": "self-hosted"}
    if resolve:
        context[f"steps.{resolve}.outputs.dir"] = str(folder)

    def filled(text):
        text = re.sub(r"\$\{\{ *([\w.-]+) *\}\}", lambda match: context[match[1]], text)
        return text.replace("/tmp/phpstan", f"{temp}/phpstan").replace("/tmp/rector", f"{temp}/rector")

    for step in load(action):
        if "if" in step and not evaluate(step["if"], context):
            continue
        name = step.get("id")
        if step.get("uses", "").startswith("actions/cache@"):
            context[f"steps.{name}.outputs.cache-hit"] = ""
            paths = step["with"]["path"]
            if failing:
                for line in filled(paths).split():
                    half = Path(line.replace("~", str(home), 1).replace("*", "")) / "half"
                    half.parent.mkdir(parents=True, exist_ok=True)
                    half.write_text("x")
        elif "/../lib/" in step.get("run", "") and label(step) != "install-checked-flutter-sdk":
            output = root / "output"
            output.write_text("")
            env = {
                "PATH": os.environ["PATH"], "HOME": str(home), "RUNNER_TEMP": str(temp),
                "GITHUB_OUTPUT": str(output), "GITHUB_ACTION_PATH": str(ROOT / action),
                "RUNWAY_CACHE_URL": "http://cache.invalid",
                **{key: filled(value) for key, value in step.get("env", {}).items()},
            }
            subprocess.run(["bash", "-c", step["run"]], env=env, check=True, capture_output=True)
            for line in output.read_text().splitlines():
                key, value = line.split("=", 1)
                context[f"steps.{name}.outputs.{key}"] = value

    check(context.get("steps.vm.outputs.enabled") == "true", f"{action}: the job does not see the cache server")

    # What the install step downloads, and what an analysis run after it leaves.
    installed = [folder / project]
    if action == "setup-php":
        installed += [home / ".cache/phpstan" / project, temp / "phpstan" / project]
    for file in installed:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x")
    return installed


def check_two_projects(scratch):
    for number, (first, second) in enumerate(JOBS):
        for failing in (False, True):
            where = f"{first} then {second}, cache {'failing' if failing else 'missing'}"
            root = scratch / f"job-{number}-{failing}"
            (root / "tmp").mkdir(parents=True)
            installed = call_action(first, "one", root, failing)
            check(not list(root.rglob("half")), f"{where}: the first call keeps a half restore")
            call_action(second, "two", root, failing)
            check(not list(root.rglob("half")), f"{where}: the second call keeps a half restore")
            for file in installed:
                check(file.exists(), f"{where}: {file.relative_to(root)} of the first project is gone")


def check_analysis_keys():
    step = next((s for s in load("setup-php") if s.get("id") == "analysis-cache"), None)
    if not step:
        failures.append("setup-php: no PHPStan and Rector cache step")
        return
    key, restore = step["with"]["key"], step["with"].get("restore-keys", "")
    for part in ("${{ github.run_id }}", "${{ github.run_attempt }}"):
        check(part in key, f"analysis key lacks {part}")
        check(part not in restore, f"analysis restore key holds {part}")
    check(restore and key.startswith(restore), "analysis restore key is not a prefix of the key")
    check("," not in key, "a cache key may not hold a comma")

    def fill(template, values):
        return re.sub(r"\$\{\{ *([\w.-]+) *\}\}", lambda match: values[match[1]], template)

    combinations = [
        {"inputs.php-version": php, "inputs.working-directory": directory, "github.job": job,
         "github.run_id": "1", "github.run_attempt": "1"}
        for php in ("8", "8.4")
        for directory in (".", "api", "api/admin", "api-static")
        for job in ("static", "static-analysis", "admin")
    ]
    for one in combinations:
        for other in combinations:
            if one != other:
                check(
                    not fill(key, other).startswith(fill(restore, one)),
                    f"restore key {fill(restore, one)} matches the entry {fill(key, other)}",
                )


def check_workflow():
    workflow = yaml.safe_load((ROOT / ".github/workflows/pr-checks.yml").read_text())["jobs"]
    for job in ("setup-actions-test", "setup-actions"):
        check(job in workflow["ci-passed"]["needs"], f"ci-passed does not need {job}")

    steps = workflow.get("setup-actions", {}).get("steps", [])
    lookup = next((s for s in steps if s.get("uses", "").startswith("actions/cache/restore@")), None)
    if not lookup:
        failures.append("no step looks up the npm entry that setup-node saves")
        return

    def form(key):
        key = key.replace("${{ steps.npm-cache-dir.outputs.arch }}", "x64")
        return re.sub(r"format\('\{0\}/(npm/)?package-lock\.json', [\w.-]+\)", "LOCK", key)

    check(form(lookup["with"]["key"]) == form(NPM_KEY), "the workflow looks up another npm key than setup-node uses")
    check(lookup["with"].get("lookup-only") is True, "the npm lookup restores files")
    check(lookup["with"].get("fail-on-cache-miss") is True, "the npm lookup passes on a miss")


def check_pins():
    pins = set()
    for path in [*(ROOT / action / "action.yml" for action in ACTIONS), ROOT / ".github/workflows/pr-checks.yml"]:
        pins.update(re.findall(r"uses: actions/cache(?:/restore)?@(\S+)", path.read_text()))
    check(len(pins) == 1, f"actions/cache is pinned at {sorted(pins)}")


# ---------- the two shell scripts ----------


def check_variable(scratch):
    for value, expected in ((None, "enabled=\n"), ("", "enabled=\n"), ("http://cache.invalid", "enabled=true\n")):
        output = scratch / "vm-output"
        output.write_text("")
        env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output)}
        if value is not None:
            env["RUNWAY_CACHE_URL"] = value
        subprocess.run(["bash", str(ROOT / "lib/vm-cache.sh")], env=env, check=True)
        check(output.read_text() == expected, f"vm-cache.sh with {value!r} wrote {output.read_text()!r}")


def run_emptying(action, paths, home, path=None):
    """Run the action's own emptying step."""
    step = next(s for s in load(action) if s.get("run") == EMPTY)
    env = {
        "PATH": path or os.environ["PATH"], "HOME": str(home),
        "GITHUB_ACTION_PATH": str(ROOT / action), "CACHE_PATHS": paths,
    }
    result = subprocess.run(
        [shutil.which("bash"), "-c", step["run"].replace("bash ", f"{shutil.which('bash')} ", 1)],
        env=env, capture_output=True, text=True,
    )
    check(result.returncode == 0, f"emptying {paths!r} exits {result.returncode}: {result.stderr}")
    return result.stdout


def check_refused_paths(scratch):
    # Stubs stand in for the tools that delete, so a broken guard cannot harm the machine.
    stubs = scratch / "stubs"
    stubs.mkdir()
    called = scratch / "called"
    for name in ("chmod", "find", "rm"):
        stub = stubs / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{called}"\n')
        stub.chmod(0o755)
    home = scratch / "refused-home"
    home.mkdir()
    (scratch / "to-root").symlink_to("/")
    (scratch / "to-home").symlink_to(home)
    links = (str(scratch / "to-root"), str(scratch / "to-home"))
    for refused in ("/", "//", "/.", "/tmp/..", "relative/dir", ".", str(home), f"{home}/", "~/", *links):
        called.write_text("")
        output = run_emptying("setup-go", refused, home, path=str(stubs))
        check(not called.read_text(), f"emptying {refused!r} ran: {called.read_text()}")
        check("::warning::" in output, f"emptying {refused!r} says nothing")
    for nothing in ("", "\n"):
        called.write_text("")
        run_emptying("setup-go", nothing, home, path=str(stubs))
        check(not called.read_text(), f"emptying {nothing!r} ran: {called.read_text()}")


def check_emptied_paths(scratch):
    home = scratch / "home with space"
    temp = scratch / "tmp"
    gone = [
        home / ".cache/phpstan/result", home / ".cache/my phpstan/result", home / ".cache/.phpstan/result",
        home / ".cache/rector/nested/result", temp / "phpstan/result", temp / "rector_cached_files/result",
    ]
    kept = [home / ".cache/composer/files/package", home / "space/result"]
    for file in [*gone, *kept]:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x")
    # Go makes its module folders read-only.
    (home / ".cache/rector/nested").chmod(0o555)
    run_emptying("setup-php", ANALYSIS_PATHS.replace("/tmp/", f"{temp}/"), home)
    for file in gone:
        check(not file.exists(), f"{file.relative_to(scratch)} is still there")
    for file in kept:
        check(file.exists(), f"{file.relative_to(scratch)} was removed")

    # A path with a space, a glob with a space, a dotfile, and lines that match nothing.
    gone = [home / "plain dir/result", home / "globs/my cache/result", home / "globs/.hidden"]
    kept = [home / "plain/result", home / "dir/result", home / "globs/other/result"]
    for file in [*gone, *kept]:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x")
    output = run_emptying("setup-go", "~/plain dir\n~/globs/my *\n~/globs/.hid*\n~/none *\n~/none", home)
    check(not output, f"emptying paths that match nothing says {output!r}")
    for file in gone:
        check(not file.exists(), f"{file.relative_to(scratch)} is still there")
    for file in kept:
        check(file.exists(), f"{file.relative_to(scratch)} was removed")
    run_emptying("setup-go", "~/globs/*", home)
    check(not list((home / "globs/other").iterdir()), "a glob leaves a matched folder full")


def flutter_archive(path, text):
    """An archive that installs: only its hash can tell it from the real one."""
    program = path.parent / "flutter/bin/flutter"
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text(text)
    program.chmod(0o755)
    subprocess.run(["tar", "cJf", str(path), "-C", str(path.parent), "flutter"], check=True)
    shutil.rmtree(path.parent / "flutter")


def check_flutter_sdk(scratch):
    served = scratch / "flutter-served/flutter_infra_release/releases"
    served.mkdir(parents=True)
    archive = served / "sdk.tar.xz"
    flutter_archive(archive, "real")
    real = archive.read_bytes()
    flutter_archive(archive, "swapped")
    swapped = archive.read_bytes()
    release = {"channel": "stable", "version": "1.2.3", "archive": archive.name, "sha256": hashlib.sha256(real).hexdigest()}
    other = {**release, "channel": "beta", "archive": "beta.tar.xz"}
    (served / "releases_linux.json").write_text(json.dumps({"releases": [other, release]}))
    temp = scratch / "flutter-temp"
    temp.mkdir()
    tools = scratch / "flutter-tools"
    sdk = tools / "stable-1.2.3-x64-hash"
    program = sdk / "flutter/bin/flutter"
    asked = []
    race = []

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path.rsplit("/", 1)[1])
            if race and self.path.endswith(".tar.xz"):
                program.parent.mkdir(parents=True)
                program.write_text("other job")
                program.chmod(0o755)
            super().do_GET()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=scratch / "flutter-served"))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def install(**changes):
        asked.clear()
        env = {
            "PATH": os.environ["PATH"], "RUNNER_OS": "Linux", "RUNNER_TEMP": str(temp), "SDK_DIR": str(sdk),
            "CHANNEL": "stable", "VERSION": "1.2.3", "ARCHITECTURE": "x64",
            "FLUTTER_STORAGE_BASE_URL": f"http://127.0.0.1:{server.server_port}", **changes,
        }
        result = subprocess.run(["bash", str(ROOT / "lib/flutter-sdk.sh")], env=env, capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr

    def left():
        folders = tools.iterdir() if tools.exists() else ()
        return sorted(path.name for path in [*temp.iterdir(), *folders])

    try:
        archive.write_bytes(swapped)
        code, output = install()
        check(code == 1 and "::error::" in output and "sha256" in output, f"a swapped archive: exit {code}, {output}")
        check(not left(), f"a swapped archive leaves {left()}")

        archive.write_bytes(real)
        for case, changes in (("an unknown version", {"VERSION": "9.9.9"}), ("macOS", {"RUNNER_OS": "macOS"})):
            code, output = install(**changes)
            check(code != 0 and not left(), f"{case}: exit {code}, left {left()}, {output}")

        code, output = install(CHANNEL="master", VERSION="any")
        check(code == 0 and not asked, f"master: exit {code}, asked for {asked}, {output}")

        code, output = install()
        check(code == 0 and program.exists() and program.read_text() == "real", f"the real archive: exit {code}, {output}")
        check(left() == [sdk.name], f"the real archive leaves {left()}")
        code, output = install()
        check(code == 0 and not asked, f"an SDK that is there: exit {code}, asked for {asked}, {output}")

        shutil.rmtree(sdk, ignore_errors=True)
        sdk.mkdir()
        (sdk / "something").touch()
        code, output = install()
        check(code == 1 and "holds no Flutter SDK" in output, f"a folder without an SDK: exit {code}, {output}")

        shutil.rmtree(sdk)
        race.append(True)
        code, output = install()
        check(code == 0 and program.read_text() == "other job", f"another job was first: exit {code}, {output}")
        inside = [path.name for path in sdk.iterdir()]
        check(left() == [sdk.name] and inside == ["flutter"], f"another job was first: leaves {left()}, {inside}")
    finally:
        server.shutdown()


# ---------- against a broken cache server ----------

LIMIT = 180
KEY = "broken-cache-test"
BLOB = "/account/container/blob"


class Stub:
    """A cache server on 127.0.0.1 that misbehaves in one way."""

    def __init__(self, mode, archive=b""):
        self.mode = mode
        self.archive = archive
        self.upload = b""
        self.requests = []
        self.closing = threading.Event()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                stub.handle(self)

            do_HEAD = do_POST = do_PUT = do_PATCH = do_GET

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *args: None
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.closing.set()
        self.server.shutdown()
        self.server.server_close()

    def handle(self, request):
        method = request.command
        path = request.path.split("?")[0]
        body = request.rfile.read(int(request.headers.get("content-length") or 0))
        self.requests.append(f"{method} {path.rsplit('/', 1)[-1]}")
        if self.mode == "500":
            self.reply(request, 500, b'{"msg":"broken"}')
        elif path.endswith("/GetCacheEntryDownloadURL"):
            matched = KEY + "-older" if self.mode == "older-key" else KEY
            self.reply_json(request, ok=True, signed_download_url=self.url + BLOB, matched_key=matched)
        elif path.endswith("/CreateCacheEntry"):
            self.reply_json(request, ok=True, signed_upload_url=self.url + BLOB + "?sig=x")
        elif path.endswith("/FinalizeCacheEntryUpload"):
            self.reply_json(request, ok=True, entry_id="1")
        elif method == "PUT":
            self.upload = body
            self.reply(request, 201, b"", {"ETag": '"1"', "Last-Modified": "Wed, 23 Dec 2026 00:00:00 GMT"})
        else:
            self.send_file(request)

    def send_file(self, request):
        if self.mode == "headers-only":
            self.start(request, 200, {"Content-Length": "1000000"})
            self.closing.wait()
        elif self.mode == "closed-halfway":
            self.start(request, 200, {"Content-Length": str(len(self.archive))})
            request.wfile.write(self.archive[: len(self.archive) // 2])
            request.wfile.flush()
            request.close_connection = True
            request.connection.shutdown(socket.SHUT_RDWR)
        elif self.mode == "short-archive":
            self.reply(request, 200, self.archive[: len(self.archive) // 2])
        else:
            self.reply(request, 200, self.archive)

    def start(self, request, status, headers):
        request.send_response(status)
        for name, value in headers.items():
            request.send_header(name, value)
        request.end_headers()
        request.wfile.flush()

    def reply(self, request, status, body, headers=None):
        self.start(request, status, {**(headers or {}), "Content-Length": str(len(body))})
        if request.command != "HEAD":
            request.wfile.write(body)

    def reply_json(self, request, **fields):
        self.reply(request, 200, json.dumps(fields).encode(), {"Content-Type": "application/json"})


def closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def run_program(program, url, root):
    """Run dist/<program>/index.js as the runner would. Returns (exit code or None, seconds, output)."""
    workspace = root / "workspace"
    temp = root / "temp"
    workspace.mkdir(parents=True, exist_ok=True)
    temp.mkdir(exist_ok=True)
    for name in ("output", "state"):
        (root / name).write_text("")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "ACTIONS_CACHE_SERVICE_V2": "True",
        "ACTIONS_RESULTS_URL": url + "/",
        "ACTIONS_RUNTIME_TOKEN": "not-a-token",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_OUTPUT": str(root / "output"),
        "GITHUB_STATE": str(root / "state"),
        "RUNNER_TEMP": str(temp),
        "INPUT_PATH": "cache",
        "INPUT_KEY": KEY,
        "INPUT_RESTORE-KEYS": KEY,
    }
    script = Path(os.environ["ACTIONS_CACHE_DIR"]).resolve() / "dist" / program / "index.js"
    log = root / "log"
    started = time.monotonic()
    with open(log, "w") as out:
        process = subprocess.Popen(
            [shutil.which("node"), str(script)], cwd=workspace, env=env,
            stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            code = process.wait(timeout=LIMIT)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            code = None
    return code, time.monotonic() - started, log.read_text(errors="replace")


def fill_cache(root):
    folder = root / "workspace/cache"
    folder.mkdir(parents=True)
    for number in range(8):
        (folder / f"file-{number}").write_bytes(os.urandom(256 * 1024))


def cache_hit(root):
    """The `cache-hit` output of the restore program, empty when it gave none."""
    found = re.findall(r"^cache-hit<<(\S+)\n(.*?)\n\1$", (root / "output").read_text(), re.M | re.S)
    return found[-1][1] if found else ""


# mode: the `cache-hit` a restore must give
RESTORES = {
    "closed-port": "", "500": "", "headers-only": "", "closed-halfway": "", "short-archive": "",
    "complete": "true", "older-key": "false",
}
SAVES = ("closed-port", "500")


def run_case(program, mode, archive, scratch):
    root = scratch / f"{program}-{mode}"
    folder = root / "workspace/cache"
    if program == "save":
        fill_cache(root)
    else:
        # What a half-done extract leaves behind.
        folder.mkdir(parents=True)
        (folder / "leftover").write_text("x")
    stub = None if mode == "closed-port" else Stub(mode, archive)
    code, seconds, output = run_program(program, stub.url if stub else closed_port(), root)
    requests = stub.requests if stub else []
    if stub:
        stub.close()

    problems = []
    if code is None:
        problems.append(f"still running after {LIMIT} s")
    elif code != 0:
        problems.append(f"exit {code}")
    if stub and not requests:
        problems.append("the stub saw no request")
    if not stub and "ECONNREFUSED" not in output:
        problems.append("no sign that it tried the closed port")

    if program == "restore":
        hit = cache_hit(root)
        if hit != RESTORES[mode]:
            problems.append(f"cache-hit {hit!r}, expected {RESTORES[mode]!r}")
        steps = load("setup-go")
        emptier = next(s for s in steps if s.get("run") == EMPTY)
        if emptier in simulate(steps, "self-hosted", True, cache_hit=hit):
            run_emptying("setup-go", str(folder), root)
        left = sorted(os.listdir(folder)) if folder.is_dir() else []
        if RESTORES[mode] == "" and left:
            problems.append(f"left {len(left)} files in the cache folder")
        if RESTORES[mode] and len(left) != 9:
            problems.append(f"{len(left)} files in the cache folder, expected the 8 restored and the 1 before")
    return {
        "name": f"{program} {mode}", "seconds": seconds, "code": code,
        "requests": requests, "problems": problems, "output": output,
    }


def check_broken_cache(scratch):
    # A real archive, made by the save program itself, for the restore cases.
    root = scratch / "prepare"
    fill_cache(root)
    stub = Stub("ok")
    code, _, output = run_program("save", stub.url, root)
    stub.close()
    if code != 0 or not stub.upload:
        failures.append(f"could not make an archive (exit {code}):\n{output}")
        return

    cases = [("restore", mode) for mode in RESTORES] + [("save", mode) for mode in SAVES]
    with concurrent.futures.ThreadPoolExecutor(len(cases)) as pool:
        results = list(pool.map(lambda case: run_case(*case, stub.upload, scratch), cases))

    for result in results:
        verdict = "FAIL" if result["problems"] else "ok"
        print(f"{result['name']:24} {result['seconds']:6.1f} s  exit {result['code']}  {verdict}")
        if result["problems"]:
            tail = "\n".join(f"  | {line[:200]}" for line in result["output"].splitlines()[-8:])
            failures.append(
                f"{result['name']}: {'; '.join(result['problems'])}"
                f"\n  requests: {', '.join(result['requests']) or 'none'}\n{tail}"
            )


def main():
    check_step_lists()
    check_emptying()
    check_npm_dir_step()
    check_analysis_keys()
    check_workflow()
    check_pins()
    with tempfile.TemporaryDirectory() as temp:
        scratch = Path(temp).resolve()  # tar fails on paths through a symlink, as on macOS
        check_variable(scratch)
        check_refused_paths(scratch)
        check_emptied_paths(scratch)
        check_two_projects(scratch)
        check_flutter_sdk(scratch)
        if os.environ.get("ACTIONS_CACHE_DIR"):
            check_broken_cache(scratch)
        else:
            failures.append("set ACTIONS_CACHE_DIR to a checkout of actions/cache at the pinned SHA")

    for failure in failures:
        print(f"FAIL {failure}")
    print(f"{len(failures)} failures")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
