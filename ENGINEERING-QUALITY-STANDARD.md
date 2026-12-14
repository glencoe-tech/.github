# Glencoe Technology Engineering Quality Standard

**The quality contract every managed repository inherits: how code ships, how infrastructure
exists, and what CI must prove.**

> Status: **DRAFT 2.0.0** for CTO approval. Version 1.0.0 remains in force until this is approved.
> Changes land by pull request to this repository.
> Version 2.0.0 removes references to organizations and runners that no longer exist, replaces
> repository tiers with lifecycle classes, and adds the founder-led operating model and the
> code-quality chapter.

This is the umbrella. Three chapters carry the detail, each in
[`glencoe-tech/governance`](https://github.com/glencoe-tech/governance):

| Chapter | Subject |
|---|---|
| GECQ-001 `docs/ENGINEERING-CODE-QUALITY-STANDARD.md` | Code quality, technology profiles, technical debt, engineering skills |
| GEDS-001 `docs/ENGINEERING-DOCUMENTATION-STANDARD.md` | Documentation |
| GACS-1 `docs/api-contracts/GACS-1.md` | API contracts |

CI trust boundaries, credentials and enforcement mechanics are GECI-001's. The universal agent
contract is `docs/AGENT-OPERATING-STANDARD.md`.

## 1. The contract

1. **Fail closed.** A gate that cannot run (missing tool, missing configuration, an empty input set
   where files are expected) fails with a legible error. A check that passes having verified nothing
   is a defect.
2. **Zero warning debt on the gated surface.** Gated tools run warning-clean. New or changed code
   merges with no unreviewed finding.
3. **No suppression to get green.** Never disable, skip or path-exclude a check to make CI pass.
   Relief is a narrow, dated, owned exception in the central register (GECQ-001).
4. **One canonical command.** Each repository's quality checks run identically locally and in CI.
5. **Pin everything executable.** Actions by commit, tools by version, providers by exact version
   with a committed lock file. No mutable `latest` in CI.
6. **Secrets never enter the repository.** No tokens, keys or credential exports in source, fixtures
   or documentation. A credential found in a repository is treated as exposed: rotate first, delete
   second.
7. **Pull requests, not pushes.** Changes reach a default branch by pull request with its checks
   passing. Deploys that change production come from the default branch only.
8. **Report honestly.** A merge is not a delivery; a plan is not an apply; absence of a finding is
   not proof. Claims about live systems carry evidence, in the states the Agent Operating Standard
   defines.
9. **Language strategy.** TypeScript for web surfaces, Python for automation and services, Go where
   performance or trust demands it. New languages need a recorded decision (ADR-0006).
10. **Infrastructure and policy code are production code.** Terraform, workflows and policy
    definitions get the same review and checks as application code.
11. **Infrastructure exists only through infrastructure as code.** Every cloud resource is owned by a
    Terraform or OpenTofu root with remote state, pinned providers, a plan on every pull request and
    operator-gated applies. Creating or changing a resource by dashboard, raw API call or one-off
    script is a violation. Sanctioned exceptions: day-0 bootstrap imported immediately afterwards,
    and provider gaps documented in the owning repository. Application deploys are the carve-out:
    `wrangler` deploying Worker or Pages code, and builds the platform runs from Git, stay
    application deploys; the routes, domains, DNS, bindings and project objects around them are
    Terraform-owned. A resource found outside Terraform is adopted by an import pull request whose
    first plan shows no changes. Coverage is proven by `glencoe-infra`'s daily read-only coverage
    check, because the account, not any repository, is the source of truth (ADR-0021).
12. **CI runs where its trust class allows.** Runner placement, isolation and which jobs may hold a
    credential are defined by GECI-001 and the infrastructure owner. A repository does not choose a
    runner for cost or convenience.

## 2. Operating model

Glencoe Technology has one human engineer, the CTO, supported by AI agents. The
Founder-Led Engineering Operating Model (`governance` `docs/FOUNDER-LED-OPERATING-MODEL.md`)
governs how this contract is applied:

- The CTO is the acceptance authority. No second human approver is required.
- The CTO's administrative merge and override stay available. An override is attributable and is
  never recorded as a successful validation.
- Quality gates stay enabled. Agents never use an administrative bypass and never accept their own
  work.
- Independent agent review is proportionate to the risk of the change.

## 3. Lifecycle: the same contract, sized to the repository

Every repository has a lifecycle class, recorded in `governance` `policy/code-quality.json`. The
contract applies to all of them; what is asked beyond it scales.

| Lifecycle | What is asked |
|---|---|
| Active product, active client application, shared infrastructure, template | The full contract, the full quality profiles for its technologies, and the applicable engineering skills |
| Experimental, migration candidate, sunset | Rules 5, 6, 8 and 11, the agent contract and the universal skills. No modernization and no debt remediation |
| Archived | Nothing. Enrolled before any unarchive |

A repository with no CI at all is out of contract. The minimum for any live repository is a
pull-request build check and secret scanning (`repo-minimum-gates.yml`).

## 4. Managed organizations

`glencoe-tech`, `glencoe-delivery`, `serenoty-labs` and `engcpower`. Landing in a managed
organization is opting into this standard. What can be enforced differs by organization plan, and
this standard does not describe a control as enforced where the platform cannot enforce it.

## 5. Cloudflare

- Glencoe runs three Cloudflare accounts (Core, Internal, Delivery). Placement and ownership are in
  `glencoe-infra` `docs/cloudflare-accounts/POLICY.md`.
- Never mint a broad account token for one job. Scope tokens to the surfaces the job touches.
- Zone security posture is owned by the zone's Terraform root. Changing it in the dashboard is a
  rule-11 violation.

## 6. Enforcement

Enforcement is mechanical where the platform allows it and detective where it does not. The
written contract is never weakened to match what can be enforced, and nothing is described as
enforced that is not.

- Policy, lifecycle, exceptions and the engineering skills: `glencoe-tech/governance`.
- Shared checks and quality profiles: this repository.
- Rulesets, organization settings and runners: `glencoe-infra`, as Terraform.
- A change that would let a repository drop below its lifecycle's requirements is a change to this
  document first.

## 7. Adoption

1. Its lifecycle class is confirmed.
2. It carries the agent contract and the engineering skills that apply to it.
3. It has the minimum checks, then the quality profiles for its technologies.
4. Anything it creates in a cloud account is behind Terraform.
5. Gaps are recorded with an owner. Debt is visible, never silent.
