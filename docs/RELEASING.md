# Releasing Datapi

Datapi ships to two channels: **PyPI** (`pip install datapi-cli`) and **Homebrew**
(`brew install creova-gif/tap/datapi`). This runbook covers both.

## 1. Pre-release checklist

- [ ] All verification gates pass on `main` (see `AGENTS.md` §3).
- [ ] `pyproject.toml` `version` and `datapi/__init__.py` `__version__` are bumped
      to the new release version and match (`datapi --version` prints it).
- [ ] `CHANGELOG` / release notes drafted (breaking changes called out).

## 2. Tag and publish to PyPI

PyPI publishing is automated via the `release` workflow
(`.github/workflows/release.yml`) using **Trusted Publishing** (OIDC) — no API
tokens are stored in the repo. One-time PyPI setup required: add a Trusted
Publisher for repo `creova-gif/datapi`, workflow `release.yml`, environment
`pypi`, at <https://pypi.org/manage/account/publishing/>.

```bash
git tag -a v0.2.0 -m "datapi 0.2.0"
git push origin v0.2.0
```

The workflow builds the sdist + wheel, runs `twine check`, and publishes via
`gh-action-pypi-publish`. Verify afterward:

```bash
pip index versions datapi-cli        # or check https://pypi.org/p/datapi-cli
pip install -U datapi-cli
datapi --version
```

### Manual fallback

```bash
python3 -m pip install build twine
python3 -m build
twine check dist/*
twine upload dist/*
```

## 3. Update the Homebrew formula

The formula template lives at `homebrew/datapi.rb` in this repo; the live
formula is `Formula/datapi.rb` in `creova-gif/homebrew-tap`.

```bash
VERSION=0.2.0
SHA=$(curl -sL https://pypi.org/pypi/datapi-cli/$VERSION/json | python3 -c \
  "import json,sys; print([u for u in json.load(sys.stdin)['urls'] if u['packagetype']=='sdist'][0]['digests']['sha256'])")
sed -e "s/@VERSION@/$VERSION/" -e "s/@SDIST_SHA256@/$SHA/" \
  homebrew/datapi.rb > /tmp/datapi.rb
# copy /tmp/datapi.rb into the tap repo as Formula/datapi.rb, commit, push
```

Verify:

```bash
brew install creova-gif/tap/datapi
datapi --version
brew test datapi   # runs the formula's `test do` block
```

## 4. Post-release

- [ ] Create the GitHub Release from the tag, attaching `dist/` artifacts.
- [ ] Announce in README / docs if the release adds user-facing flags.
