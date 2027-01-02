## Running YAPF on itself

- To run YAPF on all of YAPF:

```bash
$ pipx run --spec=${PWD} --no-cache yapf -m -i -r yapf/ yapftests/ third_party/
```

- To run YAPF on just the files changed in the current git branch:

```bash
$ pipx run --spec=${PWD} --no-cache yapf -m -i $(git diff --name-only @{upstream})
```

## Testing and building redistributables locally

YAPF's test suite runs with tox 3.28 or tox 4 without additional plugins.
To install all supported Python versions with pyenv, run:

```bash
$ xargs -n1 pyenv install -s < .python-version
```

Test against the supported Python versions available on your PATH:

```bash
$ pipx run tox --skip-missing-interpreters
```

To test a single version, use e.g. `tox -e py39` for Python 3.9.

Build the source distribution and wheel in `dist/`, then test each one:

```bash
$ pipx run build
$ pipx run tox -e py --installpkg dist/yapf-*.tar.gz
$ pipx run tox -e py --installpkg dist/yapf-*.whl
```

## Releasing a new version

1. Install all supported Python versions as described above and run the full
   test matrix without skipping missing interpreters:
    ```bash
    $ pipx run tox
    ```

1. Bump version in `yapf/_version.py`.

1. Build and test the source distribution and wheel as described above.

1. Check that it looks OK.
   1. Install it onto a virtualenv,
   1. run tests, and
   1. run yapf as a tool.

1. Push to PyPI:

    ```bash
    $ pipx run twine upload dist/*
    ```

1. Test in a clean virtualenv that 'pip install yapf' works with the new
  version.

1. Commit the version bump and add tag with:

    ```bash
    $ git tag v$(VERSION_NUM)
    $ git push --tags
    ```
