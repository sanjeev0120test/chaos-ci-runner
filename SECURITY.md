# Security Policy

## Supported versions

Security fixes land on `main`. This repository has no published GitHub
Release tags yet; treat untagged commits as pre-release.

| Version | Supported |
| --- | --- |
| `main` | yes |
| older commits | no |

## Reporting a vulnerability

Do **not** open a public issue for security problems, leaked secrets, or
exploitable workflow defects.

Report privately through GitHub private vulnerability reporting on this
repository:

https://github.com/sanjeev0120test/chaos-ci-runner/security/advisories/new

Include:

- affected component (CLI, reusable workflow, composite action, example)
- commit SHA or workflow ref
- reproduction steps or proof of concept
- impact assessment (confidentiality / integrity / availability)

You should receive an acknowledgement within 7 days.

## Scope

`chaos-ci-runner` creates a throwaway k3d cluster on the CI runner,
injects faults, and writes a report. It must not be pointed at a shared
or production cluster. A finding that requires production access is out
of scope for this tool; a finding that lets a caller workflow escape its
own repository, leak `GITHUB_TOKEN`, or run attacker-controlled shell is
in scope.

## Built-in controls

| Control | Where |
| --- | --- |
| Least-privilege workflow tokens (`contents: read` by default) | `.github/workflows/` |
| Reusable workflow permissions: `contents: read`, `actions: read`, `pull-requests: write` | `.github/workflows/chaos-reusable.yml` |
| Caller inputs passed through environment variables and validated before use | `.github/workflows/chaos-reusable.yml` |
| `config` and `report_dir` limited to relative paths (`[A-Za-z0-9._/-]+`, no `..`, no leading `/`) | reusable workflow input validation |
| `chaos_ci_runner_ref` limited to `main`, `vX.Y.Z`, or a 40-character commit SHA; shell metacharacters rejected | reusable workflow input validation |
| `runner_os` allowlist: `ubuntu-latest`, `ubuntu-24.04`, `ubuntu-22.04` | reusable workflow input validation |
| Checkout does not persist credentials | `actions/checkout` with `persist-credentials: false` |
| Third-party Actions pinned to commit SHAs | `.github/workflows/` |
| Secret scanning (gitleaks) | `.github/workflows/gitleaks.yml` |
| Dependency updates via Dependabot; security fixes merge only after checks succeed | `.github/dependabot.yml` |
| SBOM and OpenSSF Scorecard | `.github/workflows/sbom.yml`, `.github/workflows/scorecard.yml` |

## Consuming the reusable workflow

Pin `chaos-reusable.yml` to a release tag or a full commit SHA. `@main`
remains accepted for existing callers. Set `chaos_ci_runner_ref` to the
same tag or SHA when you pin. Do not pass untrusted pull-request text
into `config`, `report_dir`, `chaos_ci_runner_ref`, or `runner_os`.

The nested `setup-cluster-tools` composite action is pinned to the
commit SHA that last changed it. A reusable workflow cannot name its
own future commit SHA before that commit exists, so the pin is updated
whenever the composite action changes. Pin the reusable workflow itself
to a release tag or SHA as well.

## Secrets

Never commit credentials, kubeconfigs, or cloud keys. CI uses the
job-scoped `GITHUB_TOKEN`. Optional `AUTO_MERGE_TOKEN` lives in GitHub
Actions secrets.

## Dependency policy

The `main` ruleset requires a pull request plus `lint + unit tests` and
`secrets scan`. Dependabot security fixes merge only after checks succeed.
Non-security major updates stay open. Direct pushes to `main` are blocked.
