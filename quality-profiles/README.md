# quality-profiles

The technology quality profiles of the Engineering Code Quality Standard (GECQ-001): for each
technology Glencoe uses, one directory that pins established tools, configures them, records what
that configuration actually enforces, and proves it against fixtures.

**Status:** built and qualified in the pinned toolchain image. Nothing calls these profiles yet: no
workflow in this or any other repository runs them, and no repository is enrolled. A profile below
1.0.0 is uncalibrated: it has not been tuned against real repositories and must not be wired to a gate as is.

## Coverage

| Technology in the estate | Profile | Tools (pinned) | Material rules |
|---|---|---|---|
| TypeScript, JavaScript | `typescript` | ESLint 9.39.5 with typescript-eslint 8.75.0 (strict, type-aware for TypeScript), Prettier 3.10.2, TypeScript 5.9.3 | 23 |
| React (`*.tsx`, `*.jsx`) | `typescript` | react-hooks and jsx-a11y rules | included above |
| Next.js | `typescript`, overlay `next` | `@next/eslint-plugin-next` 16.5.1, on only where the tree holds a `next.config.*` | included above |
| Astro (`*.astro`) | `typescript` | eslint-plugin-astro 1.7.0 | included above |
| Vite | `typescript` | No Vite-specific lint exists; Vite projects are covered as TypeScript and React | |
| Python | `python` | Ruff 0.15.20 (lint and format), mypy 2.2.0 strict, against the repository's own environment (`--target-python`) | 20 |
| Go | `go` | golangci-lint 2.16.0 (generated files included, and a generated-code header hides nothing; no issue caps; linter directives are findings), gofmt and `go list` (Go 1.27.5) | 23 |
| OpenTofu and Terraform (`*.tf`, `*.tofu`) | `opentofu` | OpenTofu 1.11.5 `fmt`, tflint 0.63.1 | 6 |
| PostgreSQL (`*.sql`, `*.psql`, `*.pgsql`: migrations, and tests, seeds, queries and scripts read as psql runs them; not D1 migrations) | `sql-postgres` | squawk 2.43.0 | 6 |
| SQLite: Cloudflare D1 migrations (the `*.sql` files directly in a D1 binding's `migrations_dir`) | `sql-sqlite` | SQLite 3.40.1, the toolchain image's Python `sqlite3`, under D1's authorizer and limits | 6 |
| Shell | `shell` | ShellCheck 0.11.0, shfmt 3.13.1 | 4 |
| GitHub Actions | `github-actions` | actionlint 1.7.12 (with ShellCheck for `run:` steps), zizmor 1.33.1 (`--strict-collection`) | 6 |
| Dockerfiles (`Dockerfile`, `Dockerfile.*`, `Dockerfile-*`, `*.dockerfile`, `Containerfile`) | `docker` | hadolint 2.16.1 | 6 |
| CSS and SCSS | `styles` | Stylelint 18.2.0 (standard and standard-scss), Prettier | 6 |
| JSON and YAML | `config-files` | Prettier 3.10.2: must parse, and one format | 3 |
| Markdown and MDX | none here | GEDS-001 `docs-standard/` already checks documentation; no second control | |
| Secrets | none here | `repo-minimum-gates.yml` (gitleaks) and the required policy workflow | |
| Test code (unit, integration, end-to-end) | the profile of its language | Linted, formatted and type-checked like other code; a focused test and an unconditional skip are findings. Contract tests are GACS-1's (`api-contract/`) | |

One hundred and eight material rules in all (the counts the self-test proves). No profile exists for a technology
the estate does not use.

**Go 2.0.0 (glencoe-tech/.github#55).** golangci-lint by default reports at most 3 issues with the same text,
50 per linter and one per line, so a finding past a cap never reached the ratchet. The profile turns all three
caps off. An enrolled Go repository's inventory grows by the findings the caps were hiding; its baseline is
generated at 2.0.0.

**Go 3.0.0 (glencoe-tech/.github#63).** Go 1.27.5 and golangci-lint 2.16.0, so a module that declares
`go 1.27` can be linted at all (golangci-lint 2.12.2, built with Go 1.26, refused one). Every in-source
directive that an enabled linter obeys is now a finding, like `nolint` (`gecq:suppression-*`, fixture
`fail/suppressed-directives`); relief is a dated exception. Two independent reviews and probes of the real
binaries found them:

| Directive | Obeyed by | Reported as |
| --- | --- | --- |
| `//nolint`, and `// /nolint` (golangci-lint strips leading slashes and spaces) | every linter | `suppression-nolint` |
| `#nosec`, also glued to more text (`#nosecG204`, `#nosecx`), line or block comment | gosec | `suppression-nosec` |
| `//gosec:disable` | gosec | `suppression-gosec-disable` |
| `// bodyclose:handled` on a function (every call of it is skipped); new in 2.16.0 | bodyclose | `suppression-bodyclose-handled` |
| `//revive:disable` (`-line`, `-next-line`, `:rule`) | revive | `suppression-revive-disable` |
| `//exhaustive:ignore` | exhaustive | `suppression-exhaustive-ignore` |
| `//gocyclo:ignore`, with any whitespace before `ignore` (gocyclo trims it, form feed and U+2028 included) | gocyclo | `suppression-gocyclo-ignore` |
| `//gocognit:ignore` | gocognit | `suppression-gocognit-ignore` |
| `//lint:ignore U1000`, `//lint:file-ignore U1000` (staticcheck's own checks ignore them; unused obeys them) | unused | `suppression-lint-ignore` |
| `//line` or `/*line*/` (pointing at a file that is not Go, it drops a finding) | every linter | `suppression-line-directive` |

The suppression scan (every profile's) reads each file two ways and reports a match of either: lines as
Python's `str.splitlines` ends them (a superset of where Python, JavaScript and YAML end a line, a lone
carriage return included), and lines as Go ends them (at a newline only, with carriage returns deleted).
Every match is reported in the first numbering, the one fingerprints use, over every line its text touches.
A fingerprint hashes the text of those lines, so a directive added inside another match (a pattern with a
greedy prefix such as `#.*noqa` reaches across a lone carriage return in Go's reading) changes what that
finding covers and is a new finding, not merged into the old one. A seeded test inserts directives at random
into files mixing every line end either reading knows, and requires a new fingerprint each time. Neither a directive split by a character a Go linter reads
as a space nor one placed after a lone carriage return escapes it. Except `bodyclose:handled`, golangci-lint
2.12.2 obeyed all of these too: the 2.x profiles did not report
them. Probed and not obeyed: a block-comment `nolint`, `#NOSEC`, staticcheck checks under `lint:ignore`, and
contextcheck's `@contextcheck` annotation. The suppressions check changed, which the release rule treats as
a review item: hence the major. An enrolled Go repository gains a finding for each directive it uses (on the
estate's Go code, measured 2026-12-17: only the `nolint` directives already reported).

**A generated-code header hides nothing** (CTO, 2026-12-17: hand-written code must not escape analysis by
declaring itself generated). The header is free text, and some linters skip a file that carries it by their own
design, with no setting to stop them (revive, ineffassign, unused, some staticcheck checks); the profile already
turns golangci-lint's own generated-file filter off. So no linter is shown one. When a checked Go file has a
comment holding `// Code generated ` or `// Created by cgo - DO NOT EDIT` as Go reads it (Go drops carriage
returns inside a comment), golangci-lint runs on a copy of the tree (without `.git`) where exactly one byte per
marker changes: the last letter of its second word changes case (`// Code generateD `, `// Created bY cgo`),
which every reader of the header compares exactly. A comment still starts with the same word, so a rule that reads
a doc comment's form (revive's `exported`) reports what it reports on the repository. Every Go file under the
directory is rewritten, listed or not, because golangci-lint loads Go files by itself (`./...`), `node_modules/`
included when Git cannot list the tree. No carriage return, comment
boundary or directive changes (`//line\r...` stays an ordinary comment, as Go reads it in the repository), and no
code, string, line or column, so every finding keeps its place; the repository is never written. staticcheck
also reads raw lines, strings included: a raw string's line that starts with a marker cannot be hidden without
changing the string, so qp refuses that file (exit 2). In the estate's 120 Go files, 9 are rewritten (the sqlc
output and qp's own fixture) and none is refused, measured 2026-12-17. gofmt, `go list` and the directive scan read the
repository's own bytes. Real generated code is checked like any other: on the estate's sqlc output (4 files in the
Go template, 4 in backline) it added no finding, measured 2026-12-17. Tests write the header seven ways (plain,
CRLF, a carriage return inside it, after the package clause, in a block comment, after a byte-order mark, the old
cgo form); each file's unused helper and ineffectual assignment is reported, and a control shows each form hiding
at least one of them when the linter reads the repository itself. Two more tests come from independent reviews:
a division written `a /\r*p` stays a division, and `//line\r...` holding a marker stays an ordinary comment, so
the errors after each are still reported on their own lines. The toolchain image has no C compiler (`CGO_ENABLED=0`),
so a cgo file is `go:file-not-linted`, never read through its generated output.

**sql-postgres 1.0.0: every `*.sql`, `*.psql` and `*.pgsql` file, read as PostgreSQL** (CTO, 2026-12-17: extend
SQL coverage using the appropriate dialect). Migrations (`migrations/*.sql`, `*/migrations/*.sql`) keep the
`migrations` check, every squawk rule on. Every other SQL file (pgTAP tests, seeds, sqlc queries, operator
scripts) gets the `sql` check: squawk with `squawk-sql.toml`, which leaves out three rules, each with its measured
reason in that file (`require-timeout-settings` 168 hits; `transaction-nesting` 9 and `ban-uncommitted-transaction`
1, all false). Stated limit: an operational script's DDL is not held to lock timeouts, and an operator script that
leaves a transaction open or commits early is not reported.

Most of these files are psql scripts, so the check reads each as psql runs it (`psql_as_sql`), and wherever qp
cannot tell what psql would send, the run stops (exit 2) instead of guessing. qp reads only the meta-commands the
estate's scripts use (`\echo`, `\qecho`, `\warn`, `\pset`, `\timing`, `\t`, `\x`, `\a`, `\q`,
`\if`/`\elif`/`\else`/`\endif`, `\set`, `\unset`, `\gset`, `\g`, `\gx`, `\gdesc`, and `\i`/`\ir` of a SQL file in the
repository); any other stops the run, among them `\!`, `\o`, `\gexec`, a backtick, `\g` with a target, an include of
an absolute path or one through `..` (a file the script may have written with `COPY ... TO`), and every `\copy`:
psql opens its file from its own working directory, which qp cannot know (`dev/fd/0` run from `/` is the script
itself when it is piped to psql). A meta-command's arguments end, as in psql, at any backslash
outside quotes: the next meta-command is read, and after `\\` SQL resumes and is read. The `\g` family ends the
statement before it; `\;` and `\:` are SQL. A variable sent quoted or tested is safe whatever it holds (`:'v'` a
string, `:"v"` an identifier, `:{?v}` a boolean; `::type` is a cast). A bare `:v` is sent as SQL, so it is read only
when a `\set` in the script gives it a value qp read (psql reads the value as SQL, and so does qp). The run stops where qp cannot know what would be sent as SQL:
- any COPY that names `stdin` (a variable sent as the `COPY` keyword included): psql runs the "data" lines as SQL
  when the server refuses the COPY;
- a `\set` value holding another variable (psql expands it) or a backslash escape (`\x0a` is a line break);
- a variable name that is not ASCII letters, digits and `_` starting with a letter or `_` (psql also accepts digits
  and other letters first, and `[1:2]` would then be a variable), and a command name psql rejects (`\set'v'`);
- a variable set inside an `\if` branch and then sent as SQL (`:v`; quoting it, `:'v'`, or testing it, `:{?v}`, is
  fine);
- any other bare `:v`: psql also sets variables from `psql -v`, from a `\gset` query (which keeps the old value when
  the query fails or returns no row, and whose quote functions may be the script's own) and by itself
  (`LAST_ERROR_MESSAGE` holds the script's own error text). Send such a value quoted (`SELECT id AS v ... \gset`, then
  `:'v'`), which psql quotes for you;
- a bare `:v` after psql may have changed it, even when a `\set` gave it a value: after an included file (`\i`,
  `\ir`), for a variable psql sets itself (`LAST_ERROR_MESSAGE`, `ROW_COUNT`, `SQLSTATE` and the rest its
  documentation lists, `_PSQL_SETS` in qp.py; a later psql may add more), and after a `\gset` that could set it. A
  `\gset` names its variables for certain only when every column ends in `AS <name>`; otherwise the server names
  them (`btrim` for `TRIM`, `int4` for a cast, every column of a `*`; after `\;`, the last query's; with a variable
  in a column name, whatever it holds), and qp forgets every variable with its prefix;
- a bare `:v` whose value is more than one token (a word, a number or a plain string), or that touches what is next
  to it: psql reads a value apart from its neighbours and the server reads them joined, so with `m` set to `-`,
  `:m-` is a comment to the server only. Set it off with spaces or punctuation (`id = :v`, `(:v)`, `:v::int`);
- a carriage return not followed by a line feed, migrations included: it ends a `--` comment for psql but not for
  squawk;
- a quote after a backslash in a standard string, migrations included. Only there do the server's two ways of
  reading strings (`standard_conforming_strings` on or off) disagree on where a string ends, and the setting can come
  from any spelling or from outside the file.

psql skips a false `\if` branch, and qp cannot tell which branch runs, so SQL in every branch is read. Nothing
inside quotes, comments or dollar-quoted bodies changes, and lines never move. Strings are found as PostgreSQL finds
them: `$` continues an identifier (`x$$$` opens no string), and a dollar tag takes any non-ASCII character. On the estate's 10 SQL repositories this stops 6 pgTAP test files in
peeps-bravo, which build a `\gset` value with `quote_literal` and send it bare (132 uses); each becomes `:'v'` (glencoe-delivery/peeps-bravo#222). squawk runs on a copy holding the
rewritten files; the repository is never written. Stated limit: a script run by a role that may write server files
(`pg_write_server_files`) on the machine holding the repository could write an SQL file there and then include it;
qp checks the file as the repository holds it, so such scripts must run with a role that cannot write server files. Eight independent reviews, checking against psql 14, 15 and 17 themselves,
found more than twenty ways earlier readers hid SQL or a shell command; each is a test.

A file squawk cannot parse is `squawk:syntax-error`, which cannot be inventoried. Measured on the estate's 10 SQL
repositories, 2026-12-17: the `sql` check reports no syntax error. The `migrations` check (unchanged from 0.3.0)
reports 10,905, all in SQL that is not PostgreSQL as squawk reads it: Cloudflare D1 (SQLite) migrations in vendro
(2,825), ClickHouse migrations in axentra-core, and an axentra-core schema whose statements are separated by a
`-- >>>AXSTMT<<<` marker instead of semicolons (7,713). Those repositories cannot pass this profile until their
SQL is checked in its own dialect or written as PostgreSQL scripts.

**sql-postgres 2.0.0: Cloudflare D1 migrations are SQLite, not PostgreSQL** (`"disowns": ["d1-migrations"]`). A
`*.sql` file directly in the `migrations_dir` of a D1 binding (default `migrations`, from the directory of the
`wrangler.toml`, `wrangler.json` or `wrangler.jsonc` that declares it; top level and every `env`) is not claimed
by sql-postgres. No profile checks SQLite, so such a file is listed by `census --unchecked` as `sqlite (a
Cloudflare D1 migration): no profile checks it`, which the gate refuses: disowning changes the reason a file fails,
never whether it passes, so pointing `migrations_dir` at PostgreSQL only makes that SQL unchecked. A wrangler
configuration that cannot be read stops the run when the tree has any `*.sql`. Dropping a claimed path is a review
item, hence the major. vendro's five D1 migrations move from `squawk:syntax-error` to unchecked SQLite, and
then to sql-sqlite, below.

**sql-sqlite 1.0.0: D1 migrations are applied as D1 applies them** (CTO, 2027-01-02: close the SQLite gap without
weakening coverage). The profile `"claims": ["d1-migrations"]`: of the `*.sql` files it applies to, it takes exactly
the ones sql-postgres disowns, so a D1 migration is checked by one profile and the rest of the SQL stays
PostgreSQL. A tree with no wrangler configuration has no D1 migration: its `migrations/*.sql` stay sql-postgres's.
The check (`d1-apply`, in qp, no tool downloaded) does what `wrangler d1 migrations apply` does to a new database,
one database per `migrations_dir`:

- **Order.** wrangler's `compareMigrationPaths` (workers-sdk, since 2026-09-21): by the number JavaScript's
  `parseInt` reads before the first `_`, numbered names first, then by name in UTF-16 order. wrangler from
  2026-03-31 to 2026-09-21 sorted by name only, and before that took the file system's order. Where the number
  and name orders differ (`1_a`, `9_b`, `10_c`) the result depends on the wrangler release: `sqlite:d1-order`.
- **What is applied.** A file whose name starts with a dot, or a symbolic link, is never applied by wrangler
  (its `*.sql` glob skips dot files, and it takes regular files only): `sqlite:d1-not-applied`, not run here.
  A binding that sets `migrations_pattern` stops the run: qp does not read that glob, so it cannot tell which files
  wrangler applies.
- **Each migration** is read as Node reads it (UTF-8, a bad byte replaced), followed by wrangler's own
  `INSERT INTO "d1_migrations"` line (or the binding's `migrations_table`, which wrangler creates through D1 first;
  bindings sharing a directory with different tables are separate runs), split into statements where `sqlite3_complete` splits them (a port of
  SQLite's state machine, proven against SQLite's own function; linear in the file), and run in one transaction,
  as D1 runs one. The first statement that fails is a finding at the line where it starts, and the directory
  stops there (`sqlite:error`): a syntax error, a table a later file creates, a duplicate column, a constraint,
  a foreign key left broken at commit (D1 enforces them), a missing final `;` (it runs into wrangler's
  `INSERT`). A file that leaves no record of itself in `d1_migrations` (it ends inside a comment) would be
  applied again by wrangler: `sqlite:d1-unrecorded`, and the files after it are still applied. wrangler's local
  apply drops one `BEGIN TRANSACTION;` and one `COMMIT;` and refuses a migration whose text still says
  `BEGIN TRANSACTION`, even in a comment: `sqlite:d1-transaction`.
- **What D1 refuses,** as workerd's `SqliteDatabase::setupSecurity` sets it up for D1 (wrangler's local D1 is a
  Durable Object on this code, and D1's documentation cites it for its functions): defensive mode; D1's limits
  (100,000-byte statements, 100 columns, 100 parameters, 5 compound `SELECT` terms, no attached database, and
  the rest of workerd's list); foreign keys on; and its authorizer under the `SqlStorageRegulator`. Transaction
  control (`BEGIN`, `COMMIT`, `SAVEPOINT`, ...) is `sqlite:d1-transaction` (D1's documentation: it rejects
  them, and runs the migration in a transaction itself). A `PRAGMA` outside the allowlist or with an argument
  its signature refuses, a function or virtual-table module outside the allowlist, `ATTACH`, a temporary table,
  and a name starting with `_cf_` are `sqlite:d1-refused` (a name `ALTER TABLE ... RENAME TO` gives is checked in
  the schema after the statement: workerd's patched SQLite shows it to the authorizer, 3.40.1 does not). The lists are `sql-sqlite/d1-policy.json`, copied
  from workerd at a named commit; a change to it is a lock change, classified for review.
- A statement running longer than D1's 30 seconds for one query is stopped (`sqlite:error`), one run applies
  migrations for at most 300 seconds in all, and SQLite may use at most 1 GiB: past either bound the statement
  is a `sqlite:error`, so the gate cannot be held up by a migration.

Every rule but `sqlite:d1-unrecorded` is `not_analysed`: after a failure the later migrations were not applied,
and a file wrangler never applies, or an order that depends on the release, was not checked, so none of them can
be inventoried as debt. **SQLite versions:** the lock pins 3.40.1, the library of the pinned image's Python, and
the check refuses to run on another (checked in the process, not only by the version command). D1's documentation
names no version; workerd, which runs D1 locally, builds SQLite 3.56.0 (commit `02256fd6`, pinned by workerd
`8163594e`). Syntax or a function added after 3.40.1 (`concat`, `unhex`, JSONB) is refused here though D1 may
accept it, and the finding says so: a false failure, never a false pass. The reverse, 3.40.1 accepting what
D1's SQLite refuses, would be a false pass; no such change between the two versions is known for migration SQL,
but that is not proven, and D1 in production may run another build than workerd's. What D1 itself refuses comes
from its authorizer and limits, which the check applies. vendro (`059d921`, wrangler 4.177.0): census selects
sql-sqlite, `census --unchecked` is empty, and its five migrations apply with no finding.

**Python 3.0.0: mypy reads the repository's own environment, and nothing in it runs.** A repository's
lock usually pins its own mypy, so installing it into the toolchain's interpreter replaces the pinned mypy
(qp then refuses), and installing it anywhere else hides every third-party import from mypy
(`import-not-found`, and decorators it cannot see become `untyped-decorator`). Measured on
glencoe-fastapi-template on 2026-12-16: 139 `import-not-found` and 104 `untyped-decorator` without the
environment, 117 real errors and no import failure with it.

- The caller installs the repository's lock into a virtual environment **outside the checkout** (one in
  the checkout would itself be checked) and passes its interpreter as `--target-python <path>` (`run`,
  `inventory`, `ratchet`). A path that is not an executable file in a virtual environment (`pyvenv.cfg`
  beside its `bin` directory, one `lib/python3.*/site-packages`) is refused before anything runs, and
  without one the python profile refuses (exit 2).
- **qp never runs that interpreter.** Starting it would run its dependencies' code: a `.pth` file's
  `import` line runs at every start, and could rewrite the files being checked (an independent review
  showed a defect turned into a PASS that way). qp reads the environment instead: its `site-packages`,
  and of each `.pth` file only the lines that name a directory, skipping the `.pth` files Python's `site`
  skips (a name starting with a dot, a hidden file) and any that are not UTF-8. mypy's
  `--python-executable` gets a shim: the toolchain's own Python (`-I -S`), which prints that list as
  mypy's answer and runs nothing else. It never puts an environment directory on its own path: a second
  review showed that running mypy's `pyinfo.py` with those directories first imports `sysconfig` from
  them, which is environment code. The answer is the one the environment's own interpreter would give
  (site-packages, then the `.pth` directories), so a module found in both resolves as Python would.
- **No tool inherits a `PYTHON*` variable** from the gate's process. `PYTHONUSERBASE` pointed at the
  environment made the toolchain's own mypy run the environment's `.pth` code (a third review). Every
  tool starts without them, with user site-packages off.
- An import mypy cannot resolve (`mypy:import-not-found`) is a coverage gap: a missing or incomplete
  environment cannot pass by being inventoried, and an optional import a repository really lacks needs a
  dated exception.
- The self-test runs the fixtures with no environment beyond the standard library.
- Run the gate on a checkout the job cannot push from: installing the environment (`--require-hashes
  --no-deps --only-binary :all:`) runs no package code, and qp runs none, but the job should hold no
  write credential in any case.

**Python 2.0.0 calibration (CTO decisions C1-C7, 2026-12-16).** Ruff and mypy each read their own scope.

- **Ruff, in a tests directory** (`tests/**` or `**/tests/**`): unittest-style assertions (PT009, PT027,
  PT018), test names that quote the behaviour (N802), imports inside a test (PLC0415), `assert` (S101) and
  literal expected values (PLR2004) are allowed. Any directory named `tests` counts as test code to both
  tools, so a product package must not be named `tests`. A
  file named `test_*.py` or `*_test.py` elsewhere gets only the 1.0.0 relief (S101, PLR2004), because a bare
  file-name key also matches production modules such as `billing/test_mode.py`.
- **mypy, in a test package** (`tests.*` or `*.tests.*`): annotations need not be present. What is annotated
  is still type-checked, generics included. A value returned by an untyped helper is `Any`.
- **Print:** `print` (T201) is allowed in the repository's root `scripts/` and in any `__main__.py`.
  Anywhere else it is still a finding, including a `scripts` package inside the product, and so is a magic
  value outside tests.
- **Coverage:** `# pragma: no cover`, in any spelling coverage.py honours, is allowed only on an
  `except ImportError:` or `except ModuleNotFoundError:` line. The scan reads that one line, so it cannot
  prove the `try` holds an import; review checks that.
- **Unchanged:** E501, S603 and S607 stay on everywhere. A justified line-length case is a dated exception
  (below). A test file outside a `tests` package stays fully strict for mypy, because mypy cannot scope by
  file name.

## What a profile holds

```text
<profile>/
  profile.json           name, version, pinned tools, the checks, material rules, exclusions, thresholds,
                         the rules that mean a file was not analysed
  <tool configuration>   passed to the tool explicitly; the target's own configuration is not read
  effective.lock.json    what the profile enforces (generated, never edited)
  fixtures/pass/<case>   correct code: must produce no finding
  fixtures/fail/<case>   one per material rule: must fail with that rule's identity
package.json, package-lock.json   the Node toolchain, shared by the profiles that need it
toolchain/               the pinned image every tool is qualified in
```

## Rules a profile follows

- **Central configuration only.** Each tool is run with the profile's configuration. A repository's
  own configuration and its ignore files do not decide what is checked.
- **What is checked is what Git lists.** Every tracked file, and every untracked file Git does not
  ignore, read NUL-separated so that no file name is dropped. Linters and formatters are given that
  list, not a glob, so a tracked file under `dist/` or `coverage/` is checked and ignored build
  output is never read. A tracked symbolic link to a directory is skipped when Git lists the files
  under its target (they are checked under their own names). A link whose target is missing or
  outside the repository, a submodule, a nested repository and a special file are each reported as
  `gecq:path-not-checked`; the rest of the tree is still checked. A regular file that cannot be read
  is an error. A Go file outside every package the linter loads (a build constraint no
  `--build-tags` set satisfies, a nested module, `testdata/`) and a `.tofu` file (tflint does not read it) are findings, not silences. TypeScript strictness is forced flag by flag on the command line,
  including against `"noCheck": true`.
- **A switch-off directive is a finding.** `# noqa`, `# type: ignore`, `# mypy:` comments,
  `# fmt: off`, `eslint-disable`, `@ts-ignore`, `prettier-ignore`, `//nolint`, `# shellcheck disable`,
  `tflint-ignore`, `squawk-ignore`, `stylelint-disable`, `hadolint ignore`, `zizmor: ignore`,
  `continue-on-error: true`, `|| true` and `@no_type_check` are reported whether or not the tool
  honoured them. So are unconditional skips (`@skip(`, `pytestmark = pytest.mark.skip`, `xit(`,
  `it.todo(`) and focused tests.
- **A directive a tool needs is not a suppression** (CTO, 2026-12-17). A scan rule can leave out files where
  its directive is necessary (`except_files`: a file-name pattern, or `dir/*` for a directory of that name
  anywhere above the file), and each case has a test beside one that is still reported. Measured on the 40
  estate repositories:
  - `@ts-expect-error` in a test file (`*.test.*`, `*.spec.*`, `*.test-d.*`, under `__tests__/`) asserts
    that a call is a type error, and TypeScript fails it if the error goes away. Everywhere else it is
    `suppression-ts-expect-error`. `@ts-ignore` and `@ts-nocheck` stay findings in every file. Limit: a
    shipped file named like a test (`charge.test.ts`) is exempt; the scan cannot see what imports it.
  - A focused or skipped test is a test call: a literal title, a call left open at the end of a line (or
    after its first argument), or a title followed by a test body (`it.skip(name(), () => …)`), including
    `.concurrent`, `.each` and Playwright's `test.fixme`. `fit({ width })`, `fit(urgentCard)`,
    `fit(bounds, padding)` and a method named `fit` (`model.fit(xs, ys)`) are not focused tests, and
    Playwright's conditional `test.skip(browserName === "webkit", "reason")` (18 in the estate) is not a skip.
    Limits of a one-line text scan: a title is read through one level of parentheses, so
    `it.skip(name(a(b)), fn)`, a generic `t<A, B>(…)`, `` prefix + `a, b` `` and `[a, b].join()` titles, and a
    body that is itself a call (`makeTest()`) are not seen; neither are `describe.todo`, `test.skip.failing`
    or `context.only`. A condition that is always true (`test.skip(1 === 1, "…")`) reads as a condition,
    `fit(x, y => y)` reads as a focused test, `fit(title, fn)` (a name for both title and body) does not, a
    call left open after its first argument (`fit(bounds,` or `test.skip(isMobile,` continued on the next line)
    is reported, and `test.skip()` written in prose inside a comment is reported (2 in the estate).
  - Not changed, because they are suppressions the repository's own tools obey: `# noqa` (ruff without
    `--ignore-noqa`), `# pragma: no cover` on `if __name__ == "__main__":` (coverage can be measured by
    running the module), and Go's `//line` in a file with a generated header (the header is free text: with
    it, `//line` moved an errcheck finding away).
- **Fail closed.** A missing tool, a tool at another version (matched as a whole token, so a
  pre-release is another version, and the version command must succeed; every tool the profile
  names is verified on every run, not only the one a check starts), an unexpected exit status, an empty or misshapen report, an output
  line the check does not recognize, a finding outside the checked directory, or no file to check is
  an error (exit 2), never "no findings".
- **Tools declare what they depend on.** actionlint's ShellCheck integration is pinned and passed
  explicitly; its pyflakes integration is switched off explicitly. golangci-lint gets a fresh cache
  for every run, because its cache can return findings from another directory. It is started with
  `--allow-parallel-runners`, so two runs on one machine do not fail each other.
- **The lock records what is enforced.** Rule identity, severity and options where the tool can
  report them (ESLint, Ruff, golangci-lint and Stylelint); every field of `profile.json`; the parsed
  content of each structured configuration file; the content hash of every file of the profile;
  and, for the profiles that use the shared Node toolchain, the hashes of `package.json` and
  `package-lock.json`. Shell, SQL, workflow, container, OpenTofu and JSON/YAML tools have no rule
  list to report, so those locks hold configuration and invocations only.
- **`classify` says which way each difference points.** A removed rule is a weakening even if
  another appears beside it. In a parsed configuration, an entry added to a list that switches
  rules on (`select`, `enable`) is a strengthening; an entry added under a key that switches
  checking off (`ignore`, `per-file-ignores`, `exclude`, an ignore file) is a weakening. A tool or
  dependency version change is recorded and allowed; any rule it drops is still a weakening. A
  changed value, a changed invocation or tool command, or a change to a configuration file the lock
  cannot parse (`*.mjs`) needs review. A weakening or a review item is refused unless the profile's
  major version rises. The comparison applies from the first lock that is merged.
- **Material rules are proven.** Each has a fixture that must fail with that rule. Switch the rule
  off and `lock` refuses for tools that report their rules; for the others the self-test fails
  (`lock --write` still writes a lock in that case, and qualification rejects it). Drop the rule
  and its fixture together and `classify` reports both.
- **Maintainability ceilings, not targets.** Cyclomatic complexity 20, parameters 8, nesting 5 and 60
  statements per function (Python and TypeScript); in Go, cyclomatic 20, cognitive 30, nested-`if` complexity 8
  and 60 statements per function. Python nesting is checked by the profile itself (`gecq:nesting-depth`):
  ruff has it only as a preview rule (PLR1702), and preview also changes stable rules (it stops `BLE001`
  firing on a handler that logs `exc_info`), so preview stays off. Every block deeper than 5 is its own
  finding, so a new deep block is new even in a function that already has one. It counts as PLR1702 does
  (an `elif` adds no level; blocks around a nested `def` count inside it; a class body adds none) except
  that `match` adds a level and blocks at module or class level are judged on their own, both stricter.
  TypeScript reports
  unreachable code (`--allowUnreachableCode false`), and every TypeScript file the type check does not
  reach (`gecq:not-type-checked`, below). The TypeScript ceilings do not apply to `.astro` files. The level at
  which review should ask questions is recorded under `thresholds` and is not a failure.

## Findings and the ratchet

`collect` runs every profile the tree needs (derived from the files, not chosen by the repository)
and gives each finding a fingerprint: its rule, its file, the flagged text and the chain of blocks
that enclose it (class, function). Line numbers and neighbouring statements are not part of it.

`ratchet` compares fingerprints with a remediation inventory. A finding in neither the inventory nor
a live exception is new and fails, whatever the totals are. An inventory entry whose finding is no
longer found also fails (CTO, 2026-12-17): `stale` in the verdict names each one, and the message reads
"remove N resolved inventory entries". Left in place, the entry would let the same finding come back as
known debt, so the change that fixes a finding also removes its entry, and the inventory only shrinks.
`ratchet --write` writes the inventory back without those entries (it never adds one) and gives the
verdict for the shrunk inventory.

The verdict, printed as JSON (exit 1 when `result` is `FAIL`):

| Field | Type | Meaning |
| --- | --- | --- |
| `result` | string | `PASS`, `PASS WITH EXCEPTIONS` or `FAIL` |
| `new` | list of findings | not covered by the inventory or a live exception; each fails |
| `resolved` | list of fingerprints | inventory entries no longer found; each fails |
| `stale` | list of `{fingerprint, rule, path}` | the same entries, with where they were |
| `remaining` | integer | inventory entries still found |
| `excepted` | integer | findings a live exception lets through |
| `exceptions_used` | list | the exceptions that did |
| `expired_exceptions_in_use` | list of ids | exceptions past their date that a finding still needs |
| `inventory_written` | string, with `--write` only | the inventory file written |

Some findings say a tool did not analyse a file, or stopped part way through it: a parse error, a
package that does not type-check, a shell ShellCheck does not support. Each profile lists them in
`not_analysed`, as a rule (`eslint:fatal`, `golangci-lint:typecheck`, `hadolint:DL1000`,
`squawk:syntax-error`, `prettier:SyntaxError`, `stylelint:CssSyntaxError`) or as a rule pattern with a message pattern
(`actionlint:syntax-check` when it "could not parse as YAML", which zizmor and Prettier can let through
for a file such as one with a `%YAML 1.2` directive). ShellCheck,
whether run directly, by hadolint on a `RUN` script, or by actionlint on a `run:` step, says it stopped
only in its wording ("Parsing stopped here", "Fix any mentioned problems and try again", "Fix to allow
more checks", "ShellCheck only supports … scripts. Sorry!"), and its stop codes (SC1070, SC1071, SC1072, SC1073,
SC1089) were found by breaking scripts in 55 ways: every run that stopped carried one of them, and no run
that went on did. SC1008 (an unrecognised shebang) says "ShellCheck only supports" too, but ShellCheck goes
on to analyse the script, so the pattern does not match it. A parse error inside a backtick expansion
carries the stop wording while the rest of the script is analysed; it is still counted as not analysed,
since that expansion was not. The self-test requires a fail fixture that produces each entry.

Such a finding is a gap to fix, never debt to carry. `inventory` refuses to write an inventory holding
one. The ratchet counts one as new whatever an inventory entry or exception says, and never reports an
exception as used for it, and an inventory entry naming one is still found, not resolved; it refuses an inventory that lists a rule-only entry (an inventory keeps no
message, so the message patterns are enforced on the findings themselves). Declaring an entry is a
strengthening; removing one is a weakening. The python and opentofu profiles stop the run (exit 2)
when their formatter cannot parse a file, so nothing of theirs reaches an inventory. Styles once relied
on the same, but Prettier strips front matter (`---` … `---`) that Stylelint cannot parse, so
`stylelint:CssSyntaxError` is declared.

Coverage findings are gaps too, and are never historical debt (GECQ-001, glencoe-tech/.github#60):
`gecq:not-type-checked`, `go:file-not-linted`, `gecq:tofu-file-not-linted` and `gecq:path-not-checked`
name a file no check read. The typescript, go and opentofu profiles declare theirs in `coverage_gaps`, and
`gecq:path-not-checked`, which qp reports for every profile, is always one. `inventory` refuses them, an
inventory entry never covers one, and each is new in the ratchet. Unlike a not-analysed finding, a
coverage gap can come from a tool's limit the repository cannot change: Go leaves a file behind a build
tag (`//go:build integration`) or for another platform out of its build, tflint never reads `.tofu`, and a
submodule is checked in its own repository. So a dated, approved exception may name a coverage gap; the
run then reports `PASS WITH EXCEPTIONS` with who approved it, never `PASS`. Where the configuration is the
cause (a file outside every tsconfig, a module the go profile cannot see), fix the configuration. A
coverage-gap entry may name `gecq` as well as a tool of the profile; declaring one is a strengthening,
removing one a weakening.

An exception names one finding by fingerprint and must give `id`, `reason`, `owner`, `approved_by`
and `expires` (a date at most 366 days ahead); anything less is an error. A run that passes only
because of an exception reports `PASS WITH EXCEPTIONS` and lists who approved what: an override is
attributable and is never reported as a clean pass.

Limits: renaming a file or the enclosing function makes its findings new; replacing a statement
with an identical one in the same block, or moving it between two blocks with identical headers in
the same function (two `if flag:` blocks), cannot be seen; a finding whose file cannot be read is an
error. The false-new rate on real repositories has not been measured.

This is a prototype. It is not wired to any merge control: today it reports, it prevents nothing.

## Qualification

Two kinds of run, and only one of them qualifies a release.

| Run | Command | Tools | Result |
|---|---|---|---|
| Development | `python3 -I -m unittest discover -s quality-profiles/tests` | none needed (Git) | 86 tests run, 16 are skipped and say so. **Not a qualification** |
| **Release qualification** | `quality-profiles/toolchain/qualify.sh > qualification.json` | every tool, in the pinned image | `QUALIFIED` only if every tool is present at its pin, the installed Node packages are the locked ones, every profile passes its self-test and all 102 tests run with none skipped, none marked as an expected failure and none failing |

`toolchain/Dockerfile` builds the image: each binary by exact URL and SHA-256 for linux/arm64 and
linux/amd64 (`toolchain/assets.txt`), the Python tools by version and wheel hash
(`toolchain/requirements.txt`), the Node toolchain from the committed lockfile. The qualification
container has no network and the checkout is mounted read-only. The record carries the commit,
the image id, the hash of `qp.py` and one hash over every profile file, so it says what it
qualified. Operating-system packages in the image (`git` among them) come from the base image's
distribution at build time and are not pinned individually.

```sh
docker build -f quality-profiles/toolchain/Dockerfile -t gecq-qp-toolchain quality-profiles
quality-profiles/toolchain/qualify.sh > qualification.json     # exit 0 only when QUALIFIED
quality-profiles/toolchain/qualify.sh selftest                 # any other qp.py command
```

`.github/workflows/quality-profiles-check.yml` runs the release qualification on every pull request
to `main` and every push to it, in the image built from the change's own Dockerfile for the runner's
architecture. A Renovate update to a tool, a fixture or the Node pins therefore fails there when it
leaves a lock stale or a fixture that no longer fails. The workflow has no `paths:` filter, so the
check always reports: a pull request that changes nothing under `quality-profiles/` (or the workflow
itself) succeeds in seconds with a notice saying it was skipped and why; the profiles do not read
anything outside `quality-profiles/`. It runs on a standard GitHub-hosted runner, which costs nothing
in this public repository; the estate's self-hosted runner group does not admit public repositories.

## Use

```sh
python3 -I quality-profiles/qp.py census    path/to/repo              # which profiles the tree needs
python3 -I quality-profiles/qp.py census    --unchecked path/to/repo  # code no profile checks; exit 1 if any
python3 -I quality-profiles/qp.py run       python path/to/repo       # findings as JSON; exit 1 if any, 2 on error
python3 -I quality-profiles/qp.py lock      python --check            # is the committed lock current?
python3 -I quality-profiles/qp.py classify  old.lock.json new.lock.json
python3 -I quality-profiles/qp.py inventory path/to/repo -o inventory.json
python3 -I quality-profiles/qp.py ratchet   path/to/repo --inventory inventory.json [--exceptions exceptions.json] [--write]
python3 -I quality-profiles/qp.py run       go path/to/repo --build-tags integration --build-tags e2e,linux
```

**Census.** `census DIR` prints the profiles a tree needs. A tree no profile applies to prints `[]` and
exits 2: a census over nothing is not a pass. `census --unchecked DIR` lists, as `{"path", "kind"}`, every
file no profile's `applies` claims that is code, and every path Git lists that nothing can check (a
submodule, a link out of the repository). It exits 1 when it lists any, 0 when none, and 2 when it could
not check: a missing or empty directory, or not exactly one directory. Code is:

- source in a language without a profile (`UNPROFILED_SUFFIXES` in qp.py: Ruby, Rust, Java, C, PHP, MDX,
  notebooks, HCL such as `*.tftest.hcl` (format-checked by `tofu fmt`, not
  linted), templates that render code such as `.erb` and `.mako`, and others);
- a build or start-up file whose content is code (`BUILD.bazel`, `CMakeLists.txt`, `.envrc`, `.bashrc`, a hook
  under `.husky/` or `.githooks/`). A Makefile (`Makefile`, `GNUmakefile`, `*.mk`) is build configuration
  (CTO, 2026-12-17) and is not listed, and neither is Alembic's `script.py.mako` beside its `env.py`: the
  migrations it writes are Python, which the python profile checks. Any other `.mako` file is listed;
- a template, by what it renders: `run.py.j2` is code, `cloud-init.yaml.tftpl` is configuration;
- a file whose first line, after any byte-order mark and blank lines, is `#!` (a script without a suffix,
  such as `bin/deploy`);
- a file a profile would claim but for the case of its suffix (`deploy.SH`), listed under that profile;
- HTML and SVG only for the code in them, read whole: a non-empty inline `<script>` a browser runs as
  JavaScript (no type, or a JavaScript type such as `module` or `text/babel`; not JSON data, not a shader),
  an event-handler attribute (`onclick=`, Alpine `x-on:` and `@click`, htmx `hx-on`), or a `javascript:`
  URL. Markup alone is not code. It errs towards listing: any `on…=` attribute counts, and so does a
  script inside an HTML comment.

Data, documents, images, fonts, plain configuration and templates that render configuration (`.jinja`,
`.tftpl`) are not listed; a template is judged by the name it renders, so `Rakefile.j2` is Ruby and a
`page.html.j2` holding a script is listed. Reading a file costs linear time whatever it holds: a tag's
attributes are read only up to the next `<` or `>`, a script body only up to `</script>` or the end, and no
two quantifiers can match the same characters in a row (a test times 19 ways a match can start against 13
fillers, 400 KB each). Limits: a text scan cannot see
JavaScript built at run time, such as `setAttribute("onclick", …)`, and it errs towards listing (`one=`,
a `javascript:` inside a `data-` attribute, a `<script src>` that also has a body), while a `<` or `>` in
an attribute value hides a handler, `javascript:` URL or meta refresh after it
(`<li v-if="i < max" @click="pick(i)">`): the price of linear time; a suffix missing from the list is not seen; a profile claims a file
by pattern, so `Dockerfile.*` also claims `Dockerfile.d/run.rb`; and a claimed file the profile's tools then
skip is not listed here (composite `action.yml` files get only Prettier; ruff's default excludes skip
`dist/` and `venv/`). Measured on the 40 estate repositories on 2026-12-17: 16 list something (SQL 99, Make
5, HTML with inline code 6, MDX 6, HCL 6, Mako 2, jq 1, two `#!` scripts without a suffix). The two scripts are test
stubs that must be named `aws`; the shell profile claims scripts by their `#!` line in its 1.0.0 release.

**Go build tags.** Go code behind a build constraint (`//go:build integration`) is not in the default
build, so it is reported as `go:file-not-linted` until it is linted. Each `--build-tags <set>` (tags
joined by commas; repeatable; `run`, `inventory`, `ratchet`) adds one run of the linter and of
`go list` under that set, besides the default build, which always runs. A lint finding from any run is
reported once. A file is reported as not linted only when no run loads it, so two sets that exclude
each other (`//go:build special` and `//go:build !special`) are both checked. `unused` judges the whole
build, so its finding stands only when every run that loads the file reports it: a helper that only
tagged code calls is used, not dead. A set is only letters,
digits, `_` and `.` joined by commas; anything else is refused before a tool runs, so a value cannot
become another flag. `--build-tags` with no profile that builds with tags (no Go in the tree) is an
error. A caller must take the sets from the default branch, so that a pull request cannot change which
code its own check sees (dropping a set only turns its files into coverage gaps, which fail). Identical
findings on one line are kept as many times as one run reports them. A set that breaks the build is
reported as `golangci-lint:typecheck` (not analysed, so it fails), and while it stands the linter's other
findings in that package, `unused` among them, are not seen. A set that names an operating system
(`windows`, `darwin`, `freebsd`, `netbsd`, `openbsd`, `android` or `linux`: the ones Go builds for on amd64 and
arm64 alike) builds for that system (`GOOS`) instead of passing it to `-tags`, which cannot turn `unix` off: a
`//go:build !unix` file is linted under `--build-tags windows`, a `unix && !linux` one under `darwin`. A set
naming two systems is refused. Such a build is a cross build, so cgo is off and a cgo file for that system
stays a gap. Before 4.0.0 a system's name was only added to `-tags` on top of linux: a set such as
`e2e,windows` now builds for windows alone, so `linux && e2e` files need a set of their own (`e2e`).
Architecture suffixes and constraints (`x_amd64.go`) are not covered (see Known limits).

**Go modules.** `./...` stops at a nested `go.mod`, so the lint and coverage checks run once per module,
from its directory, over the files it holds and no deeper module does, with findings named from the
repository root. The root always runs (a file in no module is its coverage finding). A module a build
loads nothing from (a `tools` module of `//go:build tools` files) has no findings from that build, and its
files stay gaps until a set loads them (golangci-lint's "no go files to analyze" is believed only when the
same build's `go list` loads none of them). A root `go.work`'s `./...` does not reach a nested module either:
one the workspace uses runs inside it, any other on its own `go.mod` (`GOWORK=off`). Each module's
dependencies must be present, as for the root.

## Known limits

- **Real repositories need their own dependencies installed first** (for Python, into the environment given as
  `--target-python`). The TypeScript, Python (mypy) and Go
  profiles resolve imports against the target's installed dependencies; the qualification image holds
  none and has no network, so the caller installs them from the repository's lockfile (as its CI does)
  before running a profile. With that, the typescript, styles, config-files and github-actions profiles
  were run on glencoe-tech/frontrow (a pnpm monorepo) and glencoe-tech/glencoe-website-template on
  2026-12-14: baselines of 131 and 25 findings, each repository passing `ratchet` against its own baseline,
  and injected violations (a type error in a package, an unused import, a nesting breach) failing it.
- **A workflow zizmor's schema rejects stops the github-actions run (1.0.0, glencoe-tech/.github#54).** Before
  1.0.0, zizmor dropped such a workflow (for example one with a job-level `concurrency: 1`) with only a warning
  when another workflow was valid, so that file got no security finding at all. zizmor now runs with
  `--strict-collection`: the run fails with "could not check" (exit 2) until the workflow is fixed. It is
  never carried as debt.
- A file passed to ESLint or Prettier that their central ignore list covers (`node_modules`, `.next`,
  `.open-next`, `.wrangler`, lock files) is not checked even when it is tracked. A repository that
  tracks a `.next`-style build directory gets no finding for it and no report that it was left out.
- **Go, as the reviewer found on real repositories:**
  - Third-party imports need the modules present. With none downloaded and no network, the linter
    reports type-check errors for every importing package instead of its real findings.
  - `go list` uses the architecture of the machine it runs on, so a file with a `GOARCH` suffix or
    constraint for another one (`x_amd64.go` on arm64) is reported as not linted. That is accurate; it is
    a coverage gap that only a dated exception can let through. Another operating system is covered by a
    set naming it (Go build tags, above).
  - A `/*line file:N*/` or `//line` directive makes the linter report a finding at the file and line
    the directive names, so a finding can be attributed to another file in the repository. A finding
    attributed outside the repository is an error.
- File names the census does not know select no profile: only the names listed in each profile's
  `applies` are covered (for containers: `Dockerfile`, `dockerfile`, `Containerfile`, their `.suffix`
  and `-suffix` forms, `*.Dockerfile`, `*.dockerfile`, `*.Containerfile`, `*.containerfile`; for
  OpenTofu: `*.tf`, `*.tofu`, `*.tf.json`). A `*.tf.json` file is linted but not format-checked, and
  `*.tfvars` files are not selected.
- `ratchet` cannot see an inventory it is not given: a caller that ratchets against an older inventory
  than the one the change commits (the base branch's, say) admits a finding the change's own inventory
  has removed. The gate ratchets against the inventory in the change itself.

- `tsc` checks the root `tsconfig.json` project, or, when there is none, every tracked `tsconfig.json`
  (outside `node_modules`) whose directory holds a TypeScript file: a monorepo's packages, each run from
  its own directory, with findings named from the repository root. A file none of those projects
  checks is `gecq:not-type-checked`: outside every package, excluded, reachable only from a tsconfig in a
  directory with no TypeScript of its own, or a declaration file (`.d.ts`) under `skipLibCheck`. A
  declaration file of comments only, such as Vite's `/// <reference types="vite/client" />`, declares nothing
  to check and counts as checked; a file it references is judged on its own, and one declaration makes it a
  finding. Under `skipLibCheck` tsc does not report a reference it cannot resolve. Such a file can still change
  what is compiled (`types` and `lib` bring in outside declarations, `no-default-lib` drops the default library),
  as any tsconfig can; the repository's own code is checked against the result. A
  solution-style tsconfig (`"files": []`, no `include`, with `references`) checks nothing itself and
  `tsc -p` does not follow its references, so qp checks the projects it references instead, recursively
  (Vite's `tsconfig.app.json` and `tsconfig.node.json`, or a monorepo's packages), each with `-p <file>`.
  A reference that is missing or outside the repository leaves its files reported.
  Narrowing a tsconfig or setting `skipLibCheck` therefore adds `gecq:not-type-checked` findings, which
  the ratchet refuses as new. Linting is separate from this: ESLint types every file a tsconfig it finds
  includes (a solution-style root's references and a package's own tsconfig count), so a file `tsc` does
  not check still gets the type-aware rules. Only a file ESLint cannot type ("not found by the project
  service") is linted a second time, with every rule that needs no type information; the runner passes
  that list in a file (`GECQ_UNTYPED_FILE`), which a repository cannot set. The strict options are forced
  from the command line, `strictBuiltinIteratorReturn`, `noCheck` and `skipDefaultLibCheck` included; a
  tsconfig cannot turn them off. A tool that cannot be started is an error exit (2). `@ts-nocheck`, `@ts-ignore` and `@ts-expect-error` are findings in any
  letter case.
- Type-aware ESLint reads the repository's `tsconfig.json`; in a non-strict project several
  type-aware rules report that strict null checks are off.
- Astro files are linted but not formatted (no Prettier plugin is installed for them).
- Container base images pinned by digest: hadolint has no rule for it.
- The linux/arm64 image is qualified. The linux/amd64 image builds, but qualifying it needs a native
  x86_64 host: under emulation the Go toolchain crashes and the memory allocator in ruff prints a
  warning into its output, so go and python fail. `.github/workflows/quality-profiles-check.yml` qualifies
  it natively on every pull request that changes the profiles, and `quality-profiles-qualify.yml`
  (dispatch only) produces the release record on a GitHub-hosted runner; the run is the record.
- sql-sqlite models `wrangler d1 migrations apply` on a new database. It does not model a binding's
  `migrations_pattern` (refused), the file system order of wrangler releases before 2026-03-31, or D1's
  authorizer for a trigger or view name (`isAllowedTrigger`, which always allows today). Migrations applied to a database that
  already holds data can fail on that data (a `NOT NULL` column, a unique index); that is not checked. Statements
  are split as SQLite 3.40.1's `sqlite3_complete` splits them; SQLite 3.56.0 also counts parentheses, which moves
  where a broken statement is reported, never whether it fails.

## Changing a profile

1. Change the configuration or `profile.json`.
2. In the image, `qp.py lock <profile> --write`; read the lock's diff.
3. `qp.py classify` the old lock against the new. A refusal means a major version and the CTO's
   approval.
4. Add or update fixtures so every material rule still has one that fails with it.
5. `toolchain/qualify.sh` reports `QUALIFIED`, and the pull request's `quality-profiles check` passes.
