# Contributing — glencoe-tech

Applies to every repository in a managed organization. The quality contract lives in
[ENGINEERING-QUALITY-STANDARD.md](ENGINEERING-QUALITY-STANDARD.md); this is the working agreement
around it.

## The flow

1. Branch from `main`; changes land by PR. No direct pushes to default branches.
2. CI must be green (the only other route is the CTO's attributable override, which is never
   recorded as a pass) — and green must mean something: for infra repos, read the **rendered plan**
   on the PR, not just the HCL diff. A plan line of `N to import, M to change` with `M > 0` on an
   adoption PR must not be merged.
3. Production mutations (Terraform applies, deploys beyond preview) run only from the default
   branch, through a `production` environment that admits only that branch. The CTO authorizes them.
4. Commit messages say **why**, not just what. If a change was forced by a live incident or a
   provider quirk, the message records it — that is where the next engineer finds it.

## Hard rules

- **No dashboard infrastructure.** If you need a DNS record, tunnel, bucket, domain binding, or
  Access rule: PR to the Terraform repository that owns it. Standard §1 rule 11.
- **No secrets in repos, ever** — including pasted tokens in issues/PR bodies. A leaked
  credential is rotated first and cleaned up second.
- **No legacy left behind.** Migrations reproduce properly, cut over, then delete — never rename
  or band-aid.
- **Do not choose a runner for cost or convenience.** Where a job runs follows its trust class: a
  job that holds a credential does not share a runner with pull-request code, and public
  repositories and fork code use GitHub-hosted runners. Standard §1 rule 12.

## Getting a repo into contract

Follow the standard's §7: confirm the repository's lifecycle class, then add the minimum workflow
(PR build + secret scan, `repo-minimum-gates.yml`). When in doubt about a gate, copy the closest
in-contract repository of the same lifecycle class.

A workflow that uses a self-hosted runner label also needs `.github/actionlint.yaml` declaring it,
or actionlint fails the PR with `label "forge-ci-k8s" is unknown`:

```yaml
self-hosted-runner:
  labels:
    - forge-ci-k8s
```

This repository is public, so **its own** workflows run on GitHub-hosted runners: public
repositories never run on a shared self-hosted runner. That follows from rule 12; it is not a
pattern to copy into a private repository.
