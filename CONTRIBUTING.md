# Contributing — glencoe-tech

Applies to every repo in the org. The quality contract lives in
[ENGINEERING-QUALITY-STANDARD.md](ENGINEERING-QUALITY-STANDARD.md); this is the working agreement
around it.

## The flow

1. Branch from `main`; changes land by PR. No direct pushes to default branches.
2. CI must be green — and green must mean something: for infra repos, read the **rendered plan**
   on the PR, not just the HCL diff. A plan line of `N to import, M to change` with `M > 0` on an
   adoption PR must not be merged.
3. Production mutations (Terraform applies, deploys beyond preview) go through the `production`
   environment with required reviewers.
4. Commit messages say **why**, not just what. If a change was forced by a live incident or a
   provider quirk, the message records it — that is where the next engineer finds it.

## Hard rules

- **No dashboard infrastructure.** If you need a DNS record, tunnel, bucket, domain binding, or
  Access rule: PR to the owning Terraform repo (`glencoe-infra`, or `serenoty-labs/edge` for
  Serenoty edge and domain resources). Standard §1 rule 11.
- **No secrets in repos, ever** — including pasted tokens in issues/PR bodies. A leaked
  credential is rotated first and cleaned up second.
- **No legacy left behind.** Migrations reproduce properly, cut over, then delete — never rename
  or band-aid.
- **Do not choose a runner for cost or convenience.** Where a job runs follows its trust class:
  which lanes exist, which jobs may hold a credential, and which stay on GitHub-hosted runners are
  defined by GECI-001 and the infrastructure owner. Standard §1 rule 12.

## Getting a repo into contract

Follow the standard's §7: confirm the repository's lifecycle class, then add the minimum workflow
(PR build + secret scan, `repo-minimum-gates.yml`). When in doubt about a gate, copy the closest
in-contract repository of the same lifecycle class.

New or copied workflows also need `.github/actionlint.yaml` declaring the runner label, or
actionlint fails the PR with `label "avenra-ci" is unknown`:

```yaml
self-hosted-runner:
  labels:
    - avenra-ci
```

This repo is one of the org's two public repos, so **its own** workflows stay on GitHub-hosted
runners (free minutes; the appliance deliberately does not serve public repos). That is an
exception to document, not a pattern to copy into a private repo.
