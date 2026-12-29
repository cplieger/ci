# cplieger/ci

Reusable GitHub Actions workflows that lint, test, sign and release every cplieger repository. They are licensed under Apache-2.0, and any public repository can call them. The lint and versioning jobs read config files that a sync job copies only into cplieger repositories, so another repository copies those files first.

## What is here

- One CI entry point, `ci.yaml`, that looks at what a repository contains and runs the matching Go, TypeScript, shell, Docker, Python and Markdown checks. Every result feeds one required check, `ci / validate`.
- One release workflow, `release.yaml`, that computes the next version from conventional commits with git-cliff. It publishes a Docker image for `amd64` and `arm64` signed with cosign, npm and JSR packages, or a Go module tag.
- A performance gate for a web app that commits `tests/perf/plan.json`: it measures the app in Chromium and WebKit on GitHub's runners and fails a pull request when a timing cell regresses far past the default branch's baseline, or when it cannot make that check ([the performance gate](docs/workflows.md#the-performance-gate) lists each case). A scheduled trend measures the default branch once a day and opens an issue when a scenario regresses at two points in a row ([the performance trend](docs/workflows.md#the-performance-trend)).
- Security scans with CodeQL, Trivy and gitleaks. Trivy and the full-history gitleaks scan report to the Security tab and never block a merge.
- Lint, format and changelog configs for golangci-lint, ESLint, Prettier, Stylelint, html-validate, Ruff and git-cliff. A sync job copies them into each cplieger repository as pull requests.
- Eight composite actions.
- `ports.yaml`, the port registry of the cplieger images: every port each image listens on, and each in-house app's block. This repository's CI checks it on every pull request, against its version at the pull request's base, and the docs repository's CI checks its Ports table against it.
- `configs/expected-owners.json`, the owner each cplieger repository is expected to have while the repositories move to the escarcelle organization. This repository's CI checks its shape against the field definitions and field combinations the file itself holds.

[Reusable workflows](docs/workflows.md) lists what each workflow runs. [Synced files](docs/synced-files.md) lists every config and which repositories receive it.

## How a repository calls it

A repository calls the CI entry point from a short workflow file:

```yaml
# .github/workflows/ci.yaml
jobs:
  ci:
    uses: cplieger/ci/.github/workflows/ci.yaml@<40-hex-sha> # v3
```

Pin every reference to a full commit SHA with the tag in a comment, as above. Renovate reads the comment and updates the SHA when the tag moves. Never pin to a branch. To find the commit a tag points at, run `git ls-remote https://github.com/cplieger/ci refs/tags/v3`.

`ci.yaml` takes one optional input, `runner`, which moves the jobs that can leave GitHub's hosted runners onto a runner label of your choice ([Choosing the runner](docs/workflows.md#choosing-the-runner)). The release workflow takes none. `ci.yaml` picks its jobs from the files it finds, and [Reusable workflows](docs/workflows.md) lists which file starts which job. The release workflow picks the release type from the files at the repository root. A `Dockerfile` publishes an image, and each `images/<name>/Dockerfile` beside it publishes a [runner image](docs/workflows.md#the-release-workflow) on the same version. A `jsr.json` publishes to npm and JSR, and a `go.mod` gets a Go tag. When more than one is present, a `Dockerfile` wins over `jsr.json`, and `jsr.json` wins over `go.mod`. The calling job grants the permissions and passes the two Docker Hub secrets:

```yaml
# .github/workflows/release.yaml
jobs:
  release:
    permissions:
      contents: write
      statuses: write
      packages: write
      id-token: write
      attestations: write
      security-events: write
    uses: cplieger/ci/.github/workflows/release.yaml@<40-hex-sha> # v3
    secrets:
      DOCKERHUB_USERNAME: ${{ secrets.DOCKERHUB_USERNAME }}
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}
```

An image release pushes to GitHub Container Registry and to Docker Hub under the `DOCKERHUB_USERNAME` account, so an image repository needs both secrets. A Go or TypeScript repository can leave them unset. npm and JSR publishing uses OIDC trusted publishing, so no registry token is needed once the package is linked to its repository on npmjs.com and jsr.io.

## Versions and compatibility

Each release gets a `vX.Y.Z` tag, and the `vX` and `vX.Y` tags move to it. A breaking change starts a new major tag, and callers stay on their major tag until they change the pin. Pin `v3`, the current major line and the only one that gets fixes, as the [security policy](SECURITY.md) states.

The release workflow publishes only from a public, non-fork repository whose default branch is `dev`, and for any other caller it fails in its first job, before anything is built or published. Such a repository follows the [two-branch release model](docs/workflows.md#the-two-branch-release-model).

In that model, a push to `dev` publishes a pre-release with no GitHub Release, and `main` publishes patches. A promotion, started by hand, moves `main` to a chosen commit on `dev`'s first-parent history, which need not be the head of `dev` ([Promoting a dev commit](docs/workflows.md#promoting-a-dev-commit)). The root and each nested Go module then publish only when a file they ship changed since their last stable tag. An image also publishes for a rebuild merged into `main`. Each publishes its next minor or major when a promotion changed that file, and its next patch when only `main` did.

Merge the repository's pull requests by squash, so each pull request title becomes one line in its release notes.

## Using it outside the cplieger repositories

GitHub lets any public repository call a reusable workflow stored in a public repository, and the runner minutes are billed to the caller. These workflows assume more than the call, though:

- Versioning reads a `cliff.toml`, and the lint jobs read the synced configs. Copy them from `configs/` and the repository root.
- The sync job, the daily settings audit and the scheduled mutation and fuzz runs cover cplieger repositories only.
- The performance gate's baselines are the ones the repository's own performance trend writes to its `perf-trend` branch, so another repository calls `perf-trend.yaml` on a schedule as the synced `perf-trend.yml` does, and until its first point the gate fails, for want of a baseline, every pull request after the one that adds `tests/perf/plan.json`.
- The release workflow sets the image license label for the cplieger repositories it names. Any other repository gets the defaults, which are both registries, `amd64` and `arm64` images, and its own license in the label.

Copying a workflow and adapting it is the other way to reuse one. To build your own, GitHub's [reusable workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows) are the built-in way. If you only need to keep files in step across your repositories, [repo-file-sync-action](https://github.com/BetaHuhn/repo-file-sync-action) opens a pull request in each target repository from a `sync.yml` list.

## Running the checks locally

The checks run in GitHub Actions on every pull request and on every push to `dev` or `main`. To check a change before you push it, run the same tools directly, for example `go test -race ./...`, `golangci-lint run`, `shellcheck` or `ruff check`. [Reusable workflows](docs/workflows.md) lists the tools each workflow runs, and the files in `.github/workflows/` hold the exact commands.

## Documentation

- [Reusable workflows](docs/workflows.md) says what each workflow and composite action runs, for anyone calling or copying one.
- [Synced files](docs/synced-files.md) lists every synced config, where it lands and how Renovate gets its settings.
- [README badges](BADGES.md) has the badge block each kind of cplieger repository carries.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Disclaimer

This project is built with care and follows security best practices, but it is intended for personal / self-hosted use. No guarantees of fitness for production environments. Use at your own risk.

This project was built with AI assistance. The human maintainer defines architecture, supervises implementation, and makes all final decisions.

## License

Apache-2.0. See [LICENSE](LICENSE).
