# Synced files

This page lists every file this repository copies into the other repositories of its owner, where each one lands and which repositories receive it. It is for anyone who wants to copy one of these configs, or to know why a file in one of those repositories says it is synced.

## How the sync works

`sync.yaml` runs every 3 hours, at 17 minutes past 00:00, 03:00 and so on UTC, and on demand. A change to a synced file reaches the fleet at the next run, so several merges in a few hours make one wave of pull requests; dispatch the workflow for a fix that cannot wait. A dispatch can name repositories in its `only` input to sync just those, so a large wave can go out in batches; a name that is not a sync target fails the run before anything is pushed, a scoped run never closes the workflow's failure issue, and its auto-merge sweep still covers every repository's open sync pull request. It first runs `scripts/classify-repos.py`, which reads the files and tags of each repository of this repository's owner that the sync App can reach, to decide what it receives. Then it opens one `chore(sync):` pull request per repository with the new contents and turns on auto-merge. The pull request merges once that repository's `ci / validate` check passes. Forks and archived repositories are skipped.

A two-branch repository is one that is public, is not a fork, is not archived, is not in `SINGLE_MAIN_REPOS` in `scripts/release_channels.py`, and whose default branch is `dev`. It gets one pull request per branch, from `repo-sync/ci/dev` into `dev` and from `repo-sync/ci/main` into `main`. Each carries the files its own branch's tree calls for, so an opt-in file committed only on `dev` reaches `dev` first. `main` takes a new synced file, and the cplieger/ci pin inside its workflow callers, without waiting for a promotion. Either pull request gets auto-merge only while it still targets its branch from this repository. When GitHub refuses to arm it, it is merged directly once `ci / validate` is green at its head. A dev-only repository, one listed in `DEV_ONLY_REPOS` in `scripts/release_channels.py`, has no `main` channel, so it gets only the `dev` pull request, and that one without `renovate.json`, so Renovate applies `default.json` to its `dev`. The sync never deletes a file, so a `renovate.json` synced before the repository became dev-only stays until someone deletes it, and the daily settings audit fails the repository until then.

A sync pull request merges within a day: across the merged ones measured, created to merged ran 0.2 to 23.1 hours. One still open 48 hours later, clear of the longest of those and of two scheduled waves, is graded by what is holding it. One this repository can act on fails the workflow, and the failure files an issue here naming each pull request, its age and what is holding it: a pull request that is not armed, because it was drafted or because arming was refused, one armed over a green `ci / validate` that GitHub has not merged, or one armed where GitHub holds no `ci / validate` run at all, since the workflow that answers that check is itself a synced file. One that is armed and waiting on its own repository's red or still running `ci / validate` is a warning and leaves the workflow green, because nothing here can clear another repository's check: that repository fixes its own checks and the pull request merges itself. No wave fails on an arm it could not take that minute, so a failure that refuses every arm at once, an expired token or a narrowed scope, warns on a green workflow until its oldest pull request crosses the window, and 48 hours is the longest that report can take. There is no way to park a sync pull request. A synced file a repository should not take is changed here, in what the repository receives, never by holding its pull request open.

A synced file is overwritten on the next sync, so change it here, never in the repository that received it. The workflow callers carry a `DO NOT EDIT` header that says so, and the `synced-paths` job of `ci.yaml` fails a pull request whose head branch is not the sync's own and that changes a file the sync writes into that repository, naming the file and where the change belongs. A Renovate rule for one repository goes in the Renovate preset in cplieger/.github, not in its synced `renovate.json`.

A repository listed in `HOTFIX_ONLY_REPOS` in `scripts/release_channels.py` receives nothing. Another repository replaced it, and it is kept writable for hotfixes until it is archived. Its files stay as the last sync left them, and the Renovate preset leaves it alone too.

## What goes where

| Source in this repository | Lands as | Received by |
| --- | --- | --- |
| `.github/workflow-templates/ci.yml`, `codeql.yml`, `security.yml` | `.github/workflows/ci.yaml`, `codeql.yml`, `security.yml` | repositories with a root `go.mod`, `jsr.json` or `Dockerfile`, two-branch repositories with Go modules only in subfolders, and repositories that publish from their own `.github/workflows/publish.yaml` |
| `.github/workflow-templates/release.yml` | `.github/workflows/release.yaml` | two-branch repositories with a root `go.mod`, `jsr.json` or `Dockerfile`, or with Go modules only in subfolders, and no `.github/workflows/publish.yaml` |
| `.editorconfig`, `.gitattributes` | the same names | every repository in the two rows above, plus Python repositories |
| `.golangci.yaml`, `configs/gremlins.yaml` | `.golangci.yaml`, `.gremlins.yaml` | Go repositories |
| `configs/eslint.config.base.mjs`, `configs/prettier.json`, `configs/stylelint.json`, `configs/htmlvalidate.json` | `eslint.config.base.mjs` beside each npm project's `package.json` or `jsr.json` that a lint step reads (the root, the first of `static-src`, `web`, `internal/server/static-src` and `internal/webui/static-src` that holds one, and each nested Go module's TypeScript half in `<module>/web`), and nowhere when the npm projects sit only in other folders, which keep their own copy; `.prettierrc.json`, `.stylelintrc.json`, `.htmlvalidate.json` at the root | TypeScript repositories, and Go repositories with a TypeScript or web folder |
| `configs/cliff-stable.toml` or `configs/cliff-alpha.toml` | `cliff.toml` | two-branch repositories with a root `go.mod`, `jsr.json`, `package.json` or `Dockerfile`, or with Go modules only in subfolders. One whose latest stable tag starts with `v0.` gets the alpha file |
| `configs/ruff.toml` | `ruff.toml` | Python repositories |
| `configs/image-smoke.sh` | `tests/image-smoke.sh` | image repositories that commit a `tests/image-smoke.conf` |
| `.github/workflow-templates/perf-trend.yml` | `.github/workflows/perf-trend.yaml` | repositories that commit a `tests/perf/plan.json` |
| `configs/shell/lib.sh`, `configs/shell/harness_test.sh` | `tests/shell/lib.sh`, `tests/shell/harness_test.sh` | repositories that commit a `tests/shell/run.sh` |
| `configs/repin-sha.sh`, `configs/collect-licenses.sh` | `scripts/repin-sha.sh`, `scripts/collect-licenses.sh` | repositories with a root `Dockerfile` |
| `configs/renovate-two-branch.json` | `renovate.json` | two-branch repositories outside `DEV_ONLY_REPOS`, on both branches |

The synced `codeql.yml` skips CodeQL on a pull request that changes only dependency files ([workflows](workflows.md#the-security-workflows)).

`configs/prettier.json` sets `requirePragma` for `*.md` files, so Prettier formats a Markdown file only when it opens with `<!-- @format -->`. Prettier would otherwise pad every table column to the width of its widest cell, and the Markdown in these repositories keeps its tables compact. A TypeScript repository checks its synced files with Prettier too, so every synced YAML, JSON and `.mjs` file here must already be in the shape that config gives it, and the `synced-prettier` job of this repository's own CI fails a change that is not.

The synced `eslint.config.base.mjs` adds `@cplieger/ui`'s recommended ESLint rules in a project whose `package.json` lists `@cplieger/ui` in `dependencies`, `devDependencies` or `peerDependencies`. The rules load from the project's own `node_modules`, so they follow its ui version, and a project that lists ui but cannot load `@cplieger/ui/eslint` fails its lint run. Each added block is named `cplieger/ui-recommended`. A repository the web UI rules do not cover drops them in its own `eslint.config.mjs` with `base.filter((c) => c.name !== "cplieger/ui-recommended")`. An app that needs a narrower scope maps those blocks to its own `files` and `ignores`, for example `base.map((c) => (c.name === "cplieger/ui-recommended" ? { ...c, ignores: ["**/*.test.ts"] } : c))`.

`LICENSE` is never synced. Each repository's license depends on what the repository is, so each one keeps its own.

## Renovate settings

The Renovate preset is `default.json` in the owner's `.github` repository, not in this repository. Renovate applies it to every repository of the owner through its inherited-config file there, `org-inherited-config.json`, so a repository needs no `renovate.json` of its own. A two-branch repository receives one from the sync, unless it is dev-only. It extends only the `two-branch` preset there, which holds the rules for `dev` and `main`. Extending `default.json` again would apply its rules twice.

## README badges

Badges are not synced, because each badge row carries the repository's own URLs. [BADGES.md](../BADGES.md) has the badge block for each kind of repository.
