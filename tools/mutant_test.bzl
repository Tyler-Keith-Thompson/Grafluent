"""A planted bug's test: it passes when the tests catch the mutant, and Bazel caches that.

`scripts/mutate.py` writes one `mutant_test` per mutant into the copy of the checkout it builds the
mutant schemata in (never into the checkout itself), and runs them with `bazel test`. Each runs the
test bundles in `tests` with `variable` set to `mutant`, so the schemata take that mutant's branch:

  1. the tests pinned in `pins` (`{bundle label: [test identifier]}`), the ones that caught it last
     time, through the bundles' test filter (`TESTBRIDGE_TEST_ONLY`). This counts as a catch only
     when the JUnit report records a failure, or the bundle hangs: a runner also fails when the
     filter matches no test, as after a pinned test is renamed;
  2. otherwise, or when none are pinned, every test of every bundle.

Pin only swift_test bundles: the simulator's runner reads the filter as an XCTest one, which
matches no Swift Testing test.

It passes (the mutant is caught) when a bundle fails, crashes or runs past `limit` seconds, and fails
(the mutant survived) when every bundle passes. Its log holds each failing bundle's JUnit XML between
`mutant_test: xml <label>` and `mutant_test: end` lines, from which `scripts/mutate.py` reads the
tests that caught it and pins them. A passing result is cached like any other test's, so a mutant
runs again only when something its bundles are built from changes (its tests, the code, the
schemata, the pins), and then only its pinned tests. A survivor fails, so Bazel never caches it.
"""

_SCRIPT = """#!/bin/bash
set -u
export {variable}={mutant}
{environment}
# Runs bundle $1 with filter $2 (empty for every test), writing its JUnit XML to $3. Its status, or
# 142 when it ran past the limit.
run() {{
    if [ -n "$2" ]; then export TESTBRIDGE_TEST_ONLY="$2"; else unset TESTBRIDGE_TEST_ONLY; fi
    # A report an earlier run left would otherwise be read as this one's.
    rm -f "$3"
    XML_OUTPUT_FILE="$3" perl -e 'alarm shift; exec @ARGV' {limit} "$1" > "$3.log" 2>&1
}}
caught() {{
    if [ "$1" -eq 142 ]; then
        echo "mutant_test: caught by $2, which ran past {limit} s"
    else
        echo "mutant_test: caught by $2 (exit $1)"
    fi
    echo "mutant_test: xml $2"
    cat "$3" 2>/dev/null
    echo "mutant_test: end"
    echo "mutant_test: output $2"
    tail -n 200 "$3.log"
    exit 0
}}
xml="${{TEST_TMPDIR:-/tmp}}/bundle.xml"
while IFS='	' read -r label executable filter; do
    [ -n "$filter" ] || continue
    run "$executable" "$filter" "$xml"; status=$?
    # Only a recorded failure, or a hang, counts here: a runner exits non-zero too when the filter
    # matches no test (a pinned test renamed or deleted), which the full run below settles.
    if [ "$status" -eq 142 ] || grep -qE '<(failure|error)[ >/]' "$xml" 2>/dev/null; then
        caught "$status" "$label" "$xml"
    fi
    echo "mutant_test: $label's pinned tests didn't catch it (exit $status); running every test"
done <<'BUNDLES'
{bundles}
BUNDLES
while IFS='	' read -r label executable filter; do
    [ -n "$label" ] || continue
    run "$executable" "" "$xml"; status=$?
    [ "$status" -eq 0 ] || caught "$status" "$label" "$xml"
done <<'BUNDLES'
{bundles}
BUNDLES
echo "mutant_test: survived: every test passed"
exit 1
"""

def _regex(identifiers):
    """A filter matching exactly the tests `identifiers` names (and their parameterized cases)."""
    escaped = []
    for identifier in identifiers:
        text = ""
        for character in identifier.elems():
            text += "\\" + character if character in "\\.^$|?*+()[]{}" else character
        escaped.append(text)
    return "^(" + "|".join(escaped) + ")(/|$)" if escaped else ""

def _quote(text):
    return "'" + text.replace("'", "'\\''") + "'"

def _mutant_test_impl(ctx):
    lines = []
    environment = {}
    runfiles = ctx.runfiles()
    for test in ctx.attr.tests:
        label = str(test.label).removeprefix("@@").removeprefix("@")
        executable = test[DefaultInfo].files_to_run.executable
        lines.append("\t".join([label, executable.short_path, _regex(ctx.attr.pins.get(label, []))]))
        runfiles = runfiles.merge(test[DefaultInfo].default_runfiles)
        if RunEnvironmentInfo in test:
            environment.update(test[RunEnvironmentInfo].environment)
    script = ctx.actions.declare_file(ctx.label.name + ".sh")
    ctx.actions.write(script, _SCRIPT.format(
        variable = ctx.attr.variable,
        mutant = ctx.attr.mutant,
        environment = "\n".join(["export {}={}".format(name, _quote(value)) for name, value in sorted(environment.items())]),
        limit = ctx.attr.limit,
        bundles = "\n".join(lines),
    ), is_executable = True)
    return [DefaultInfo(executable = script, runfiles = runfiles)]

mutant_test = rule(
    implementation = _mutant_test_impl,
    doc = "Passes when the tests in `tests` catch mutant `mutant`: its pinned tests first, then every test.",
    attrs = {
        "tests": attr.label_list(mandatory = True, doc = "The test bundles that must catch the mutant."),
        "mutant": attr.int(mandatory = True, doc = "The mutant's number in the schemata."),
        "variable": attr.string(mandatory = True, doc = "The environment variable the schemata read the live mutant from."),
        "pins": attr.string_list_dict(doc = "The tests that caught the mutant last time, by bundle label."),
        "limit": attr.int(default = 120, doc = "Seconds a bundle may run before it counts as having caught the mutant."),
    },
    test = True,
)
