# Contributing <!-- omit in toc -->

- [Setting up a dev environment](#setting-up-a-dev-environment)
- [General Hints and Guidelines](#general-hints-and-guidelines)
  - [Avoid failing tests for PRs caused by formatting/linting issues](#avoid-failing-tests-for-prs-caused-by-formattinglinting-issues)
  - [Types Annotations in Python](#types-annotations-in-python)
  - [Editing instrumentation](#editing-instrumentation)
  - [Debugging the platform](#debugging-the-platform)
  - [Managing requirements](#managing-requirements)
  - [Running tests](#running-tests)
  - [Updating schema docs](#updating-schema-docs)

## Setting up a dev environment

Dev dependencies are installed by using the main `environment.yaml` (which
is used by `./install.sh` script).

You can install pre-commit hooks that lint all of your changes by
running `pre-commit install`.

The mypy hook runs whichever `mypy` is on your `PATH`, so commit with the
`openwpm` conda env active and up to date (`./install.sh`); otherwise it
type-checks against the wrong packages.

## General Hints and Guidelines

### Avoid failing tests for PRs caused by formatting/linting issues

If you have `pre-commit` running you should pass all linting in the CI as the lints run before every commit.
If you have chosen not to use pre-commit we recommend you run `pre-commit run --all-files` to fix formatting errors automatically in-place and list the others before you submit your PR

### Types Annotations in Python

We as maintainers have decided it would be helpful to have Python3 type annotations
for the python part of this project to catch errors earlier, get better
code completion and allow bigger changes down the line with more confidence.
As such you should strive to add type annotations to all new code you add to
the project as well as the one you plan to change fundamentally.

### Editing instrumentation

The instrumentation extension is included in `/Extension/`.
The instrumentation itself (used by the above extension) is included in
`/Extension/webext-instrumentation/`.
Any edits within these directories will require the extension to be re-built to produce
a new `openwpm.xpi` with your updates. You can use `./scripts/build-extension.sh` to do this,
or you can run `npm run build` from `/Extension/`.

### Debugging the platform

Manual debugging with OpenWPM can be difficult. By design the platform runs all
browsers in separate processes and swallows all exceptions (with the intent of
continuing the crawl). We recommend using
[manual_test.py](test/manual_test.py).

This utility allows manual debugging of the extension instrumentation with or
without Selenium enabled, as well as makes it easy to launch a Selenium
instance (without any instrumentation)

- `./scripts/build-extension.sh`
- `python -m test.manual_test` launches a Firefox instance with the extension
  as it was last built.
- `python -m test.manual_test --selenium` launches a Firefox Selenium instance
  after automatically rebuilding `openwpm.xpi`. The script then
  drops into an `ipython` shell where the webdriver instance is available
  through variable `driver`.

* `python -m test.manual_test --selenium --no-extension` launches a Firefox Selenium
  instance with no instrumentation. The script then
  drops into an `ipython` shell where the webdriver instance is available
  through variable `driver`.

### Managing requirements

We use a script to pin dependencies `scripts/repin.sh`.

This means that `environment.yaml` should not be edited directly.

Instead, place new requirements in `scripts/environment-unpinned.yaml` or `scripts/environment-unpinned-dev.yaml`
and then run repin:

```bash
    cd scripts
    ./repin.sh
```

To update the version of firefox, the TAG variable must be updated in the `./scripts/install-firefox.sh`
script. This script contains further information about finding the right TAG.

### Running tests

OpenWPM's tests are build on [pytest](https://docs.pytest.org/en/latest/). Execute `py.test -vv`
in the test directory to run all tests:

```bash
    conda activate openwpm
    py.test -vv
```

See the [pytest docs](https://docs.pytest.org/en/latest/) for more information on selecting
specific tests and various pytest options.

### Updating schema docs

In the rare instance that you need to create schema docs
(after updating or adding files to `schemas` folder), run `npm install`
from OpenWPM top level. Then run `npm run render_schema_docs`. This will update the
`docs/schemas` folder. You may want to clean out the `docs/schemas` folder before doing this
incase files have been renamed.
