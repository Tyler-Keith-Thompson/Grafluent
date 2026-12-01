#!/usr/bin/env python3
"""Planted-bug (mutation) testing with mutant schemata, run and cached by Bazel.

Mutants are written by hand, one file per module in scripts/mutants/<Module>.py, as a list of
`Mutant(name, file, old, new, mode)`. Every mutant is compiled into one build of a copy of the
checkout, each behind a runtime switch (mutant schemata), so the package is built once rather than
once per mutant:

    mode "expr":  old  ->  (__mutant(k) ? (new) : (old))   an expression
    mode "stmt":  old  ->  if __mutant(k) { new } else { old }   whole statements

A stmt mutant's `old` never starts with `defer`: in the else block, the defer would run when that
block ends rather than with its scope, changing the unmutated build, so the run refuses one. Mutate
the statements inside the defer instead. Nor does it start with a declaration (`let`, `var`): the
binding would exist only inside the else block, so code after it wouldn't build. Mutate the
initializer with an expr mutant instead.

`old` must occur once in the file, or `nth` picks the occurrence. `module` puts a mutant in another
module's file (Sources/<module>/<file>), for code the spec's module wires into; the spec's TESTS
then name the suites that reach it. The environment variable <PROJECT>_MUTANT (the project's name
in capitals) picks the live mutant.

Bazel runs them. The copy (BAZEL_WORK) holds the whole checkout with the schemata applied, and a
package, mutants/<Module>, of one `mutant_test` per mutant (tools/mutant_test.bzl). Each runs the
spec's bundles with its mutant live: their swift_test on the Mac, and their simulator tests
(SIMULATOR_TESTS, WATCH_SIMULATOR_TESTS, TVOS_SIMULATOR_TESTS, VISIONOS_SIMULATOR_TESTS, or a target
that runs in the simulator alone). A mutant is caught when a test fails, a bundle crashes, or one
runs past LIMIT seconds (120, or the spec's LIMIT); it survived when every test passes. A survivor
needs a test or a note saying why it is equivalent.

Pinned tests. scripts/mutants/<Module>.pins.json, committed, names the tests that caught each
mutant last time. A mutant's target runs those first and stops when they catch it; only when they
pass, or none are pinned, does it run every test, and the run pins whichever tests then caught it.
A caught mutant's result is cached like any test's: it runs again only when something its bundles
are built from changes (the tests, the code under test, the schemata, its pins), and then only its
pinned tests. A survivor's target fails, so it runs every time until it is caught. The remote cache
.bazelrc names shares the results between machines. `--all` runs every chosen mutant again.

    just mutate ShortestPaths              # mutants whose inputs changed
    just mutate ShortestPaths rotate       # the named ones
    just mutate ShortestPaths --all        # every mutant, ignoring cached results
    just mutate ShortestPaths --jobs 4     # how many mutants' tests run at once

Speed-reliant tests. A spec's bundle in PERFORMANCE_TESTS (scripts/modules.py) has a second
bundle, its Performance/ tests, which bound wall-clock time (`.timeLimit` on large inputs). Under
load from other work those bounds can fail on code no mutant changed, so the performance bundles
run only for the mutants every other test let through, one mutant at a time, through SwiftPM in a
second copy (WORK), and a failure there counts only once it is confirmed: the failing tests run
again unmutated, right away, and must pass, and then fail again under the mutant. A confirmed kill
is reported as "caught (timing)" when a time limit decided it, or "caught (perf)" when a performance
test's expectation failed. When the unmutated run fails too, or the mutant's second run passes, the
result is "INCONCLUSIVE" and the next run tries that mutant again. These verdicts hang on timing,
which Bazel can't cache, so they are stored in results/<Module>.json under the mutation directory
(see BASE), under a key hashing everything they depend on.

The copies live under the mutation directory (~/Library/Caches/<project>-mutation on macOS) and are
kept between runs, with an output base of their own, so later builds are incremental; files whose
contents did not change are not rewritten. The real sources are never written, save the pins file.
The copy's Bazel server is shut down when the run ends.
"""

import argparse
import atexit
import dataclasses
import hashlib
import itertools
import json
import os
import re
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The module graph (scripts/modules.py): the project's name, modules, test targets and test support.
TABLE = runpy.run_path(os.path.join(ROOT, "scripts", "modules.py"))
PROJECT = TABLE["PROJECT"]
TEST_SUPPORT = TABLE["TEST_SUPPORT"]
# The live mutant's number, and the run a test process belongs to (see reap).
MUTANT_VARIABLE = f"{PROJECT.upper()}_MUTANT"
RUN_VARIABLE = f"{PROJECT.upper()}_MUTATION_RUN"
# Outside the repository: root SwiftPM and Xcode builds manage .build/ and can delete files from
# a scratch copy kept there mid-run. <PROJECT>_MUTATION_DIR overrides the location.
BASE = os.environ.get(f"{PROJECT.upper()}_MUTATION_DIR") or os.path.join(
    os.path.expanduser("~/Library/Caches") if sys.platform == "darwin" else os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
    f"{PROJECT.lower()}-mutation")
# The pins the workspace resolves with: the same ones Bazel uses.
PINS = os.path.join("swift", "Package.resolved")
# One scratch copy per module, so runs on different modules proceed in parallel; runs on the same
# module take turns on that copy's lock. The module is the first positional argument.
_MODULE_ARG = next((a for a in sys.argv[1:] if not a.startswith("-")), "default")
WORK = os.path.join(BASE, "modules", _MODULE_ARG, "work")
RESULTS = os.path.join(BASE, "results")
SWIFT = ["env", "-u", "TOOLCHAINS", "xcrun", "--toolchain", "default", "swift"]
# The mutants' workspace: a copy of the whole Bazel workspace with the schemata applied and the
# mutant targets (write_targets). Bazel gives it an output base of its own, kept between runs so
# later builds are incremental; its server is shut down when the run ends.
BAZEL_WORK = os.path.join(BASE, "modules", _MODULE_ARG, "bazel")
# The Bazel inputs a simulator bundle's results also depend on, besides its sources (inputs_key).
BAZEL_INPUTS = ["MODULE.bazel", "MODULE.bazel.lock", ".bazelrc", ".bazelversion", "tools"]
# Test binaries run in an empty directory of their own, never the caller's (the project root under
# `just mutate`): a mutant that makes an absolute path relative would write into the project. One
# per run, since runs proceed in parallel and a file one leaves must not reach the next.
RUN_DIRECTORIES = os.path.join(BASE, "runs")
# Bump when the schemata, the runner or the stored format change meaning: every stored result
# is then stale.
STORE_VERSION = "3"

SWITCH = """\
// Generated by scripts/mutate.py in the mutation workspace only.
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

@usableFromInline let _activeMutant: Int = getenv("MUTANT_VARIABLE").map { Int(atoi($0)) } ?? -1

@usableFromInline @inline(never)
func __mutant(_ k: Int) -> Bool { _activeMutant == k }
""".replace("MUTANT_VARIABLE", MUTANT_VARIABLE)

@dataclasses.dataclass
class Mutant:
    name: str
    file: str
    old: str
    new: str
    mode: str = "expr"
    # Which occurrence of `old` to mutate when it occurs more than once (0 is the first).
    nth: int | None = None
    # The module whose Sources/<module>/<file> is mutated, when not the spec's own (a shared file
    # the spec's module wires into); the spec's TESTS must include a suite that reaches it.
    module: str | None = None


def load_spec(module):
    """The spec's mutants, its test bundles, their speed-reliant bundles, and the seconds a bundle may
    run under a mutant (LIMIT). A bundle's
    speed-reliant tests are a bundle of their own (PERFORMANCE_TESTS in scripts/modules.py), so a
    spec names only the first."""
    path = os.path.join(ROOT, "scripts", "mutants", f"{module}.py")
    spec = runpy.run_path(path, init_globals={"Mutant": Mutant})
    timed = [TABLE["performance_target"](b) for b in spec["TESTS"] if b in TABLE["PERFORMANCE_TESTS"]]
    return spec["MUTANTS"], list(spec["TESTS"]), timed, spec.get("LIMIT", LIMIT)


# ── Stored results ───────────────────────────────────────────────────

def source_dirs(bundles):
    """Every directory whose sources the bundles are built from: the bundles, their modules and
    the modules' dependencies, transitively."""
    # Compiler plugins (MACROS) are built from their sources like modules.
    deps = {name: d for name, _, _, d in TABLE["MODULES"] + TABLE["MACROS"]}
    deps[TEST_SUPPORT] = TABLE["TEST_SUPPORT_DEPENDENCIES"]
    # The executables a bundle runs as child processes (TEST_EXECUTABLES) are built with it, beside
    # the bundle, where its tests look for them; they link the mutated modules too.
    deps.update({name: d for name, _, d in TABLE["EXECUTABLES"]})
    tests = {b: d + TABLE.get("TEST_EXECUTABLES", {}).get(b, []) for b, d in TABLE["TEST_TARGETS"]}
    # A performance bundle's sources are in Performance/ under its module's test directory.
    home = {b: b for b in tests}
    for b in TABLE["PERFORMANCE_TESTS"]:
        tests[TABLE["performance_target"](b)] = tests[b]
        home[TABLE["performance_target"](b)] = b
    dirs, seen = [], set()
    pending = []
    for b in bundles:
        if b not in tests:
            sys.exit(f"{b} is not a test target in scripts/modules.py")
        if os.path.join("Tests", home[b]) not in dirs:
            dirs.append(os.path.join("Tests", home[b]))
        pending += tests[b]
    while pending:
        d = pending.pop()
        if "/" in d or d in seen:  # an external product: Package.resolved pins it
            continue
        seen.add(d)
        dirs.append(os.path.join("Tests" if d == TEST_SUPPORT else "Sources", d))
        pending += deps[d]
    return sorted(dirs)


def pruned_manifest(bundles, modules=()):
    """Package.swift with only the bundles, the modules and everything they depend on. Other
    targets are left out of the workspace, so another module's unfinished edits cannot break this
    run's build, and their changes do not invalidate its stored results. Command plugins (PLUGINS
    in scripts/modules.py) are always left out, with their products: no test depends on one, and
    Plugins/ is not copied."""
    names = {os.path.basename(d) for d in source_dirs(bundles)} | set(modules) | set(bundles)
    with open(os.path.join(ROOT, "Package.swift")) as f:
        lines = f.read().split("\n")
    kept = [line for line in lines
            if not (m := re.match(r'\s*\.(?:library|executable|plugin|target|executableTarget|testTarget|macro)\(name: "([^"]+)"', line)) or m.group(1) in names]
    return "\n".join(kept)


def inputs_key(bundles, simulated=()):
    """The hash of everything the bundles' results depend on; with simulator bundles (`simulated`),
    the Bazel workspace's configuration (BAZEL_INPUTS) and the generated BUILD files too."""
    h = hashlib.sha256()
    h.update(STORE_VERSION.encode() + SWITCH.encode())
    version = subprocess.run(SWIFT + ["--version"], capture_output=True, text=True).stdout
    h.update(version.encode())
    h.update(pruned_manifest(bundles).encode())
    files = [PINS]
    for d in [d for d in BAZEL_INPUTS if simulated and os.path.isfile(os.path.join(ROOT, d))]:
        files.append(d)
    for d in source_dirs(bundles) + [d for d in BAZEL_INPUTS if simulated and os.path.isdir(os.path.join(ROOT, d))]:
        for parent, subdirs, names in os.walk(os.path.join(ROOT, d)):
            subdirs.sort()
            files += [os.path.relpath(os.path.join(parent, n), ROOT) for n in sorted(names)]
    for f in files:
        path = os.path.join(ROOT, f)
        h.update(b"\0" + f.encode() + b"\0")
        if os.path.exists(path):
            with open(path, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).digest())
    return h.hexdigest()


def definition(m):
    fields = dataclasses.asdict(m)
    if fields["module"] is None:  # so specs without other modules keep their stored keys
        del fields["module"]
    return json.dumps(fields, sort_keys=True)


def mutant_keys(mutants, inputs):
    """Each mutant's key: the inputs, its definition and those of the earlier mutants on its
    file (whose replacements can move the text its `old` matches)."""
    keys = {}
    for k, m in enumerate(mutants):
        earlier = [definition(e) for e in mutants[:k + 1] if (e.module, e.file) == (m.module, m.file)]
        keys[m.name] = hashlib.sha256((inputs + "\0" + "\0".join(earlier)).encode()).hexdigest()
    return keys


def load_store(module):
    try:
        with open(os.path.join(RESULTS, f"{module}.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_store(module, store):
    os.makedirs(RESULTS, exist_ok=True)
    path = os.path.join(RESULTS, f"{module}.json")
    with open(path + ".tmp", "w") as f:
        json.dump(store, f, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


# ── The scratch workspace ────────────────────────────────────────────

def write_if_changed(path, data):
    """Writes only when the contents differ, so the build sees an unchanged file as unchanged."""
    data = data.encode() if isinstance(data, str) else data
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def sync_workspace(modules, bundles):
    """WORK: the bundles' directories and their modules' only (source_dirs), under a manifest
    naming just those (pruned_manifest)."""
    dirs = set(source_dirs(bundles)) | {os.path.join("Sources", m) for m in modules}
    for top in ["Sources", "Tests"]:
        os.makedirs(os.path.join(WORK, top), exist_ok=True)
        for name in os.listdir(os.path.join(WORK, top)):
            if os.path.join(top, name) not in dirs:
                path = os.path.join(WORK, top, name)
                shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    # -c compares checksums so a file rewritten with the same contents keeps its mtime and does
    # not rebuild; --delete drops files gone from the checkout. The mutated modules get the
    # schemata (apply_schemata), written only where they changed.
    for d in sorted(dirs - {os.path.join("Sources", m) for m in modules}):
        subprocess.run(["rsync", "-a", "-c", "--delete", os.path.join(ROOT, d) + "/", os.path.join(WORK, d)], check=True)
    write_if_changed(os.path.join(WORK, "Package.swift"), pruned_manifest(bundles, modules).encode())
    if os.path.exists(os.path.join(ROOT, PINS)):
        with open(os.path.join(ROOT, PINS), "rb") as f:
            write_if_changed(os.path.join(WORK, "Package.resolved"), f.read())


def mutated_modules(module, mutants):
    """The spec's module first, then every other module a mutant names."""
    return [module] + sorted({m.module for m in mutants if m.module and m.module != module})


def apply_schemata(module, mutants, workspace=WORK):
    """Writes each mutated module into `workspace` with every mutant behind its switch."""
    for mod in mutated_modules(module, mutants):
        _apply_module(mod, [(k, m) for k, m in enumerate(mutants) if (m.module or module) == mod], workspace)


def _apply_module(module, numbered, workspace):
    source = os.path.join(ROOT, "Sources", module)
    target = os.path.join(workspace, "Sources", module)
    by_file = {}
    for k, m in numbered:
        by_file.setdefault(m.file, []).append((k, m))
    written = {"_MutantSwitch.swift"}
    for parent, _, names in os.walk(source):
        for name in names:
            rel = os.path.relpath(os.path.join(parent, name), source)
            written.add(rel)
            if not name.endswith(".swift"):
                with open(os.path.join(source, rel), "rb") as f:
                    write_if_changed(os.path.join(target, rel), f.read())
                continue
            with open(os.path.join(source, rel)) as f:
                text = f.read()
            for k, m in by_file.pop(rel, []):
                count = text.count(m.old)
                if (m.nth is None and count != 1) or (m.nth is not None and m.nth >= count):
                    sys.exit(f"{m.name}: the old text occurs {count} times in {rel}")
                if m.mode == "expr":
                    replacement = f"(__mutant({k}) ? ({m.new}) : ({m.old}))"
                elif m.mode == "stmt":
                    indent = re.match(r"\s*", m.old).group(0)
                    replacement = f"{indent}if __mutant({k}) {{\n{m.new or indent + '()'}\n{indent}}} else {{\n{m.old}\n{indent}}}"
                else:
                    sys.exit(f"{m.name}: unknown mode {m.mode}")
                at = -1
                for _ in range((m.nth or 0) + 1):
                    at = text.index(m.old, at + 1)
                text = text[:at] + replacement + text[at + len(m.old):]
            write_if_changed(os.path.join(target, rel), text)
    if by_file:
        sys.exit(f"No such files in Sources/{module}: {', '.join(sorted(by_file))}")
    write_if_changed(os.path.join(target, "_MutantSwitch.swift"), SWITCH)
    for parent, _, names in os.walk(target):
        for name in names:
            if os.path.relpath(os.path.join(parent, name), target) not in written:
                os.remove(os.path.join(parent, name))


def build(workspace=WORK):
    """Seconds taken, or the build's errors as a string."""
    started = time.time()
    result = subprocess.run(SWIFT + ["build", "--build-tests"], cwd=workspace, capture_output=True, text=True, timeout=3600)
    if result.returncode != 0:
        errors = [line for line in result.stdout.splitlines() + result.stderr.splitlines() if "error:" in line]
        return "\n".join(errors[:40] or result.stderr.splitlines()[-40:])
    return time.time() - started


def test_command(bundle, workspace=WORK):
    developer = subprocess.run(["xcode-select", "-p"], capture_output=True, text=True).stdout.strip()
    swift = subprocess.run(["env", "-u", "TOOLCHAINS", "xcrun", "--toolchain", "default", "-f", "swift"],
                           capture_output=True, text=True).stdout.strip()
    helper = os.path.join(os.path.dirname(swift), "..", "libexec", "swift", "pm", "swiftpm-testing-helper")
    binary = os.path.join(workspace, ".build", "debug", f"{bundle}.xctest", "Contents", "MacOS", bundle)
    env = dict(os.environ)
    env["DYLD_FRAMEWORK_PATH"] = os.path.join(developer, "Platforms/MacOSX.platform/Developer/Library/Frameworks")
    env["DYLD_LIBRARY_PATH"] = os.path.join(developer, "Platforms/MacOSX.platform/Developer/usr/lib")
    env["NO_COLOR"] = "1"
    return [helper, "--test-bundle-path", binary, "--testing-library", "swift-testing"], env


# ── Running tests ────────────────────────────────────────────────────

FAILURE = re.compile(r"✘ Test (.*?) (?:recorded an issue|failed)(.*)")
# How Swift Testing reports a `.timeLimit` it ran past.
TIME_LIMIT = "Time limit was exceeded"
RUNS = itertools.count()


def reap(run=None):
    """Kills test processes left over from the mutation workspace: those of one run (by the
    <PROJECT>_MUTATION_RUN they inherited), or all of them. Exit tests run in child processes
    outside the runner's process group, and a mutant that removes a precondition can leave one
    running forever; killing the group alone misses them."""
    listing = subprocess.run(["ps", "-A", "-E", "-ww", "-o", "pid=,command="], capture_output=True, text=True, errors="replace").stdout
    marker = f"{RUN_VARIABLE}={run} " if run is not None else None
    for line in listing.splitlines():
        if WORK not in line or (marker and marker not in line + " "):
            continue
        pid = int(line.split(None, 1)[0])
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_bundle(command, env, mutant, limit, extra=(), stream=None):
    """Returns (outcome, detail): outcome is "passed", "failed", "crashed" or "timed out". With
    `stream`, Swift Testing also writes its JSON event stream there (see failing_tests)."""
    run = next(RUNS)
    env = dict(env, **{MUTANT_VARIABLE: str(mutant), RUN_VARIABLE: str(run)})
    if stream:
        extra = list(extra) + ["--event-stream-output-path", stream, "--event-stream-version", "0"]
    directory = run_directory()
    process = subprocess.Popen(command + list(extra), env=env, cwd=directory, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
    def kill():
        # The group may already be gone, or be exiting (macOS then answers EPERM).
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    timer = threading.Timer(limit, kill)
    timer.start()
    failure = None
    tail = []
    try:
        for line in process.stdout:
            tail = (tail + [line.rstrip()])[-5:]
            match = FAILURE.search(line)
            if match:
                failure = match.group(1)
                if TIME_LIMIT in match.group(2):
                    failure += f" ({TIME_LIMIT.lower()})"
                kill()
                break
        process.wait()
    finally:
        timed_out = not timer.is_alive() and failure is None and process.returncode == -signal.SIGKILL
        timer.cancel()
        reap(run)
        shutil.rmtree(directory, ignore_errors=True)
    if failure:
        return "failed", failure
    if timed_out:
        return "timed out", f"after {limit:.0f} s" + (f"; last output: {tail[-1][:200]}" if tail else "")
    if process.returncode != 0:
        return "crashed", f"exit {process.returncode}: {tail[-1] if tail else ''}"
    return "passed", ""


def exactly(test_id):
    """A Swift Testing --filter / --skip pattern for one test (IDs may carry a source location
    after a further slash)."""
    return "^" + re.escape(test_id) + "(/|$)"


def failing_tests(stream):
    """The IDs of the test functions a run's event stream blames: those that recorded an issue,
    or, when none did (a crash, or the runner's own time limit), those that started and never
    ended. Empty when the stream names neither; the run may have been killed mid-line, so a line
    that does not parse is skipped."""
    functions, issues, started, ended = set(), [], [], set()
    try:
        with open(stream, errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        payload = record.get("payload", {})
        if record.get("kind") == "test" and payload.get("kind") == "function":
            functions.add(payload.get("id"))
        elif record.get("kind") == "event":
            test = payload.get("testID")
            if payload.get("kind") == "issueRecorded":
                issues.append(test)
            elif payload.get("kind") == "testStarted":
                started.append(test)
            elif payload.get("kind") == "testEnded":
                ended.add(test)
    blamed = issues or [t for t in started if t not in ended]
    return sorted({t for t in blamed if t in functions})


def run_directory():
    """A new empty directory for one test binary's run, under RUN_DIRECTORIES; the caller removes it."""
    os.makedirs(RUN_DIRECTORIES, exist_ok=True)
    return tempfile.mkdtemp(dir=RUN_DIRECTORIES)


# ── Simulator tests, through Bazel ───────────────────────────────────

def workspace_files():
    """The checkout's files, relative to ROOT: tracked, and untracked but not ignored, so the copy holds
    the edits in progress, as WORK does, and no build output."""
    listed = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT,
                            capture_output=True, text=True, check=True).stdout
    return sorted({f for f in listed.split("\0") if f and os.path.isfile(os.path.join(ROOT, f))})


def sync_bazel_workspace(modules, simulated):
    """BAZEL_WORK: the whole checkout (workspace_files) but the mutated modules, which apply_schemata
    writes, with each simulator bundle's ios_unit_test passing MUTANT_VARIABLE on into the simulator.
    Bazel hashes contents, so a file copied again unchanged rebuilds nothing."""
    mutated = tuple(os.path.join("Sources", m) + os.sep for m in modules)
    files = [f for f in workspace_files() if not f.startswith(mutated)]
    for f in files:
        with open(os.path.join(ROOT, f), "rb") as fh:
            write_if_changed(os.path.join(BAZEL_WORK, f), fh.read())
        shutil.copymode(os.path.join(ROOT, f), os.path.join(BAZEL_WORK, f))
    kept = set(files)
    for parent, subdirs, names in os.walk(BAZEL_WORK):
        rel = os.path.relpath(parent, BAZEL_WORK)
        if rel == ".":
            # Bazel's convenience links, and the mutated modules apply_schemata keeps.
            subdirs[:] = [d for d in subdirs if not d.startswith("bazel-")]
            names = [n for n in names if not n.startswith("bazel-")]
        subdirs[:] = [d for d in subdirs if os.path.join(rel, d) + os.sep not in mutated]
        for name in names:
            if os.path.normpath(os.path.join(rel, name)) not in kept:
                os.remove(os.path.join(parent, name))
    # rules_apple's runner hands the simulator only the variables an ios_unit_test lists in
    # env_inherit, so the copy's bundles list the mutant's too, beside any TEST_ENVIRONMENT gives them
    # (the generator writes that list on the line after the name); the checkout's BUILD files stay as
    # generated.
    for label in [label for b in simulated for label in TABLE["simulator_labels"](b)]:
        package, _, target = label.removeprefix("//").partition(":")
        path = os.path.join(BAZEL_WORK, package, "BUILD.bazel")
        with open(path) as f:
            text = f.read()
        # tools/apple_simulator's runner hands its simulator the same variables, from the same list.
        text, found = re.subn(rf'((?:ios|watchos|tvos|visionos)_unit_test\(\n    name = "{target or os.path.basename(package)}",\n'
                              r'(?:    env = \{[^\n]*\},\n)?)(    env_inherit = \[)?',
                              lambda match: match.group(1) + (f'    env_inherit = ["{MUTANT_VARIABLE}", ' if match.group(2)
                                                              else f'    env_inherit = ["{MUTANT_VARIABLE}"],\n'),
                              text, count=1)
        if not found:
            sys.exit(f"No simulator unit test {label} in {package}/BUILD.bazel")
        write_if_changed(path, text)


def bazel(arguments, mutant=-1, timeout=3600):
    """Runs `bazel <arguments>` in BAZEL_WORK with the live mutant in its environment, and returns the
    completed process. Every command takes the same startup options, so all share one server; it
    exits on its own after a quiet while should the run be killed before bazel_shutdown."""
    env = dict(os.environ, **{MUTANT_VARIABLE: str(mutant)})
    return subprocess.run(["bazel", "--max_idle_secs=600"] + arguments, cwd=BAZEL_WORK, env=env,
                          capture_output=True, text=True, errors="replace", timeout=timeout)


def bazel_shutdown():
    if os.path.isfile(os.path.join(BAZEL_WORK, "MODULE.bazel")):
        subprocess.run(["bazel", "--max_idle_secs=600", "shutdown"], cwd=BAZEL_WORK, capture_output=True, timeout=600)


# ── Mutant targets ───────────────────────────────────────────────────

# Options every `bazel test` in BAZEL_WORK takes, so all share one analysis cache. The bundles are
# visible to their own packages alone; --check_visibility=false lets the mutant targets, in a
# package of their own, depend on them without editing their BUILD files.
BAZEL_TEST_OPTIONS = ["--allow_analysis_cache_discard", "--check_visibility=false"]
# The package of BAZEL_WORK that holds a module's mutant_test targets (tools/mutant_test.bzl).
TARGETS = "mutants"
# Seconds a bundle may run under a mutant before it counts as having caught it; a spec may set
# LIMIT. A constant rather than a measure of this run, so a result stays cached from one run to
# the next.
LIMIT = 120


def bundle_labels(bundles):
    """The Bazel test targets that run `bundles`: each one's swift_test on the Mac, unless it runs in a
    simulator alone, and its simulator tests (simulator_labels)."""
    return [label for b in bundles
            for label in ([] if TABLE["simulator_only"](b) else [f"//Tests/{b}"]) + TABLE["simulator_labels"](b)]


def full_label(label):
    """`label` as Bazel's summary spells it: //Tests/X is //Tests/X:X."""
    return label if ":" in label else f"{label}:{os.path.basename(label)}"


def pins_path(module):
    return os.path.join(ROOT, "scripts", "mutants", f"{module}.pins.json")


def load_pins(module):
    """{mutant: {bundle label: [test identifier]}}: the tests that caught each mutant last time."""
    try:
        with open(pins_path(module)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_pins(module, mutants, pins):
    """Writes the pins of the spec's mutants, in spec order, when they changed."""
    kept = {m.name: pins[m.name] for m in mutants if pins.get(m.name)}
    write_if_changed(pins_path(module), json.dumps(kept, indent=2) + "\n")


def write_targets(module, mutants, labels, pins, limit, simulated):
    """BAZEL_WORK's mutants/<module>/BUILD.bazel: a mutant_test per mutant, running `labels` with its
    pins on the Mac bundles. `manual`, so a wildcard never runs them; the simulator's resource tag when a label runs
    there, so they take turns on it as the bundles do."""
    tags = ["manual"] + ([TABLE["SIMULATOR_TEST_TAG"]] if simulated else [])
    # The simulator's runner reads a test filter as an XCTest one, which no Swift Testing test
    # matches, so its bundles always run whole.
    pinnable = {full_label(label) for label in labels} - {full_label(label) for b in simulated for label in TABLE["simulator_labels"](b)}
    text = 'load("//tools:mutant_test.bzl", "mutant_test")\n'
    for k, m in enumerate(mutants):
        mine = {label: ids for label, ids in sorted(pins.get(m.name, {}).items()) if label in pinnable}
        text += (f'\nmutant_test(\n    name = "{m.name}",\n    size = "large",\n    limit = {limit},\n'
                 f'    mutant = {k},\n    pins = {json.dumps(mine, sort_keys=True)},\n'
                 f'    tags = {json.dumps(tags)},\n    tests = {json.dumps(labels)},\n'
                 f'    variable = "{MUTANT_VARIABLE}",\n)\n')
    write_if_changed(os.path.join(BAZEL_WORK, TARGETS, module, "BUILD.bazel"), text)


def mutant_log(module, name):
    """The log of mutant `name`'s last run, or "" when there is none."""
    try:
        with open(os.path.join(BAZEL_WORK, "bazel-testlogs", TARGETS, module, name, "test.log"), errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def catchers(module, name):
    """{bundle label: [test identifier]} of the tests whose failures caught mutant `name`, read from its
    log, or {} when the log names none (a crash, or a bundle that ran past the limit)."""
    text = mutant_log(module, name)
    found = {}
    for label, xml in re.findall(r"^mutant_test: xml (\S+)\n(.*?)^mutant_test: end$", text, re.M | re.S):
        ids = failed_tests(xml)
        if ids:
            found[label] = ids
    return found


def failed_tests(xml):
    """The identifiers (`Suite/test()`, as the test filter matches them) of the test cases a JUnit
    report records a failure or an error for. A report's first suite carries its module's name, which
    the identifiers leave out."""
    import xml.etree.ElementTree as ElementTree
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return []
    ids = []

    def walk(element, path):
        for child in element:
            if child.tag == "testsuite":
                name = child.get("name", "")
                walk(child, path + [name.split(".", 1)[-1] if not path else name])
            elif child.tag == "testcase" and any(issue.tag in ("failure", "error") for issue in child):
                ids.append("/".join(path + [child.get("name", "")]))

    walk(root, [])
    return sorted(set(ids))


SUMMARY = re.compile(r"^(//\S+)\s+(\(cached\) )?(PASSED|FAILED|TIMEOUT|FLAKY|NO STATUS|FAILED TO BUILD)\b", re.M)


def run_targets(module, names, jobs, everything):
    """`bazel test` of the mutants `names`: {name: (status, cached)}, status PASSED (caught), FAILED
    (survived), TIMEOUT or NO STATUS."""
    labels = [f"//{TARGETS}/{module}:{name}" for name in names]
    arguments = ["test", "--test_output=summary", "--test_summary=short", "--keep_going",
                 f"--local_test_jobs={jobs}"] + BAZEL_TEST_OPTIONS
    result = bazel(arguments + (["--nocache_test_results"] if everything else []) + labels,
                   timeout=LIMIT * len(labels) + 3600)
    output = result.stdout + result.stderr
    if result.returncode not in (0, 3, 4):
        errors = [line for line in output.splitlines() if "error:" in line.lower()]
        sys.exit(f"bazel test failed to build the mutants (exit {result.returncode}):\n"
                 + "\n".join(errors[:40] or output.splitlines()[-40:]))
    found = {match.group(1): (match.group(3), bool(match.group(2))) for match in SUMMARY.finditer(output)}
    return {name: found.get(f"//{TARGETS}/{module}:{name}", ("NO STATUS", False)) for name in names}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("module")
    parser.add_argument("names", nargs="*", help="run only these mutants")
    parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 4) // 2),
                        help="how many mutants' tests run at once")
    parser.add_argument("--all", action="store_true", help="run every chosen mutant, ignoring cached results")
    args = parser.parse_args()

    # One run per module at a time: a second run on the same module would overwrite the first's
    # schemata in BAZEL_WORK and WORK. Later runs on that module wait here for the lock.
    import fcntl
    os.makedirs(os.path.dirname(WORK), exist_ok=True)
    # Kept in a name of its own for the whole run: rebinding it would close the file and drop the lock.
    workspace_lock = open(WORK + ".lock", "w")
    try:
        fcntl.flock(workspace_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another mutation run holds the workspace; waiting for it to finish...", flush=True)
        fcntl.flock(workspace_lock, fcntl.LOCK_EX)

    mutants, tests, timed, limit = load_spec(args.module)
    simulated = [b for b in tests if TABLE["simulator_labels"](b)]
    names = {m.name for m in mutants}
    if len(names) != len(mutants):
        sys.exit("Mutant names must be unique")
    for m in mutants:
        # Wrapped in `if __mutant(k) { } else { old }`, a defer would run when the else block ends
        # instead of when its scope does, so even the unmutated build would behave differently.
        if m.mode == "stmt" and re.match(r"\s*defer\b", m.old):
            sys.exit(f"{m.name}: a stmt mutant can't replace a `defer`: in the mutation build it would run "
                     "when the mutant's else block ends, changing the unmutated code. Mutate the statements "
                     "inside the defer instead.")
        # A declaration in the else block binds its name there alone, so later code wouldn't build.
        if m.mode == "stmt" and re.match(r"\s*(let|var)\b", m.old):
            sys.exit(f"{m.name}: a stmt mutant can't replace a declaration (`let`, `var`): in the mutation "
                     "build its binding would exist only inside the mutant's else block, so the code after "
                     "it wouldn't build. Mutate the initializer with an expr mutant instead.")
    unknown = set(args.names) - names
    if unknown:
        sys.exit(f"No such mutants: {', '.join(sorted(unknown))}")
    chosen = [(k, m) for k, m in enumerate(mutants) if not args.names or m.name in args.names]
    started = time.time()
    width = max(len(m.name) for _, m in chosen)
    results = {}

    def record(m, status, detail, tests, seconds, by=None, source="ran"):
        results[m.name] = {"status": status, "detail": detail, "tests": tests, "by": by, "source": source}
        if source == "ran":
            print(f"{m.name:<{width}}  {label(results[m.name])}  {detail}  [{tests}]", flush=True)

    labels = bundle_labels(tests)
    pins = load_pins(args.module)
    sync_bazel_workspace(mutated_modules(args.module, mutants), simulated)
    apply_schemata(args.module, mutants, BAZEL_WORK)
    write_targets(args.module, mutants, labels, pins, limit, simulated)
    through = []
    try:
        began = time.time()
        # The bundles must pass with no mutant live, or no mutant's result means anything.
        baseline = bazel(["test", "--test_output=errors"] + BAZEL_TEST_OPTIONS + labels)
        if baseline.returncode != 0:
            output = baseline.stdout + baseline.stderr
            sys.exit(f"The schemata build's tests do not pass without a mutant:\n{output[-4000:]}")
        print(f"Built the schemata; {', '.join(labels)} pass unmutated ({time.time() - began:.0f} s)", flush=True)
        statuses = run_targets(args.module, [m.name for _, m in chosen], args.jobs, args.all)
        for k, m in chosen:
            status, cached = statuses[m.name]
            pinned = pins.get(m.name)
            fell_back = "pinned tests didn't catch it" in mutant_log(args.module, m.name)
            tests_run = ("cached" if cached else "its pinned tests, then every test" if pinned and fell_back
                         else "its pinned tests" if pinned else "every test")
            if status in ("PASSED", "TIMEOUT"):
                if not cached:
                    found = catchers(args.module, m.name)
                    if found:
                        pins[m.name] = found
                caught = pins.get(m.name)
                detail = ("caught by " + ", ".join(f"{b}: {', '.join(ids)}" for b, ids in sorted(caught.items()))
                          if caught else "caught (a crash, or past the limit)")
                record(m, "caught", detail if status == "PASSED" else f"timed out under Bazel; {detail}",
                       tests_run, 0, source="cached" if cached else "ran")
            elif status == "FAILED":
                through.append((k, m, 0, tests_run))
            else:
                sys.exit(f"//{TARGETS}/{args.module}:{m.name} has no result ({status}); see bazel-testlogs in {BAZEL_WORK}")
        save_pins(args.module, mutants, pins)
    finally:
        bazel_shutdown()

    if through and timed:
        # The performance bundles run through SwiftPM, one mutant at a time; their results are
        # stored under a key of their inputs, as Bazel can't cache a verdict that hangs on timing.
        inputs = inputs_key(tests + timed, simulated)
        keys = mutant_keys(mutants, inputs)
        store = load_store(args.module)
        fresh = []
        for item in through:
            entry = store.get(item[1].name, {})
            if not args.all and entry.get("key") == keys[item[1].name]:
                record(item[1], entry["status"], entry["detail"], entry["tests"], 0, entry.get("by"), source="stored")
            else:
                fresh.append(item)

        def remember(m, status, detail, tests, seconds, by=None):
            store[m.name] = {"key": keys[m.name] if status != "inconclusive" else None, "status": status,
                             "detail": detail, "tests": tests, "by": by}
            save_store(args.module, store)
            record(m, status, detail, tests, seconds, by)

        if fresh:
            atexit.register(reap)
            sync_workspace(mutated_modules(args.module, mutants), timed)
            apply_schemata(args.module, mutants)
            took = build()
            if isinstance(took, str):
                sys.exit("The schemata build failed:\n" + took)
            run_timed(timed, fresh, remember)
    else:
        for k, m, seconds, tests_run in through:
            record(m, "survived", "every test passed", tests_run, seconds)

    survivors, unsure, by_timing = [], [], 0
    print(f"\n{'mutant':<{width}}  status           source  detail")
    for _, m in chosen:
        entry = results[m.name]
        if entry["status"] == "survived":
            survivors.append(m.name)
        elif entry["status"] == "inconclusive":
            unsure.append(m.name)
        elif entry.get("by"):
            by_timing += 1
        print(f"{m.name:<{width}}  {label(entry):<15}  {entry['source']:<6}  {entry['detail']}")
    caught = len(chosen) - len(survivors) - len(unsure)
    reused = sum(1 for _, m in chosen if results[m.name]["source"] != "ran")
    print(f"{caught} of {len(chosen)} caught"
          + (f" ({by_timing} only by performance tests, confirmed)" if by_timing else "")
          + f" ({reused} cached, {len(chosen) - reused} run) in {time.time() - started:.0f} s"
          + (f"; survived: {', '.join(survivors)}" if survivors else "")
          + (f"; inconclusive, run again: {', '.join(unsure)}" if unsure else ""))


def label(entry):
    """A stored result's status as the report shows it."""
    if entry["status"] == "caught":
        return {"timing": "caught (timing)", "performance": "caught (perf)"}.get(entry.get("by"), "caught")
    return entry["status"].upper()


def run_timed(timed, through, record):
    """The performance bundles (`timed`), for the mutants every other test let through, one
    mutant at a time so this run adds no load of its own to their time limits. A failure counts
    only when the failing tests then pass unmutated and fail under the mutant again."""
    commands = [test_command(b) for b in timed]
    # Their own baseline, with a second chance: load from other work can fail a time limit.
    baseline = 0
    for (command, env), bundle in zip(commands, timed):
        for attempt in range(2):
            began = time.time()
            outcome, detail = run_bundle(command, env, -1, 600)
            if outcome == "passed":
                baseline += time.time() - began
                break
            print(f"{bundle} {outcome} without a mutant ({detail})"
                  + ("; running it again" if attempt == 0 else ""), flush=True)
        else:
            for k, m, seconds, tests in through:
                record(m, "inconclusive", f"{bundle} fails without a mutant ({outcome}: {detail})", tests, seconds)
            return
    limit = 3 * baseline + 30
    print(f"{len(through)} mutants passed every other test; the performance tests "
          f"({', '.join(timed)}) pass unmutated in {baseline:.0f} s, and each mutant gets {limit:.0f} s", flush=True)
    stream = os.path.join(os.path.dirname(WORK), "events.jsonl")

    for k, m, seconds, tests in through:
        began = time.time()
        result = ("survived", "", None)
        for (command, env), bundle in zip(commands, timed):
            if os.path.exists(stream):
                os.remove(stream)
            outcome, detail = run_bundle(command, env, k, limit, stream=stream)
            if outcome == "passed":
                continue
            # Confirm: the blamed tests (the whole bundle when the stream names none) pass
            # unmutated, right away, and fail under the mutant again.
            blamed = failing_tests(stream)
            extra = [a for t in blamed for a in ("--filter", exactly(t))]
            which = f"{len(blamed)} test{'s' * (len(blamed) != 1)}" if blamed else "the whole bundle"
            first = f"{bundle}: {outcome} {detail}"
            base, base_detail = run_bundle(command, env, -1, limit, extra)
            if base != "passed":
                result = ("inconclusive", f"{first}; unmutated, {which} {base} too ({base_detail})", None)
                continue
            again, again_detail = run_bundle(command, env, k, limit, extra)
            if again == "passed":
                result = ("inconclusive", f"{first}; unmutated, {which} passed; under the mutant again, passed", None)
                continue
            timing = outcome == "timed out" or again == "timed out" or TIME_LIMIT.lower() in detail + again_detail
            result = ("caught", f"{first}; confirmed on {which}: unmutated passed, then {again} again",
                      "timing" if timing else "performance")
            break
        status, detail, by = result
        record(m, status, detail, tests + ", then the performance tests", seconds + time.time() - began, by)


if __name__ == "__main__":
    main()
