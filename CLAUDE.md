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

## Handover (2026-12-21)

The Unmanic project was merged into PAM; this section is what the earlier workers knew.

### Where it runs

- Unmanic runs on **Obsidian** (Windows host, Docker, stock `josh5/unmanic` image). Shell there is PowerShell.
  Plugins live in the container at `/config/.unmanic/plugins/<id>/`, their data in `/config/.unmanic/userdata/<id>/`.
- Both plugin repos are installed in Unmanic **from the GitHub mirrors** (Plugins → Add repository), not by zip or by
  copying files. Repository URLs:
  - `https://raw.githubusercontent.com/niddelicious/unmanic-bitrate-shrink/repo/repo.json`
  - `https://raw.githubusercontent.com/niddelicious/unmanic-show2podcast/repo/repo.json`
- Release path: PR merged into `main` → `publish.yml` commits to `repo` → Forgejo push mirror (sync on commit, plus
  every 8 h) copies to github.com/niddelicious/<repo> → Unmanic offers the update. Every URL in `repo.json` must point
  at raw.githubusercontent.com: api.unmanic.app answers 403 for git.nidde.nu, and an "Update" then fails with a 500.
- The push mirror, repo settings and secrets belong to Nidde: if the mirror shows an error, ask, don't recreate it.

### Standing decisions (Nidde)

- **Never modify library source files.** They are hardlinked to seeding torrents. Write new files next to them or
  elsewhere; never re-encode, move or edit in place.
- **Every plugin install or update on Obsidian needs Nidde's OK**, each time. Merging and publishing is fine; clicking
  Update in Unmanic is not, without that OK.
- Licence AGPL-3.0-or-later. Standard library only, typed (`mypy --strict`), unit tests both positive and negative.
- Commit as `Claude <claude@noreply.git.nidde.nu>`; no Claude trailers in commits or PR bodies.

### Secrets and settings (names only)

- CI: `vars.BROK_USER` / `secrets.BROK_TOKEN` (the brok bot, org level) in `publish.yml` to push the `repo` branch. Nothing else.
- Plugin settings, entered in the Unmanic UI, never in the repo: Show2Podcast's Sonarr URL and API key
  (`SONARR_API_KEY` env var for the dry run).
- The Python org has no `SINDRI_TOKEN` or `ANTHROPIC_API_KEY` yet (Sindri rollout, see the issues).

### Issues and labels

- Labels follow Nidde's scheme (claude/, pam/, nidde/, stage/, waiting/, action/); assignee is whoever acts next.
- No "Next release" issue exists yet and there is no `production` branch, so work issues may close on merge.
- Open (2026-12-21): #23 Sindri rollout (waits on TypeScript/Sindri PR #3), #4 audio re-encode and whole-file
  ceiling (spec decided, ready), #20 dashboard task-count panel and #21 skip reasons in stats (need triage).

### Bitrate Shrink / Quality Check decisions

- Bitrate Shrink 0.11.0 and Quality Check 0.3.0 are current. VMAF pass bar: mean ≥ 92, 5th percentile ≥ 85; keep the
  two plugins' limits equal.
- 1080p target 2000 kbps (720p 1200), absolute ceiling 150% of the tier target (3000 kbps at 1080p). 4K skipped by
  default. Keep the original unless the new file is at least 20% smaller.
- Hardlinked files are skipped by default (`skip_hardlinked`); conversions are recorded in `converted.json` and tagged
  `BITRATE_SHRINK` so nothing is converted twice. Total Space Saved shows under Data Panels → Bitrate Shrink.
