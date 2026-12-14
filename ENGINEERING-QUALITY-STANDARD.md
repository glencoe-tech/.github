# Glencoe Technology Engineering Quality Standard

**The quality contract every managed repository inherits: how code ships, how infrastructure
exists, and what CI must prove.**

> Status: **DRAFT 2.0.0** for CTO approval. Version 1.0.0 remains in force until this is approved.
> Changes land by pull request to this repository.
> Version 2.0.0 removes references to an organization and a runner pool that are gone, replaces
> repository tiers with lifecycle classes, and adds the founder-led operating model and the
> code-quality chapter. It removes no control that version 1.0.0 required; where a control is
> restated, section 8 says how.

This is the umbrella. Three chapters carry the detail, each in the `glencoe-tech/governance`
repository:

| Chapter | Subject | State |
|---|---|---|
| GECQ-001 `docs/ENGINEERING-CODE-QUALITY-STANDARD.md` | Code quality, technology profiles, technical debt, engineering skills | Draft, in review |
| GEDS-001 `docs/ENGINEERING-DOCUMENTATION-STANDARD.md` | Documentation | Adopted |
| GACS-1 `docs/api-contracts/GACS-1.md` | API contracts | Draft |

The universal agent contract is `docs/AGENT-OPERATING-STANDARD.md` in the same repository. CI trust
boundaries, credentials and enforcement mechanics are the subject of GECI-001, which is in
preparation and not yet published; section 1 rule 12 says what applies until it is.

## 1. The contract

The whole contract applies to every live repository in a managed organization, whatever its
lifecycle class.

1. **Fail closed.** A gate that cannot run (missing tool, missing configuration, an empty input set
   where files are expected) fails with a legible error. A check that passes having verified nothing
   is a defect.
2. **Zero warning debt on the gated surface.** Gated tools run warning-clean. New or changed code
   merges with no unreviewed finding.
3. **No suppression to get green.** Never disable, skip or path-exclude a check to make CI pass.
   Relief is a narrow, dated, owned exception.
4. **One canonical command.** Each repository's quality checks run identically locally and in CI.
5. **Pin everything executable.** Actions by commit, tools by version, providers by exact version
   with a committed lock file. No mutable `latest` in CI.
6. **Secrets never enter the repository.** No tokens, keys or credential exports in source, fixtures
   or documentation. Credentials a job needs are stored only as repository or environment secrets,
   scoped to what the job touches. A credential found in a repository is treated as exposed: rotate
   first, delete second.
7. **Pull requests, not pushes.** Default branches are protected, and changes reach them by pull
   request with its checks passing. Applies and deploys that change production run only from the
   default branch, through a `production` environment that admits only that branch.
8. **Report honestly.** A merge is not a delivery; a plan is not an apply; absence of a finding is
   not proof. Claims about live systems carry evidence, in the states the Agent Operating Standard
   defines.
9. **Language strategy.** TypeScript for web surfaces, Python for automation and services, Go where
   performance or trust demands it. New languages need a recorded decision (ADR-0006).
10. **Infrastructure and policy code are production code.** Terraform, workflows and policy
    definitions get the same review and checks as application code. An infrastructure repository
    formats, validates and plans on every pull request, applies only through its gated environment,
    commits its lock files, and guards destroys: a plan that destroys a resource is refused unless
    that destroy was explicitly admitted.
11. **Infrastructure exists only through infrastructure as code.** Every cloud resource is owned by a
    Terraform or OpenTofu root with remote state, pinned providers, a plan on every pull request and
    operator-gated applies. Creating or changing a resource by dashboard, raw API call or one-off
    script is a violation. Sanctioned exceptions: day-0 bootstrap imported immediately afterwards,
    and provider gaps documented in the owning repository. Application deploys are the carve-out:
    `wrangler` deploying Worker or Pages code, and builds the platform runs from Git, stay
    application deploys; the routes, domains, DNS, bindings and project objects around them are
    Terraform-owned. A resource found outside Terraform is adopted by an import pull request whose
    first plan shows no changes. The account, not any repository, is the source of truth for what
    exists; coverage is checked by read-only reconciliation of the accounts against Terraform state
    (ADR-0021).
12. **CI runs where its trust class allows.** A repository does not choose a runner for cost or
    convenience. A job that holds a credential does not share a runner with jobs that run
    pull-request code. Public repositories, and any job that runs code from a fork, use
    GitHub-hosted runners. The detailed lanes are defined by GECI-001 when it is published; until
    then the runner rules in the governance repository's README apply.

## 2. Operating model

Glencoe Technology has one human engineer, the CTO, supported by AI agents. The Founder-Led
Engineering Operating Model (governance repository, `docs/FOUNDER-LED-OPERATING-MODEL.md`, draft)
governs how this contract is applied:

- The CTO is the acceptance authority. No second human approver is required.
- The CTO's administrative merge and override stay available. An override is attributable and is
  never recorded as a successful validation.
- Quality gates stay enabled. Agents never use an administrative bypass and never accept their own
  work.
- Independent agent review is proportionate to the risk of the change. There is no universal
  requirement for two reviewers.

Rule 7 does not ask for a second person: the environment and the branch restrict where a production
change can come from, and the CTO authorizes it.

## 3. Lifecycle: what is asked beyond the contract

Every managed repository has a lifecycle class, recorded in the governance repository's
`policy/code-quality.json`. A class is confirmed by the CTO; until it is, the repository is
*proposed* or *held* and receives no enrollment and no remediation. The contract of section 1
applies in every case. The class decides only what is asked on top of it:

| Lifecycle | Quality profiles | Engineering skills | Debt remediation |
|---|---|---|---|
| Active product, active client application, shared infrastructure, template | Full, for its technologies | All that apply | Planned or proportionate; none may exist in a template |
| Experimental, migration candidate, sunset | Base only | Universal only | None: no modernization is asked |
| Proposed or held (class not confirmed) | None yet | None yet | None |
| Archived | None | None | None; enrolled before any unarchive |

"No modernization" means no new work is demanded. It never means an existing safeguard may be
bypassed.

A repository with no CI at all is out of contract. The minimum for any live repository is a
pull-request build check and secret scanning (`repo-minimum-gates.yml`).

## 4. Managed organizations

The managed organizations are listed in the governance repository's policy. Landing in a managed
organization is opting into this standard. What can be enforced differs by organization plan, and
this standard does not describe a control as enforced where the platform cannot enforce it.

## 5. Cloud accounts

- Placement and ownership of cloud accounts and their resources are recorded with the
  infrastructure Terraform.
- Never mint a broad account token for one job. Scope tokens to the surfaces the job touches, and
  store them only as repository or environment secrets.
- Zone security posture is owned by the zone's Terraform root. Changing it in a dashboard is a
  rule-11 violation.

## 6. Enforcement

Enforcement is mechanical where the platform allows it and detective where it does not. The
written contract is never weakened to match what can be enforced, and nothing is described as
enforced that is not.

Declared ownership (what is intended; each item is proven by its own evidence, not by this list):

- Policy, lifecycle, exceptions and the engineering skills: the governance repository.
- Shared checks and quality profiles: this repository. The quality profiles are added by pull
  request 42 and are not called by anything yet.
- Rulesets, organization settings and runners: the infrastructure Terraform is their intended
  owner. Today branch rulesets are set in organization settings.
- A change that would let a repository drop below what its lifecycle asks is a change to this
  document first.

## 7. Adoption

1. Its lifecycle class is confirmed.
2. It carries the agent contract and the engineering skills that apply to it.
3. It has the minimum checks, then the quality profiles for its technologies.
4. Anything it creates in a cloud account is behind Terraform.
5. Gaps are recorded with an owner. Debt is visible, never silent.

## 8. What changed from 1.0.0, control by control

| 1.0.0 | 2.0.0 | Effect |
|---|---|---|
| Rule 6: secrets never in the repository; tokens stored only as repository or environment secrets (§3) | Rule 6, with the storage rule moved into it | Unchanged |
| Rule 7: default branches protected; reviewed pull request; production through a `production` environment with required reviewers | Rule 7: default branches protected; pull request with checks passing; production through a `production` environment that admits only the default branch | "Required reviewers" removed: the platform does not offer it on the plan in use, and it implied a second person. Branch and environment restriction kept |
| §2 infra tier: fmt, validate, plan on pull request, gated apply, destroy guard, lock files | Rule 10 | Unchanged, now in the contract |
| §2 product and site tiers: build, type check or lint, tests, secret scanning | Section 3 and GECQ-001 | Carried by lifecycle and profiles; the minimum (build and secret scan) restated |
| Rule 11: coverage proven by a named recon job in a repository that no longer applies | Rule 11: coverage checked by reconciliation of accounts against state (ADR-0021) | Same requirement; the stale job name is gone |
| Rule 12 and §2: a fixed self-hosted runner label, budget details, a dated temporary overlay | Rule 12: placement by trust class; credential jobs separated; public and fork code on hosted runners | The retired label is gone. The separation rules are kept |
| §4: five governed organizations | Section 4: the list lives in governance policy | Stale names removed |
