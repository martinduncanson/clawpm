# ADR — Cross-machine task-id allocation by remote ref CAS

**Status:** Proposed 2026-12-11 (planner run, CLAWP-147-004) · **Decides for:** clawpm core (task-id mint, emit-tree, doctor) · **Implements via:** task tree CLAWP-165 (emitted from `.project/plans/2026-12-11-clawp147-004.emit.json`; do not re-emit). Merging this ADR records the proposal; the operator has not yet reviewed the mechanism choice (per-id refs over a counter chain), and a rejection reopens CLAWP-147-004 · **Evidence:** `.project/notes/2026-12-11-ref-cas-experiment-results.md`

## Context

The operator wants clawpm to work with several writers on several machines (decision 2026-10-19). Two answers bound the design (2026-10-24):

- **Q1 = NO offline id minting.** A machine must reach the remote to mint a task id. An offline mint fails loudly. No per-machine id blocks.
- **Q2 = NO concurrent same-task work across machines.** Leases stay machine-local. clawpm detects a second machine claiming a held task and fails loudly. No remote-arbitrated lease, no fencing.

Today an id is the next ordinal above the maximum of three sources: the on-disk scan, the per-machine ledger `<portfolio_root>/id_reservations.jsonl`, and the local remote-tracking ref of the primary remote's main (CLAWP-148, `_remote_main_task_stems`). All three are read-only views. Two machines that mint before either pushes both see the same maximum and mint the same id. The clash surfaces only as a git add/add conflict at merge time. CLAWP-148 shrinks the window; it does not close it.

## Decision

Reserve each id with a create-only git ref on the remote, and treat a rejected push as "taken".

1. **Namespace.** One ref per id: `refs/clawpm/ids/<project-id>/<ID>`, where `<ID>` is the full task id (`CLAWP-165`, `CLAWP-111-006`). The project id is part of the path, so two projects with the same prefix cannot collide (see the cross-project isolation memory, nine known sites).
2. **Claim.** Build a commit with `git commit-tree` on the empty tree. The message carries a machine id and a random nonce, so every claim is unique. Push it with a plain `git push <remote> <sha>:refs/clawpm/ids/<project>/<ID>`. Never pass `--force`, `+`, or `--force-with-lease` on this namespace.
3. **Win condition.** The push returns 0 AND `git ls-remote <remote> <ref>` returns the claimant's own sha. A rejected push (rc=1) means taken only if `ls-remote` then shows the ref exists with a sha that is not the claimant's own: then re-seed and try the next ordinal. A rejection where the ref does not exist is a permanent refusal (a server hook or ref policy, for example): abort loudly with the push output rather than retry. The retry loop is also bounded, so a persistent rejection can never spin. Any other non-zero rc (the experiment saw 128 for both an unreachable host and a missing repository) aborts the mint with a clear error. No task file is written and no ledger entry is made.
4. **Seed.** Before claiming, compute the next ordinal as one past the maximum of: the file scan, the local ledger, the remote main stems, and the remote id refs (`git ls-remote <remote> 'refs/clawpm/ids/<project>/*'`). Taking all four keeps an existing project's history intact when it opts in.
5. **Source of truth.** Task files stay the source of truth. The id refs are a derived reservation index, which is the CLAWP-061 rule ("readable files remain primary"). A ref with no file means an abandoned mint, which leaves a harmless gap. A file with no ref means a pre-opt-in id or a forced steal, and `clawpm doctor` reports it.
6. **Opt-in per project.** A project setting `id_authority = "git-ref"` (and optional `id_remote`, default the first of `fork`, `origin`) turns it on. Off is today's behaviour, unchanged, and single-machine projects pay nothing.
7. **Q2 detection stays read-only.** Leases stay machine-local. When a machine grants a lease, it reads the task's state on the fetched remote main. If main shows the task in `progress` with a holder other than this machine, the grant fails loudly. This sees only pushed state, which is the honest limit of a design with no remote arbiter (see Known limits).

## What the experiment proved, and what it did not

Run 2026-12-11 on git 2.53.0.windows.1, against a local bare remote and GitHub, with identical results.

| Claim | Result |
|---|---|
| A second, different commit to an existing ref is rejected | Yes, rc=1. The hint reads "(fetch first)", not "already exists". The CLI must translate it. Tests assert rc and `ls-remote`, never hint text. |
| Pushing the same commit twice returns success | Yes, rc=0 "Everything up-to-date". Unique claim commits plus the `ls-remote` sha check remove the false win. |
| Parallel per-id mint is duplicate-free | Local bare: 32/32, 0 duplicates, 8 workers. GitHub: 12/12, 0 duplicates, 4 workers. |
| A stale view claiming a taken id is rejected loudly | Yes. |
| Offline mint fails loudly | Yes. A dead-port proxy to GitHub gives rc=128 in about 2.2 s. |
| `--force` overwrites | Yes, on both remotes. The CAS is cooperative. |

**Not verified:** a second real machine with separate credentials; a GitHub ruleset blocking force and delete on `refs/clawpm/**`; thousands of id refs; a network drop during a push. The ruleset (CLAWP-165-006) and the second machine (CLAWP-165-007) are human leaves, and the network-drop recognition test is in CLAWP-165-001. Ref-count scaling has no leaf: it is **deferred**, tied to the "no pruning in v1" consequence below, and a prune rule waits on a measurement nobody has made.

## Alternatives considered

| Option | Verdict | Why |
|---|---|---|
| Per-id create-only refs (chosen) | **Adopt** | Correct under contention, no history, one `ls-remote` to seed, no fetch per attempt. |
| Single counter ref, fast-forward chain | Reject | Also correct (local 32/32, GitHub 12/12) but needs a fetch per attempt and carries history that grows forever. |
| Per-machine id blocks (machine A owns 100-199) | Reject | Violates Q1=NO. Fragments the id space and needs a block-allocation step anyway. |
| Machine id in the task id (`CLAWP-a-165`) | Reject | Changes the id format everywhere (links, depends, branches, memory). Large blast radius for a rare race. |
| agenticq as the arbiter | Reject for now | Mothballed 2026-09-02 and 2026-10-04. This ADR does not reverse either decision. The remote git host is already a dependency. |
| Remote-arbitrated lease or fencing token | Reject | Violates Q2=NO. |
| Do nothing, rely on CLAWP-148 plus git add/add conflicts | Reject | The operator asked for a robust multiple-writer clawpm. A loud conflict at merge time is the failure we are removing. |

## Reconciling CLAWP-052 and CLAWP-061

- **CLAWP-061** (git refs as a derived index, inbox transport, checkpoints) is **absorbed in part**: the id reservation is exactly its "refs as index, files as truth" idea. Inbox transport and checkpoints are **not needed**, because Q2=NO removes cross-machine hand-off. 061 closes as superseded by this ADR for ids, with the unused parts recorded as won't-do.
- **CLAWP-052** (remote coordination layer) stays **parked**. Nothing here needs a coordination service. If Q2 is ever reversed, 052 is the place to reopen.
- The 2026-09-02 and 2026-10-04 agenticq mothball decisions are **not reversed**.

## Per-machine state inventory

State outside git stays machine-local by design. Q2=NO is what makes that acceptable.

| State | Location | Cross-machine behaviour |
|---|---|---|
| Leases | `<portfolio_root>/leases.jsonl` (`leases.py:43`) | Machine-local. Q2 detection reads remote main (decision 7). |
| Dispatch registry | `dispatches.jsonl` (`dispatch.py`, `DISPATCH_REGISTRY_FILENAME`) | Machine-local. Records local worktree paths. |
| Sessions | `sessions.jsonl` (`sessions.py:84`) | Machine-local. Maps session ids to local worktree paths. |
| Id reservation ledger | `id_reservations.jsonl` (`id_reservations.py:38`) | Machine-local. Remains a fast path and a seed source. No longer sufficient alone for opted-in projects. |
| Inbox, reflections, portfolio registry | `<portfolio_root>/inbox/`, `reflections/`, `portfolio.toml` | Machine-local. Paths are machine-specific. |
| Task files, notes, research, specs | `.project/**` in git | Shared through merge. Same-file edits conflict loudly in git. Task ids are the only mint this ADR changes. |
| File locks | `.clawpm-tasks.lock`, `.clawpm-research.lock`, portfolio prefix lock | Per checkout. They protect one machine, and always did. |
| Research entry ids | `<project>-research-<date+slug>` (`research.py:254`) | Content-derived. A same-title clash on two machines is a git add/add conflict, loud and rare. Out of scope. |

## Consequences

- A mint on an opted-in project costs one `ls-remote` plus one push, about 8 s on GitHub in the experiment. Acceptable at human scale.
- Offline mint on an opted-in project fails. That is the requirement.
- Abandoned mints leave gaps in the id sequence. Accepted.
- Id refs accumulate. No pruning in v1. A prune rule is a follow-up once ref scaling is measured.
- CLAWP-148's remote-main read stays: it covers ids minted before opt-in.

## Known limits

- **Force is not blocked.** A client that forces can steal an id. Mitigation is a GitHub ruleset on `refs/clawpm/**` (human leaf, untested). clawpm itself never forces.
- **Q2 detection is read-only.** Two machines that grant a lease on the same task before either pushes its state change will not see each other. The failure is then a git conflict on the task file at merge time, not silent corruption. This is the cost of Q2=NO.
- **A drop during the push** can leave a ref created remotely that the client never learned about. The nonce in the claim lets a retry recognise its own claim. Recognition is planned verification only: leaf CLAWP-165-001 specifies a simulated test (a wrapper that dies after a successful push). No such test exists yet and no real network drop during a push has been observed.
- **Gate evidence is two clones on one box with one credential.** A second machine is the real test.

## Test rules for the leaves

- Assert on exit code and on `ls-remote`, never on git's hint text.
- Seed tests use realistic auto-minted ids (`PREFIX-NNN`, `PREFIX-NNN-NNN`), not hand-picked ones.
- Windows and Linux both run in CI. The GitHub-backed test runs only when `CLAWPM_TEST_GITHUB_REMOTE` is set.
- The harness never passes `--force` on the id namespace, and cleans up every ref it creates.
