# Copilot and Claude Instructions for PixlStash

## Working in the checkout

Several agent sessions can share one clone. They cannot see each other. Before
you change anything, run `git status && git branch --show-current`. If the tree
has changes you did not make, or the branch is another session's work, say so
and stop.

Start each piece of work on its own branch, with the base set explicitly.
Feature work starts from `develop`. Bugfixes start from `main` (see the PR base
rules).

```
git fetch origin && git checkout -b <branch> origin/<base>
```

**Do not create a worktree on your own.** If you really need one, for example
for a long bisect, ask the person first.

**The hub and the vault live outside the repo**, in the platformdirs user data
dir. Every checkout uses the same library. Do not change that to per-checkout
data.

Commit and push from the checkout you are in, then open the PR. When it merges,
run `git checkout <base> && git pull`. Stage files by name. Never use
`git add -A`, and never stage a file you did not write in this session.

Sessions that only read code or answer questions can stay where they are.

### Say where the work can be tested

A session that changes behaviour ends by giving the checkout, the branch and the
commands:

```
Test at: <checkout>   (branch <branch>, based on <base>)
  backend:  cd <checkout> && python -m pixlstash.app
  frontend: cd <checkout>/frontend && npm run dev
```

If the work is already merged, say so and tell the person to pull.

### Say what to test, in the session, never in the PR

Only the session that wrote a change knows where it shows up and what it should
look like. So tell the person how to test it, in the session.

**Never put a test plan in a PR body, a commit message or a PR comment.** A PR
is public and permanent. It must not contain a path under `$HOME`, a listing of
the owner's library, or their disk usage. General engineering numbers are fine,
such as "0.01 s to read the index" or "a 339 MB tagger".

The handoff has five parts:

1. **Where:** the test-at block, plus any step needed first, such as "restart
   the backend".
2. **What to look at:** numbered steps that name a screen or control, such as
   "Model folders dialog, toolbar folder icon".
3. **The expected values:** the row count, the size, "no size at all rather
   than `0 B`". Nobody can check a number you did not give.
4. **What "wrong" looks like** for each check, such as "wrong if a locked row
   offers scan or forget".
5. **What you could not test yourself:** cold-boot cost, how a long list feels,
   anything that needs hardware or judgement.

Put the riskiest check first. If a check could destroy data, say to stop rather
than finish the action. If a test suite already proves something, say so in one
line and spend the person's time elsewhere.

## Patch Reliability Policy

- **Read before you edit.** Read at least 50 lines on each side of the change.
  Read more if the right place is still unclear.
- **Don't judge what you haven't read.** Open a file before you make claims
  about it, or say which part you did not read.
- **Reject edits that do not fit.** Look for a method outside its class, code
  above the imports, or a missing blank line between top-level definitions.
- **Class member order:** imports, class definition, Google-style docstring,
  class variables, `__init__`, properties, public methods, private methods.

## Project Architecture

Use the architecture documents that match the task:

1. Frontend tasks: `/docs/frontend_architecture.md`.
2. Backend tasks: `/docs/backend_architecture.md`.
3. Full-stack tasks: both, plus the parts of `/docs/integration_architecture.md`
   that cover the contract you change (§2 API surface, §8 event contract, and
   the feature section).
4. Any task that adds or changes UI: **the design manual in `/docs/design/` is
   required.** Read `/docs/design/visual-language.md`. Use the tokens in
   `/docs/design/design-tokens.css` and the color themes in
   `frontend/src/main.js`. Never use a hardcoded hex color, off-grid spacing, a
   custom radius, a raw `rgba(0,0,0,…)` shadow, or a font size outside the type
   ramp. A new value is a design decision for the owner: ask, do not invent
   one. A change to a flow, a state or what a control does also gets the
   usability check in "Reviewing by area".

   **Read the design system before you build a screen.** It is a Claude Design
   project, <https://claude.ai/design/p/ac544c9e-b278-4439-be75-e442fca29d41>,
   readable with the `DesignSync` tool. `ui_kits/app/` has specs for the app's
   screens. Full details are in `docs/frontend_architecture.md` §7.

**Read these documents by section, not from start to end.** They are large.
Read the Table of Contents, then only the sections for the code you change.
`grep -n '^## ' docs/backend_architecture.md` lists the sections, and
`sed -n 'START,ENDp'` reads one.

**File new material by topic, not by release.** Add it to the section for its
subsystem. Do not add a heading like `## N. <feature> (vX.Y Phase Z)`. A new
subsystem gets a section named for the subsystem, listed in the Table of
Contents. `tests/test_architecture_guardrails.py::test_architecture_docs_are_filed_by_topic`
fails on a release-named section or an out-of-date Table of Contents.

How to classify a task:
- UI, components, state, routing, client-side logic: frontend. Apply the design
  manual.
- APIs, storage, indexing, ML pipelines, server-side logic: backend.
- Both: full-stack.

When you change the architecture or an integration pattern, update the matching
document in the same change.

## Reviewing by area

Review a change in every area it touches, not only the one it was written
for. Use the area's architecture document. Each area below says what to check.

| Area | Check |
|---|---|
| Backend: Python, FastAPI, SQLModel/SQLAlchemy, Alembic, async, data models, observability | Errors are logged with context and never swallowed. Migrations stay additive (see "Alembic migrations"). Async code does not block. A new query does not scale with the library size. The data model matches `docs/backend_architecture.md`. |
| Frontend: Vue 3, JS, HTML, CSS, state, routing, browser/CORS/CSP, rendering | State has one owner. Watchers and listeners are cleaned up. A long list does not render everything. Nothing breaks the CSP. The code matches `docs/frontend_architecture.md`. |
| Visual language: tokens, type, color, spacing, icons | Only values from the design manual. No hex color, off-grid spacing, custom radius, raw shadow or font size outside the ramp. A new value goes to the owner. |
| Usability: flows, hierarchy, discoverability, accessibility, keyboard use | What each control does is clear from its label. Every action works from the keyboard and has a focus style. Empty, loading and error states are handled. Nothing destructive happens without a way back. |
| ML: training, evaluation, embeddings, captioning, quality scoring | A failed metric is `-1.0`, not missing. Batches group images by size. Bounding boxes are clamped. A change to a model or its inputs resets the stored results (see "Alembic migrations"). |
| ComfyUI: graphs, nodes, models, generation pipelines | Models are looked up on the model shelf. The graph still loads in ComfyUI. A missing node or model gives a clear error. |
| CI/CD: GitHub Actions, release automation, the `pixlstash-metrics` collector | Permissions are the least the job needs. Actions are pinned to a commit. No `${{ }}` inside `run:` in a privileged workflow. No PR code runs with secrets. The cost in runner minutes is worth it. |
| Security: auth, secrets, dependencies, exposure, hardening | Follow "Security & authorization review process". Look for a way round the check, not only at the happy path. |

### Safety review comes after the work, not beside it

Anything that touches auth, secrets, external exposure, dependencies, deploys
or CI gets a security review before merge or push. Run `/security-review`, or
have a separate reviewer who did not write the change try to break it.

### Splitting one task across several agents

- Split by area. Run independent parts at the same time, in one message. Run
  dependent parts in order.
- **Full-stack feature:** split at the API. Backend and frontend work in
  parallel. Then check the contract against `docs/integration_architecture.md`.
- Give each agent a short, clear brief. Do not let two agents edit the same
  file.
- **Brief the rule that must hold, not just the ticket.** "Make the listing
  agree with what pip reads" fixes the whole problem. "Fix item 8" fixes item 8.

## Never query the live library with sqlite3

**Answer questions about what is in the owner's library through the `pixlstash`
MCP server. Never open `vault.db` or `hub.db`.** The file gives wrong answers:
some values are computed per request, the schema changes with migrations, and
the file is live while the server runs.

If the MCP server is not connected, say so and stop. Do not read the file
instead. Reading the schema or a migration as source code is fine.

## PixlStash is the authority on models

**PixlStash's model shelf says which models exist and where they are.** This
holds for the app's own code and for you.

- **In code:** look a model up on the shelf (`fetch_model_by_hash`,
  `fetch_locations`). Do not guess a path, search folders, or keep a second
  list.
- **When you answer a question or debug:** ask PixlStash. Never search the disk
  for model files, and never tell the owner a model is missing because a file
  search did not find it.
- **If a file the shelf records cannot be opened,** say where the shelf has it
  and that it could not be opened there. Do not say the model does not exist.

## Imports

- Put imports at the top of the file. A local import is only fine to break a
  circular import, to keep a rarely used heavy module out of start-up, or when
  the import is clearly optional.
- Never import common libraries locally (torch, numpy, PIL, cv2 and so on).

## Exception handling

- Log every exception with useful context: values, file paths, the operation.
- No silent failures. Handle the exception, or log it with enough detail to
  understand the impact.
- Never use a bare `pass` to ignore an exception. Log a warning or error that
  says why it is ignored and what that means.

## Task System

- `TaskRunner` runs background work, such as quality scoring, without blocking
  the server.
- `WorkPlanner` (`pixlstash/work_planner.py`) finds the work. Its
  `work_finders()` returns the finders: `Missing*Finder` and `*Finder`
  subclasses of `BaseTaskFinder` in `pixlstash/tasks/`.
- Found work becomes a Task for a batch of images on the TaskRunner's queue.
- The TaskRunner runs each task, reports progress and handles the result.

## Fixing bugs

- **Find the root cause.** Read the stack trace. Reproduce, isolate, fix at the
  place every caller goes through, then prove it with a test or a log.
- **Fix every case, not only the reported one.** Grep for all the similar call
  sites and state the count before you edit.
- **Show every new assertion failing.** Break the code it guards, watch the test
  go red, then restore the code.
- **No fallbacks unless they are approved in the conversation.** An approved
  fallback must not hide the cause, and it must log it.
- If you cannot find the root cause, write down what you found and tried, and
  ask. Do not ship a guess.

## Alembic migrations

- Give each migration a descriptive name. Use one new migration per schema
  change:
  - **On a feature branch** you may amend or squash migrations while the schema
    still changes.
  - **On `main`** never edit a migration. It may already have run somewhere. Add
    a new one.
- Keep migrations in strictly increasing order.
- **Keep older builds working.** An older build opens a newer library as long
  as it knows the library's floor (`SCHEMA_FLOOR` in
  `pixlstash/schema_compat.py`). So a migration stays additive: a new column is
  nullable or has a server default, and a new foreign key cascades or sets
  null. Nothing an older build reads is dropped, renamed or given a new
  meaning. A migration that must break this raises `SCHEMA_FLOOR` to its own
  revision. See `docs/backend_architecture.md` §12.4.
- Add `__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]`
  after the `depends_on` line. The template
  (`pixlstash/migrations/script.py.mako`) already has it.
- To make the app recompute data (tags, embeddings, scores), set the column to
  `NULL` in the migration. The `Missing*Finder` classes pick up `NULL` rows on
  the next run. Migrations hold only schema changes and these resets.
- **Every `op.add_column` must check first.** The baseline migration creates
  tables with all current columns, so a blind `ADD COLUMN` fails on a fresh
  database:
  ```python
  bind = op.get_bind()
  inspector = sa.inspect(bind)
  existing_cols = {col["name"] for col in inspector.get_columns("<table>")}
  if "<column>" not in existing_cols:
      op.add_column("<table>", sa.Column(...))
  ```

## Developer Workflows

- **Install dependencies:** `pip install -e .`
- **Run server:** `python -m pixlstash.app`
- **Run tests:** `python -m pytest -s -vvv --fast-captions`
- **Check formatting:** `ruff check pixlstash tests scripts && ruff format --check pixlstash tests scripts`
- **Build frontend:** `npm run build` (in `frontend/`)
- **Dev frontend:** `npm run dev` (in `frontend/`)

**Do not pass `--force-cpu` locally.** CI uses it because its runners have no
GPU. Your machine has one.

**Do not run the whole suite in one local process.** CI splits it eight ways
(`--ci-shard N/8`). Run the test files your change touches and let CI run the
rest.

## Pull request title and description

Every PR title and description follows the rules in `.github/pull-requests.md`:

@pull-requests.md

## Issue title and description

Every issue title and description follows the rules in `.github/issues.md`:

@issues.md

## Never open a PR onto another PR

**A PR's base must be a long-lived branch: `develop`, `main` or a release
branch. Never another PR's branch.** A PR merged into another PR's branch can
show as merged while its work never reaches the product.

You can still build on unmerged work:

1. **Push onto that PR's branch** when the work belongs to that PR, such as a
   review fix.
2. **Branch off that PR, but target `develop`** when the work is its own step.
   The shared commits drop out of the diff once the first PR merges.

**After a merge, check the content, not the badge.** Run
`git merge-base --is-ancestor <head-at-merge> origin/develop`, or grep
`origin/develop` for a symbol the PR added.

## Fixing a CI failure: update the existing PR, do not open another

One full CI run costs about 200 runner-minutes, and every push to a PR runs it
again.

1. **Fix a CI failure on the PR's own branch**, whatever caused it.
2. **Run `gh pr list --state open` before you open a PR.** Another session may
   already be fixing the same thing.
3. **Put related fixes in one PR.**
4. **Close a PR as soon as another replaces it.**
5. **Prefer one PR per step, with clean commits.** Split into several PRs only
   when each can merge on its own.

When you run several agents at once, you are responsible for the total number
of PRs they open.

## Answering a review: reply and resolve, don't just push a fix

Answering a review comment takes three steps: push the fix, reply on the
thread, and resolve the thread.

- **Reply on each thread** with the commit and what changed:
  `gh api repos/OWNER/REPO/pulls/N/comments/<comment_id>/replies -f body=...`
- **Then resolve it** with GraphQL:
  `gh api graphql -f query='mutation { resolveReviewThread(input: {threadId: "<id>"}) { thread { isResolved } } }'`
  Get thread ids from `pullRequest(number: N) { reviewThreads(first: 20) { nodes { id isResolved path comments(first: 1) { nodes { databaseId body } } } } }`.
- **Never resolve a thread without a reply,** and never resolve one you did not
  act on.
- **If you disagree, reply and say why.** Leave the thread open for a person.
- **Check the reviewer's explanation before you build on it.** The problem they
  saw is usually real. The cause they give may be wrong.
- **Collapsed "suppressed comments" have no thread.** Answer them in a top-level
  PR comment. Copilot hides them in a `<details>` block.

**Check the fix is on the remote branch** before you call a review answered:
`git grep -q '<symbol>' origin/<branch>`.

## New test files must be gated in CI

Every file under `tests/` must be in one of two places:

- the `backend` job's file list in `.github/workflows/ci.yml`, in alphabetical
  order (preferred), or
- `DEFERRED_FROM_GATE` in `tests/test_ci_shards.py`, with a reason.

`tests/test_ci_shards.py::test_every_test_file_is_classified` fails on any file
in neither place.

**Do not try to put a test in a particular shard.** Tests are split per test,
not per file, and balanced by the timings in `tests/ci_test_durations.json`.
`test_recorded_durations_actually_balance_the_gate` fails if shards drift too
far apart. A new file without timings is fine until timed files drop below 90%
of the gated files.

To refresh the timings, run the `.github/workflows/record-test-durations.yml`
workflow. It reads a green `backend` run.

If the 90% check fails on your own branch, that workflow cannot help, because
your run is red. Instead:

1. Run the missing files locally with
   `--force-cpu --fast-captions --durations=0 --durations-min=0`. Here
   `--force-cpu` is required, to match the CPU-only runners.
2. Feed the output to `scripts/record_test_durations.py`.
3. The script writes only what you give it. Merge the new entries into the
   existing map (`durations.update(...)`) so you do not drop the other tests.
4. Set `recorded_from` to say the run was local.

## Stand-in values: what is safe to write down

Pushes are scanned for secrets and private information. Merging `develop` into
a branch shows every line from `develop` as new, so an old literal can block
your branch. Use these values:

| You need | Write |
|---|---|
| A private IPv4 in a test | `LAN_IPV4`, `PRIVATE_10_IPV4` or `PRIVATE_172_IPV4` from `tests/network_vectors.py` |
| RFC 1918 itself | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` |
| A private IP in prose | `<lan-ip>`, `<your-server-ip>`, or name the block |
| A documentation example address (never a finding) | `192.0.2.x`, `198.51.100.x`, `203.0.113.x`, `2001:db8::` |
| Loopback, wildcard, CGNAT, a public sentinel | `127.0.0.1`, `0.0.0.0`, `100.64.0.x`, `8.8.8.8` |
| A test password, token or key | a value starting `test-`, `example-`, `dummy-`, `fake-` or `placeholder-`, or `$…` / `os.environ[…]` |
| An email | `me@example.com`, or any name under `.test`, `.invalid` or `.localhost` |
| A home path | `/home/me/`, `/home/you/`, `~/` |

The `test-` style prefix says a value was made up. It does not make a real
secret safe.

Never write any other private IP, a real home path, or any real address. There
is no allowlist and no "not a secret" comment. If the scan flags a line, change
the line.
`tests/test_architecture_guardrails.py::test_no_unsanctioned_private_address_literal`
fails on a new private address under `tests/`, `docs/`, `pixlstash/`,
`frontend/e2e/` or `README.md`.

### The owner's address is published on purpose

**One real email address is in this repository. It is the owner's, and it is
there on purpose.** It appears in plugin `author` fields
(`pixlstash/image_plugins/built-in/*.py`, `pixlstash/tagger_plugins/*.py`),
package authorship (`pyproject.toml`, `electron/package.json`), the contact
address in `SECURITY.md`, `PRIVACY.md` and `CODE_OF_CONDUCT.md`, and the test
`tests/test_security_supported_versions.py`. Do not remove or rewrite it.
Removing it from `SECURITY.md` fails that CI test and deletes the address people
use to report a vulnerability.

If a push scan flags these lines after a merge of `develop`, show that each one
is already on `develop` in a file your branch does not touch
(`git diff origin/develop...HEAD`, `git log -S`). Then say so and let a person
release the push. This applies to these lines only.

## Tests: reuse the environment, don't rebuild it

Building a test `Server` costs about 1.35 s. The test itself often takes a few
milliseconds. Rebuilding the server in every test is what made CI slow.
`--durations` hides this, because work in the test body counts as `call`.

**Before you add a test, look for a test module that already sets up what you
need, and add your test there.** Build a new environment only when you need
state that conflicts with an existing one.

When a file needs its own fixture:

- **Use module scope, not class scope.** CI splits by test, so a class fixture
  is rebuilt in each shard. See `tests/test_authentication.py`, and
  `tests/test_reviews_api.py` and `tests/test_operation_log.py`.
- **Reset everything shared that the module touches.** For example,
  `test_operation_log` also had to clear the Scrapheap.
- **Assert on specific items, not on counts.** State builds up across tests in
  a shared module.
- **Put integrity checks in the autouse fixture,** not in a last "canary" test.
  The canary may run in a different shard.
- **A shared server runs background work.** Its finders can overwrite your
  fixture data. Remove the conflicting finders from the planner for the
  module's lifetime. Keep the planner running, because import refuses without
  it.
- **Stop the schedulers before you wipe tables.** Finders remember claimed
  picture ids until a task completes. A rebuilt vault can hand out the same ids
  again, and the finders then skip the next test's pictures.
- **Order the wipe: parents first, then children.** Do not use
  `PRAGMA defer_foreign_keys` (it does not take effect here) or turn
  `PRAGMA foreign_keys` off and on (a failure leaves it off). Show that
  whatever you pick took effect.
- **Undo what the module changes,** in a `finally`: `connect` listeners,
  patched SQLite limits, monkeypatched globals.
- **When you mutate code to test a test, check you changed the right line.**
  For example, `AUTHZ_GATE_ENFORCING = True` also appears in a docstring.
  Anchor on `^AUTHZ_GATE_ENFORCING = True$`.
- **Check the route exists before you trust a 403.** The READ-token middleware
  runs before routing, so a wrong path also returns 403.

For authz and security tests: create credentials again in the autouse fixture,
put an in-scope positive test next to every negative one, and prove the test
can fail (remove one scope guard in `pixlstash/`, see red, restore).

## Reviews

If asked to review a branch, write the review to
`docs/reviews/NAME_OF_BRANCH.md`.

**`docs/reviews/` is gitignored on purpose.** Reviews stay on the machine that
wrote them. Do not force-add them or change the ignore rule.

- Some older review files are still tracked. To stage an edit to one, use
  `git add -u docs/reviews/<file>`.
- **Nothing in CI may read a file under `docs/reviews/`.** Documents CI checks
  live in `docs/`, such as `docs/authz-coverage-matrix.md`.

### Name the base; never review `@{u}`

Session branches have no upstream, so `git diff @{u}...HEAD` fails. After
`git push -u`, `@{u}` is the branch itself, so the diff is empty and looks
clean. Do not point `@{u}` at the base either: a bare `git push` would then
push to `develop`.

Name the base instead:

```
# a branch
git fetch origin <base> && git diff origin/<base>...HEAD

# a PR, by number
git fetch origin pull/<n>/head:refs/remotes/pr/<n>
git diff origin/<base>...refs/remotes/pr/<n>
```

Use three dots, so commits added to the base later stay out of the review. A
review must say which two commits it compared.

## Security & authorization review process

This is required for any change to authentication, authorization or access
scope (tokens, sharing, per-object access). Past audits missed endpoints
because they were incomplete, not because of missing knowledge.

- **Build a coverage matrix, not a list of findings.** List every endpoint that
  returns or changes resource data, and where its access check is. Empty cells
  are bugs.
- **Assign reviewers by risk type as well as by file,** so read endpoints in
  every module get covered.
- **Test every input of a changed endpoint,** including other branches and
  parameters (`character_id=UNASSIGNED`, `?fields=grid`, stream and list).
- **Get an independent sign-off.** The author of a security fix does not
  certify it. A separate reviewer tries to break it and looks for similar holes.
  Reproduce each finding before merge.
- **Test both directions.** Out-of-scope access is blocked, and in-scope access
  still works.
- **Prefer central, deny-by-default checks.** Flag every new one-off check.

### Endpoint scope enforcement (the central authz gate)

**Authorization is central and deny-by-default. Do not add scope checks inside
route handlers.** The `AuthzGate` dependency (`pixlstash/authz/gate.py`)
enforces every data route from its `AccessPolicy` in `ROUTE_POLICIES`
(`pixlstash/authz/registry.py`), using the helpers in
`pixlstash/authz/membership.py`. A route with no policy is denied with 403 at
runtime. It also fails the startup check and
`tests/test_architecture_guardrails.py::test_all_routes_declare_access_policy`.

- **For a new or changed data endpoint, add its
  `(method, effective_path) → RoutePolicy(...)` entry to `ROUTE_POLICIES`.**
  Choose one: `PICTURE_SCOPED`, `SET_SCOPED`, `CHARACTER_SCOPED` or
  `PROJECT_SCOPED` (with `id_param=` or `body_ids=`), `SCOPED_LIST`,
  `OWNER_ONLY`, `LOCAL_OWNER_ONLY` or `LOOPBACK_OWNER_ONLY` (needs
  `justification=`), `PUBLIC` (needs `justification=`), or `ANY_TOKEN` (returns
  no per-object data). Adding a new level means editing `policy.py` and its
  tests.
- **Do not add** `enforce_picture_scope`, `require_unscoped_owner` or
  `token_scope` checks in handlers. The gate does this already.
- **Four routes keep inline checks:** the by-name set, character and project
  routes (`resolved_inline=True`). They also call `enforce_project_path_scope`
  on the resolved project id, before any membership query, so a 404 cannot
  reveal whether a project exists. Keep both checks until there is a shared
  name-to-id resolver. See `docs/backend_architecture.md` §16.1 and §16.6.
- **The rules above still apply.** `docs/authz-coverage-matrix.md` must list
  every endpoint (`test_coverage_matrix_document_matches_the_registry` checks
  it). Any authz change needs tests in both directions. Any
  change to the gate, the registry's scopes or the membership helpers needs an
  independent sign-off. See `docs/backend_architecture.md` §16.2 and §16.3.
- **Rollback:** set `AUTHZ_GATE_ENFORCING = False` in `pixlstash/authz/gate.py`.

## Conventions & Patterns

- **Batch work.** For images, sort and group by size so each batch has tensors
  of the same size.
- **Always set metrics to -1.0 if calculation fails.** Log OpenCV errors with
  the file path, bounding box, crop shape and error.
- **Database updates:** log before you update metrics. Set every metric so the
  row is not picked again.
- **Bounding boxes:** clamp to the image edges before cropping or resizing.

## Integration Points

- **External:** OpenCV, NumPy, PIL, FastAPI, rapidfuzz and Vue 3.
- **Between parts:** the backend serves a REST API, and the frontend uses it to
  show images and metrics.

## Never edit `CHANGELOG.md` on a branch

**A branch adds a file under `changelog.d/` instead,** named for the branch or
PR number, with the changelog lines in it.
`scripts/assemble_changelog.py <version>` builds `CHANGELOG.md` at release
time. The format is in `changelog.d/README.md`.

**Only write a fragment for a change users will notice.** Skip bugs that were
added and fixed in the same cycle, refactors, test fixes, CI fixes and doc
edits. Most branches need no fragment.

## Always run Ruff on Python code before you finish

Run `ruff format` and `ruff check`.

## Commit messages

Write short, clear commit messages.
