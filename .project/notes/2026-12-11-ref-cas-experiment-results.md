# Ref-CAS experiment results (CLAWP-147-004, planner run)

Run 2026-12-11. Script: disposable (session scratchpad `cas-experiment.ps1`). git 2.53.0.windows.1. Two remotes: a local bare repo, and `https://github.com/martinduncanson/clawpm.git` under the throwaway namespace `refs/clawpm-experiment/<run>/...`. All refs were deleted afterwards (local: 0 left, GitHub: 0 left, verified by `ls-remote`).

Method: each "machine" is a separate `git init` clone that pushes commit objects (empty tree, unique message) to a ref. No force flag unless stated.

| Test | Local bare | GitHub | Reading |
|---|---|---|---|
| T1 second, different commit to an existing ref | rejected, rc=1, `! [rejected] ... (fetch first)` | same | A plain push is a create-or-fast-forward CAS. The loser sees "fetch first", not "already exists": the CLI must translate it. |
| T2 same commit pushed twice | rc=0 `Everything up-to-date` | same | Silent success. Two actors pushing byte-identical commits would both think they won. Every claim commit must be unique (machine id + nonce in the message), and the winner must confirm `ls-remote` sha == own sha. |
| T3 `--force` to the same ref | overwrote (`+ ... forced update`) | overwrote | The CAS is cooperative only. Any client that forces can steal an id. Not mitigated by git; a GitHub ruleset on `refs/clawpm/**` might block it (NOT tested). |
| T4 per-id create-only refs `ids/<n>`, parallel mint, retry on reject | 32 mints, 0 duplicates, 174 attempts, 31.5 s (8 workers) | 12 mints, 0 duplicates, 31 attempts, 95.9 s (4 workers) | Correct under contention. GitHub is about 8 s per mint attempt cycle, which is fine for a human-scale mint. |
| T5 single counter ref, fast-forward chain | 32 mints, 0 duplicates, 146 attempts | 12 mints, 0 duplicates, 26 attempts | Also correct. Needs a fetch per attempt and carries history. |
| T6 stale clone claims an id that now exists | rejected, `(fetch first)` | same | Loud, retryable. |
| T7 unreachable URL (nonexistent path/repo) | rc=128, `does not appear to be a git repository` | rc=128, `Repository not found` | Loud failure with a non-zero code. This is a bad URL, not a dead network. |
| T7b real connect failure: `git -c http.proxy=http://127.0.0.1:9 ls-remote` and `push` to GitHub (dead-port proxy) | n/a | rc=128 in about 2.2 s, `Failed to connect to github.com port 443 via 127.0.0.1` | Offline mint fails loudly and fast. Satisfies Q1=NO. Run separately from the script, by hand. |

## Not verified

- A real second machine with separate credentials (both clones ran on one box, one credential).
- GitHub rulesets blocking force-push or deletion on `refs/clawpm/**`.
- Ref-count scaling on GitHub (thousands of `ids/<n>` refs).
- A real network drop mid-push (partial failure: ref created remotely but the client died before learning it). A connect failure BEFORE the push (T7b) is verified; a drop DURING the push is not. The per-claim nonce lets a retry recognise its own ref, but that recognition is untested.

## Cleanup note

The first version of the script's cleanup loop left the local refs behind (a chunking bug in the script, not a git limit). Fixed; deletion by `git push <url> :<ref>` works on both remotes, in batches of 40.
