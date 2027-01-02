# glencoe-tech/.github

The organization repository for Glencoe Technology. GitHub reads it for three things: the
organization profile page, the community-health defaults that apply to every repository, and the
shared workflows other repositories call. It holds no product code.

## What lives here

| Path | What it is | Who reads it |
|---|---|---|
| [`profile/README.md`](profile/README.md) | The public organization page at github.com/glencoe-tech | Everyone |
| [`ENGINEERING-QUALITY-STANDARD.md`](ENGINEERING-QUALITY-STANDARD.md) | The quality contract every repository inherits: fail-closed CI, pinned tooling, PRs not pushes, secrets never in repositories, Terraform-only infrastructure | Every contributor and every CI gate |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | The working agreement around the standard: the PR flow, the hard rules, how to bring a repository into contract | Read before a first pull request |
| [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/) | The organization's issue forms, one per work type, and `config.yml` | Anyone opening an issue in a repository without its own forms |
| [`.github/workflows/repo-minimum-gates.yml`](.github/workflows/repo-minimum-gates.yml) | The reusable EQS floor, three jobs: a full-history gitleaks secret scan, a build that must succeed (on the repository's declared Node version), and the hosting-standard check. Jobs run on the `forge-ci-k8s` runner lane unless the caller passes `runs-on` | Repositories that call it, pinned by SHA |
| [`hosting-standard/`](hosting-standard/README.md) | The check behind the right-sized hosting standard: reads every `wrangler` config and the README's `## Hosting` record and fails when the declared tier does not match the config | `repo-minimum-gates.yml`, or a repository directly, pinned by SHA |
| [`api-contract/`](api-contract/README.md) | The API contract check (GACS-1): validates, lints and compares an OpenAPI 3.1 contract with its last release, and proves a generated SDK reproduces | Repositories that use it, pinned by SHA |
| [`docs-standard/`](docs-standard/README.md) | The documentation check behind GEDS-001: link integrity, governed-document fields, decision-record ids, documentation impact for high-impact paths, protected-document versions, plus advisory comment and sprawl warnings. Warn-only unless a repository is approved for `enforce` | Repositories that use it, pinned by SHA |
| [`policy/`](policy/README.md) and [`.github/workflows/policy.yml`](.github/workflows/policy.yml) | The security and quality policy run as a ruleset's required workflow: workflow rules, secret scan, zizmor and the repository's quality contract, with no setting the pull request can change. GECI-001 pilot | Organization rulesets, pinned by SHA |
| [`quality-profiles/`](quality-profiles/README.md) | The technology quality profiles of GECQ-001: pinned linters, formatters and type checkers for TypeScript and JavaScript (with React, Next.js and Astro), Python, Go, OpenTofu, Postgres migrations, shell, workflows, Dockerfiles, stylesheets and JSON/YAML; each with a lock of what it enforces and failing fixtures for its material rules; a pinned toolchain image for release qualification; and the finding-level ratchet prototype. Qualified in the image; uncalibrated; nothing calls it yet | The required policy workflow, once it is integrated |
| [`seo-standard/`](seo-standard/README.md) | The check behind the Website SEO Standard: audits a PR preview as the production site it will become, or the live site after a deploy, and fails only on critical findings (wrong or no indexing) | Public website repositories, pinned by SHA; glencoe-infra's Search Console monitor |
| [`workers-rollback/`](workers-rollback/README.md) | Automated recovery of a Workers Builds site after a failed post-deploy smoke check on `main`'s head: a recovery App opens a pure-revert PR of the failed commit and arms auto-merge (only when `main` has a `pull_request` rule), the smoke PASS on the merge is the recovery, and every stage goes to one issue and a signed HQ fact. It runs from this repository at a pinned SHA, never from the site | A site's locked caller workflow, pinned by SHA |

`hosting-standard/`, `api-contract/`, `docs-standard/`, `policy/`, `seo-standard/` and `workers-rollback/` each have a
self-test workflow (`hosting-standard-selftest.yml`, `api-contract-selftest.yml`, `docs-standard-selftest.yml`,
`policy-selftest.yml`, `seo-standard-selftest.yml`, `workers-rollback-selftest.yml`) that runs on pull requests and on
pushes to `main`. To run the tests locally:

```sh
python3 -m unittest discover -s hosting-standard/tests
python3 -m unittest discover -s docs-standard/tests
python3 -I -m unittest discover -s policy/tests
python3 -m unittest discover -s seo-standard/tests
python3 -I -m unittest discover -s workers-rollback/tests
make -C api-contract test        # installs the pinned toolchain, then runs every self-test case
```

## Issue forms

Every repository without its own `.github/ISSUE_TEMPLATE/` uses these forms. There is one form per
work type: Program, Epic, Feature Delivery, Task, Bug, Decision, Research, Qualification, Risk and
KTLO. Blank issues are off. The "Product and Work Standard" link on the new-issue page explains which
type to choose and what each one needs.

The forms are generated from the Product and Work Standard, not edited by hand. A change to a form is
a change to the standard: make it there and regenerate them, so the forms and the board stay in step.
A repository may add a stricter, more specific form of its own. It may not remove or weaken the
fields a work type requires.

## Ownership

Glencoe engineering governance owns this repository. Changes land by pull request and are accepted
by the organization's human acceptance authority. Because the repository is public, nothing private
belongs here: no internal product details, credentials, customer names or security findings.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) first. In short: branch from `main`, open a pull request,
and keep CI green, with every check proving something real. Infrastructure changes go to the owning
Terraform repository, never to a dashboard.
