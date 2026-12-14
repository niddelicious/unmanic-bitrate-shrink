# CLAUDE.md

An Unmanic plugin repository (several plugins), laid out like Unmanic's `unmanic-plugins` template.
Plugins run inside the stock `josh5/unmanic` container (stacks/converters); this repo builds no image.
Unmanic reads `https://raw.githubusercontent.com/niddelicious/unmanic-bitrate-shrink/repo/repo.json`: a Forgejo push mirror copies this repo to
GitHub, because api.unmanic.app only accepts GitHub-hosted repositories (it answers 403 for git.nidde.nu).

- `config.json`: repository id/name/icon.
- `source/<plugin_id>/`: one plugin each (`plugin.py`, `info.json`, `.gitignore`, optional `description.md`,
  `changelog.md`, `icon.png`). `info.json` `id` must equal the directory name.
- `scripts/build_repo.py`: stdlib-only validator and builder. `--check` validates; `--out DIR` builds `repo.json`,
  `repo.json.md5` and `<id>/<id>-<version>.zip` into DIR (a checkout of `repo`, or empty).
- Checks: `python3 scripts/build_repo.py --check`, `(cd source/<id> && mypy --strict .)`, `mypy --strict scripts`.

## Adding a new plugin

1. Branch `feat/<plugin_id>` from `main`.
2. Create `source/<plugin_id>/` with `plugin.py`, `info.json` (copy `source/bitrate_shrink/info.json`; set `id`,
   `name`, `description`, `tags`, `priorities`, `version` `0.1.0`), `.gitignore` and `description.md`.
3. Standard library only: `requirements.txt`, `site-packages` and `settings.json` are rejected by the build.
4. Run the checks above, add the plugin to the README table, open a PR into `main`.

Any change to files in `source/<id>/` needs a `version` bump in its `info.json`; CI fails otherwise.

## Git workflow

Only `main` (no `production`): this repo publishes a plugin repository, it doesn't deploy a server.

- Branch from `main` as `feat/…`, `fix/…`, `chore/…` or `docs/…`; keep it short-lived and rebase on `main`.
- Open a PR into `main`. CI (`.forgejo/workflows/ci.yml`: validation, `mypy --strict`, repository build on top of the
  published `repo` branch) must pass; then squash-merge and delete the branch. Agents may merge their own PRs once
  CI passes.
- A merge touching `source/`, `config.json` or the build script runs `.forgejo/workflows/publish.yml`, which commits
  the generated repository on top of the `repo` branch (no force-push).
- `repo` is generated output: never commit to it, merge it or delete it.
- Never commit directly to `main`, never force-push, no secrets in commits.
