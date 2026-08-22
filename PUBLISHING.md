# Publishing m00nreport-pytest to PyPI

Step-by-step instructions for the FIRST public release of `m00nreport-pytest` and for every
release after it. All commands are PowerShell, run from
`C:\m00nsolutions\packages\m00n-pytest-reporter`.

## 0. One-time account setup

1. Create a PyPI account at https://pypi.org/account/register/. Use `notifications@m00nreport.com`
   as the account email (suggested, so release notifications go to the shared inbox rather than a
   personal one).
2. Verify the email address (PyPI sends a confirmation link).
3. Turn on two-factor authentication: https://pypi.org/manage/account/ -> "Add 2FA". PyPI requires
   2FA for all accounts that publish packages, so do this before trying to create a token.
4. Create an API token: https://pypi.org/manage/account/token/ -> "Add API token".
   - First release: scope the token to "Entire account" (a project-scoped token cannot be created
     until the project exists on PyPI - this first upload is what creates it).
   - After the first successful upload, come back and create a second, narrower token scoped to
     only the `m00nreport-pytest` project, then delete the account-wide one. Project-scoped tokens
     limit the blast radius if a token ever leaks.
   - Copy the token immediately (starts with `pypi-`) - PyPI shows it exactly once.

## 1. Install the upload tool

```powershell
./.venv/Scripts/python -m pip install --upgrade twine
```

## 2. Build (if you haven't already, or after any code change)

```powershell
Remove-Item dist\* -Recurse -Force -ErrorAction SilentlyContinue
./.venv/Scripts/python -m build
```

This produces `dist\m00nreport_pytest-1.0.0-py3-none-any.whl` and
`dist\m00nreport_pytest-1.0.0.tar.gz`.

Sanity-check what you are about to upload:

```powershell
./.venv/Scripts/python -m twine check dist/*
```

Both files should report `PASSED`.

## 3. Optional: dry run on TestPyPI first

TestPyPI is a separate, throwaway index - useful to confirm the upload flow and the rendered
project page before touching the real index. It needs its own separate account/login (create one
at https://test.pypi.org/account/register/ the same way as step 0) and its own API token
(https://test.pypi.org/manage/account/token/).

```powershell
./.venv/Scripts/python -m twine upload --repository testpypi dist/*
```

When prompted:
- Username: `__token__`
- Password: the TestPyPI API token (starting with `pypi-`)

Then verify it installs from the test index:

```powershell
./.venv/Scripts/python -m pip install --index-url https://test.pypi.org/simple/ --no-deps m00nreport-pytest
```

TestPyPI is optional and does not affect the real `pypi.org` index. Skip straight to step 4 if
you're confident.

## 4. Upload to the real PyPI

```powershell
./.venv/Scripts/python -m twine upload dist/*
```

When prompted:
- Username: `__token__` (literally the string `__token__`, not your PyPI username)
- Password: the API token from step 0 (starting with `pypi-`)

To avoid the interactive prompt on every upload, you can instead set the token in an environment
variable for the current PowerShell session:

```powershell
$env:TWINE_USERNAME = "__token__"
$env:TWINE_PASSWORD = "pypi-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
./.venv/Scripts/python -m twine upload dist/*
```

(Close the PowerShell window afterward, or run `Remove-Item Env:TWINE_PASSWORD`, so the token
does not linger in the session.)

## 5. Verify the release

1. Open the project page: https://pypi.org/project/m00nreport-pytest/ - confirm version `1.0.0`,
   author `M00N Report`, the Homepage and Documentation links in the sidebar, and that the README
   renders correctly as the page description.
2. Install it fresh in a scratch environment to confirm the real index serves it:

   ```powershell
   python -m venv C:\temp\m00n-pypi-check
   C:\temp\m00n-pypi-check\Scripts\python -m pip install m00nreport-pytest
   C:\temp\m00n-pypi-check\Scripts\python -c "import m00n_reporter; print(m00n_reporter.__version__)"
   ```

   This should print `1.0.0`.

## 6. Releasing future versions

1. Bump the version in exactly two places (they must match):
   - `pyproject.toml` -> `[project]` -> `version = "X.Y.Z"`
   - `src/m00n_reporter/__init__.py` -> `__version__ = "X.Y.Z"`
2. Rebuild:

   ```powershell
   Remove-Item dist\* -Recurse -Force -ErrorAction SilentlyContinue
   ./.venv/Scripts/python -m build
   ./.venv/Scripts/python -m twine check dist/*
   ```

3. Run the test suite one more time before uploading:

   ```powershell
   ./.venv/Scripts/python -m pytest tests/ -q
   ```

4. Upload:

   ```powershell
   ./.venv/Scripts/python -m twine upload dist/*
   ```

   (PyPI rejects re-uploading a version number that already exists - there is no way to overwrite
   a published release, only publish a new version number.)

5. Verify the new version shows up at https://pypi.org/project/m00nreport-pytest/#history.

## Notes

- Once the `m00nreport-pytest` project exists on PyPI, consider registering the related short
  name(s) you may want later (e.g. `m00nreport`) as a defensive measure against name-squatting,
  the same way you would reserve a domain.
- `twine upload` never re-uploads an existing filename/version combination - if an upload fails
  partway through, it's safe to re-run the same command.
