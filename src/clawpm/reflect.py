"""Reflection layer — compute/store predictions vs actuals and aggregate them.

Phase 1 records predictions + actuals + deltas per task. CLAWP-040 adds the
calibration consumers: ``summarize_calibration`` (aggregate duration ratios
across the corpus) and ``suggest_duration`` (deflate a new estimate by the
learned ratio), wired to ``clawpm reflect summarize`` / ``reflect suggest``
in cli.py. ``history-import`` remains a scanner.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .calibration import _median_factor
from .models import Actuals, Predictions, TaskComplexity, WorkLogAction, WorkLogEntry


_DURATION_UNIT_MULTIPLIER = {"m": 1, "h": 60, "d": 60 * 24, "w": 60 * 24 * 7}
_DURATION_COMBO_SEGMENT_RE = re.compile(r"(\d+)([mhdw])")


def parse_duration(value: "str | int | None") -> "int | None":
    """Parse a human-friendly duration string into an integer number of minutes.

    Accepted formats:
      - ``45`` or ``45m``  → 45 minutes
      - ``2h``             → 120 minutes
      - ``3d``             → 4320 minutes  (24 h/day — wall-clock, not 8-hour workday)
      - ``1w``             → 10080 minutes (7 × 24 h)
      - ``2h30m``, ``1d4h``, ``1w2d3h4m`` → combined units, summed (CLAWP-096)

    Wall-clock days/weeks are intentional: calibration compares predicted elapsed
    time against actual elapsed time, not scheduled working hours.

    Raises :class:`click.BadParameter` for unrecognised input.
    """
    if value is None:
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip().lower()

    def _bad_duration() -> None:
        # Lazy import so this module (imported by the click-free service layer's
        # transition() via write_reflection_event / _compute_actuals) does not
        # pull click into the MCP import chain — click.BadParameter is only
        # meaningful at the CLI boundary (CLAWP-077 Codex review). This function
        # is ALSO called from mcp_server.py's _build_predictions (CLAWP-068),
        # a non-CLI caller — that call site catches BadParameter and re-raises
        # it as ValueError, so any new caller outside a click command must do
        # the same rather than assuming ValueError alone is enough.
        import click
        raise click.BadParameter(
            f"Bad duration: {value!r}. Use 90, 90m, 2h, 1d, 1w, or a combination like 2h30m."
        )

    # Bare integer (no unit) -> minutes, unchanged from the original contract.
    if re.fullmatch(r"\d+", s):
        return int(s)
    # One or more back-to-back (digits+unit) segments, e.g. "2h30m", "1d4h",
    # "1w2d3h4m" — each segment must carry an explicit unit letter. The
    # fullmatch on the same digit+unit alternation guarantees the whole
    # string is consumed, so stray/unrecognised characters can't slip through
    # between segments.
    if not re.fullmatch(r"(?:\d+[mhdw])+", s):
        _bad_duration()
    total = 0
    for n_str, unit in _DURATION_COMBO_SEGMENT_RE.findall(s):
        total += int(n_str) * _DURATION_UNIT_MULTIPLIER[unit]
    return total


def _reflections_dir(portfolio_root: Path) -> Path:
    """Return (and create if needed) ~/clawpm/reflections/."""
    d = portfolio_root / "reflections"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _reflections_dir_ro(portfolio_root: Path) -> Path:
    """Path of the reflections dir WITHOUT creating it (read commands)."""
    return portfolio_root / "reflections"


def _compute_active_min(task_entries: list[WorkLogEntry]) -> int | None:
    """Sum capped gaps between consecutive work_log entries for one task.

    ``active_min`` = sum over consecutive entries (sorted by ``ts``) of
    ``min(gap_to_next, 60)`` minutes, plus a flat 15-minute wrap-up credit
    for the final entry. Capping each gap at 60 minutes keeps idle/away
    time between logged actions from inflating "active" time; the flat
    15-minute credit models wrap-up work after the last logged action.

    Returns ``None`` when there are no entries for the task (nothing to
    measure) — distinct from ``0``, which would claim zero active work.
    """
    if not task_entries:
        return None
    # Normalise BEFORE sorting: legacy 'Z' timestamps load naive while newer
    # entries are aware, and comparing the two raises TypeError. Naive = UTC.
    stamps = sorted(
        e.ts if e.ts.tzinfo else e.ts.replace(tzinfo=timezone.utc)
        for e in task_entries
    )
    total = 0.0
    for cur_ts, nxt_ts in zip(stamps, stamps[1:]):
        gap_min = max(0.0, (nxt_ts - cur_ts).total_seconds() / 60)
        total += min(gap_min, 60.0)
    total += 15.0
    return int(round(total))


def _compute_actuals(
    task_id: str,
    log_entries: list[WorkLogEntry],
    portfolio_root: Path | None = None,
    project_id: str | None = None,
    actual_complexity: TaskComplexity | None = None,
    now: datetime | None = None,
) -> Actuals:
    # Inner name for the cross-project filter below.
    _project_id_hint = project_id
    """Derive Actuals from work_log entries for a given task.

    - duration_min: elapsed minutes between the first ``start`` log entry and now
    - active_min: capped-gap-sum + wrap-up credit over the task's own work_log
      entries (see ``_compute_active_min``); clamped to ``duration_min`` when
      both are known, since active time cannot exceed wall-clock elapsed time
    - complexity: CLAWP-112-002 — honest actuals. This is NEVER derived from
      the task's (predicted) complexity field; it is ``None`` unless an
      independent ``actual_complexity`` is supplied (``clawpm done
      --actual-complexity``). The old behaviour silently copied the
      prediction forward, making ``complexity_match`` tautologically true.
    - files_changed: deduplicated count of unique files across all log entries
    - files_touched: sorted deduplicated list of those files

    IMPORTANT: filtering uses an EXACT ``task_id`` match.  A subtask
    (``PROJ-042-003``) will NOT inherit ``start`` events logged against its
    parent (``PROJ-042``).  If no ``start`` event exists for the subtask's own
    ID, ``duration_min`` is ``None`` rather than a nonsensical inherited value.
    """
    task_entries = [e for e in log_entries if e.task == task_id]  # exact match only

    # Duration: first start → now
    start_entries = sorted(
        [e for e in task_entries if e.action == WorkLogAction.START],
        key=lambda e: e.ts,
    )
    duration_min: int | None = None
    if start_entries:
        first_start = start_entries[0].ts
        # `now` is a parameter (not always a fresh datetime.now() call) purely
        # so tests can replay a real historical corpus event deterministically
        # — production callers never pass it.
        effective_now = now if now is not None else datetime.now(timezone.utc)
        # Ensure both are timezone-aware for the subtraction
        if first_start.tzinfo is None:
            first_start = first_start.replace(tzinfo=timezone.utc)
        delta = effective_now - first_start
        duration_min = max(0, int(delta.total_seconds() / 60))

    active_min = _compute_active_min(task_entries)
    if active_min is not None and duration_min is not None:
        # The capped gap-sum alone is always <= (last_entry - first_start) <=
        # duration_min, but the flat 15-minute wrap-up credit can push a
        # single-entry task's total above a very short duration_min. Clamp so
        # the documented invariant (active_min <= duration_min) holds
        # unconditionally rather than only in the common case.
        active_min = min(active_min, duration_min)

    # Files: deduplicated union from all log entries' files_changed
    all_files: set[str] = set()
    for e in task_entries:
        if e.files_changed:
            for f in e.files_changed:
                # strip git status prefix (e.g. "M\tpath/to/file") if present
                clean = f.split("\t")[-1].strip() if "\t" in f else f.strip()
                if clean:
                    all_files.add(clean)

    files_touched = sorted(all_files)
    # Zero vs unknown: an entry whose files_changed is a list (even empty, e.g.
    # every diffed file was filtered as a build artifact) means the diff was
    # measured and found nothing -> 0. Only "no entry carried a files list" is
    # unmeasured -> None. (CLAWP-112-003, spec 2.1: zero is known, not missing.)
    files_measured = any(e.files_changed is not None for e in task_entries)
    files_changed_count = (
        len(files_touched) if files_touched or files_measured else None
    )

    iterations: int | None = None
    if portfolio_root is not None:
        # Populate iterations from the JSONL — even 0 is a valid signal
        # (means dispatch happened but no Stop-hook ever fired).
        # Pass project_id when available (added via the project_id kwarg
        # below) so cross-project task_id collisions don't pollute the
        # count. Legacy callers without project_id get the old behaviour.
        ic = count_iterations_for_task(
            portfolio_root, task_id, project_id=_project_id_hint
        )
        iterations = ic

    return Actuals(
        duration_min=duration_min,
        complexity=actual_complexity,
        files_changed=files_changed_count,
        files_touched=files_touched,
        iterations=iterations,
        active_min=active_min,
    )


def write_iteration_event(
    portfolio_root: Path,
    task_id: str,
    project_id: str,
    verdict_ok: bool,
    verdict_reason: str,
    verdict_impossible: bool = False,
    agent_profile: str | None = None,
) -> Path:
    """Append a single iteration_event line to the task's reflection JSONL.

    Called from the Stop-hook condition evaluator (CLAWP-017) on every
    invocation. Each iteration represents one grader cycle in an
    iterate→grade→revise loop; counts roll up into ``actuals.iterations``
    at terminal-event time so the operator can see calibration delta on
    "how many revisions did this task need".

    Returns the path of the JSONL file.

    The event is recorded even if verdict_ok=True (the final iteration
    counts too) — the consumer that computes ``iterations_actual`` reads
    all iteration_event lines and reports the count.
    """
    record = {
        "event": "iteration_event",
        "task_id": task_id,
        "project_id": project_id,
        "agent_profile": agent_profile,
        "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "verdict": {
            "ok": verdict_ok,
            "reason": verdict_reason,
            "impossible": verdict_impossible,
        },
    }
    ref_dir = _reflections_dir(portfolio_root)
    ref_file = ref_dir / f"{task_id}.jsonl"
    # CLAWP-032: cross-platform locked append (Windows append is non-atomic).
    from .concurrency import append_jsonl_line
    append_jsonl_line(ref_file, json.dumps(record))
    return ref_file


def write_prediction_event(
    portfolio_root: Path,
    *,
    event: str,
    task_id: str,
    project_id: str,
    prediction_id: str,
    predictions: dict[str, Any],
    filled_by: str | None = None,
    baseline_ref: str | None = None,
    reason: str | None = None,
) -> Path:
    """Append a ``prediction_registered`` or ``prediction_revised`` event (CLAWP-112-001).

    Centralises the pre-registration write path so ``tasks add``, ``tasks
    edit`` (first-set or later revision of predictions), and ``emit-tree`` all
    go through ONE writer instead of three near-duplicate implementations — the
    task's own pre-mortem flags "three write sites means one gets missed" as
    the exact failure mode this centralisation exists to prevent.

    ``predictions`` is the full ``Predictions.to_dict()`` snapshot (already
    carrying ``prediction_id``) — every revision appends a COMPLETE new
    snapshot, never a diff, so a reader never has to reconstruct state by
    replaying partial updates.

    Uses the locked JSONL append (CLAWP-032's ``append_jsonl_line``), unlike
    ``write_reflection_event`` below (which predates the lock and appends
    directly) — this is invoked from ``tasks.add_task``/``add_subtask``/
    ``edit_task`` and ``emit_tree.emit_tree``, all of which can race a
    concurrent session writing to the same task's reflection file.
    """
    if event not in ("prediction_registered", "prediction_revised"):
        raise ValueError(f"Unknown prediction event kind: {event!r}")

    record: dict[str, Any] = {
        "event": event,
        "task_id": task_id,
        "project_id": project_id,
        "prediction_id": prediction_id,
        "predictions": predictions,
        "filled_by": filled_by,
        "baseline_ref": baseline_ref,
    }
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if event == "prediction_registered":
        record["registered_at"] = now
    else:
        record["revised_at"] = now
        record["reason"] = reason

    ref_dir = _reflections_dir(portfolio_root)
    ref_file = ref_dir / f"{task_id}.jsonl"
    # CLAWP-032: cross-platform locked append (Windows append is non-atomic).
    from .concurrency import append_jsonl_line
    line = json.dumps(record)
    # A crash mid-append can leave an unterminated final row; appending directly
    # would glue this event onto it and make BOTH unreadable. Start a fresh line.
    if _has_unterminated_tail(ref_file):
        line = "\n" + line
    append_jsonl_line(ref_file, line)
    return ref_file


def _has_unterminated_tail(path: Path) -> bool:
    """True when ``path`` is non-empty and its last byte is not a newline."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                return False
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) != b"\n"
    except FileNotFoundError:
        return False


def _normalize_prediction_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Drop ``None`` / empty-list values so a task-file block and a
    ``Predictions.to_dict()`` snapshot of the same content compare equal."""
    return {k: v for k, v in snapshot.items() if v is not None and v != []}


def latest_prediction_snapshot(
    portfolio_root: Path, task_id: str, prediction_id: str
) -> dict[str, Any] | None:
    """Return the ``predictions`` snapshot of the newest registered/revised
    ledger event for ``prediction_id`` on ``task_id``, or ``None`` if the
    ledger holds none (CLAWP-112-001).

    Corrupt lines are skipped; an unreadable file raises (loud, never a
    silent "nothing registered").
    """
    ref_file = _reflections_dir(portfolio_root) / f"{task_id}.jsonl"
    if not ref_file.exists():
        return None
    latest: dict[str, Any] | None = None
    for line in ref_file.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(rec, dict)
            and rec.get("event") in ("prediction_registered", "prediction_revised")
            and rec.get("prediction_id") == prediction_id
            and isinstance(rec.get("predictions"), dict)
        ):
            latest = rec["predictions"]
    return latest


def reconcile_prediction_event(
    portfolio_root: Path,
    *,
    task_id: str,
    project_id: str,
    prediction_id: str,
    predictions: dict[str, Any],
    filled_by: str | None = None,
    baseline_ref: str | None = None,
    task_file: Path | None = None,
) -> str | None:
    """Make the ledger's newest snapshot for ``prediction_id`` match
    ``predictions``; return the event kind appended, or ``None`` if already
    in sync (CLAWP-112-001).

    The register/revise decision is made against the LEDGER, not against
    whether the task file changed. So when a ledger append fails after the
    task file was saved, an identical retry still sees "ledger is behind" and
    appends the missing event — exactly once, and never a duplicate on a
    repeated identical edit after success. Errors propagate (loud).

    The ledger read + append run under one per-task lock, so concurrent
    reconciles cannot both register. A caller that does not hold the task's
    own lock (``emit_tree``) passes ``task_file``: the wanted snapshot is then
    re-read from the CURRENT task file inside the lock, so a stale cached
    snapshot can never overwrite a newer edit. After appending, the ledger is
    read back; if the event is not readable (e.g. a damaged tail) this raises
    rather than reporting convergence.
    """
    from .concurrency import file_lock, retry_transient

    lock_path = (_reflections_dir(portfolio_root) / f".{task_id}.reconcile.lock").absolute()
    with file_lock(lock_path):
        if task_file is not None:
            from .models import Task

            task = retry_transient(Task.from_file, task_file)
            if task.predictions.is_empty():
                return None
            prediction_id = task.predictions.prediction_id
            predictions = task.predictions.to_dict()
            filled_by = task.predictions.filled_by
            baseline_ref = task.baseline_ref
        current = latest_prediction_snapshot(portfolio_root, task_id, prediction_id)
        wanted = _normalize_prediction_snapshot(predictions)
        if current is None:
            kind = "prediction_registered"
        elif _normalize_prediction_snapshot(current) != wanted:
            kind = "prediction_revised"
        else:
            return None
        write_prediction_event(
            portfolio_root,
            event=kind,
            task_id=task_id,
            project_id=project_id,
            prediction_id=prediction_id,
            predictions=wanted,
            filled_by=filled_by,
            baseline_ref=baseline_ref,
        )
        after = latest_prediction_snapshot(portfolio_root, task_id, prediction_id)
        if after is None or _normalize_prediction_snapshot(after) != wanted:
            raise RuntimeError(
                f"prediction ledger for {task_id} did not converge after "
                f"{kind}: appended event is not readable"
            )
        return kind


def resolve_prediction_registration(
    record: dict[str, Any],
    task_created: str | None = None,
) -> dict[str, Any]:
    """Resolve a ``task_done``/``task_blocked`` record's registration status.

    New-style records (CLAWP-112-001 onward) carry ``prediction_id`` directly.
    Records written before that change carry none — those are ``legacy``:
    per the calibration-metrics spec (§2.5) they are treated as registered at
    the task's ``created`` timestamp (passed by the caller — e.g. read from
    the task's frontmatter, or from an earlier ``prediction_registered``
    event) rather than left out of closure/calibration entirely.

    Returns ``{"prediction_id": str | None, "legacy": bool, "registered_at": str | None}``.
    """
    prediction_id = record.get("prediction_id")
    if prediction_id:
        return {"prediction_id": prediction_id, "legacy": False, "registered_at": None}
    return {"prediction_id": None, "legacy": True, "registered_at": task_created}


def compute_closure(
    n_registered: int,
    n_resolved_non_voided: int,
    n_voided: int = 0,
) -> dict[str, Any]:
    """Closure rate over a corpus of pre-registered predictions (spec §2.3).

    ``closure = resolved_non_voided / registered``. ``open_predictions`` is
    the count still awaiting a (non-voided) resolution — registered minus
    resolved minus voided. Pure arithmetic; the caller (M4) is responsible
    for assembling ``n_registered``/``n_resolved_non_voided``/``n_voided``
    from the reflection JSONL corpus (``prediction_registered`` +
    ``prediction_revised`` + ``task_done``/``task_blocked``/``void`` events).
    """
    if n_registered <= 0:
        return {
            "closure": None,
            "registered": n_registered,
            "resolved": n_resolved_non_voided,
            "voided": n_voided,
            "open_predictions": 0,
            "void_rate": None,
            "insufficient_data": True,
        }
    closure = round(n_resolved_non_voided / n_registered, 4)
    open_predictions = max(0, n_registered - n_resolved_non_voided - n_voided)
    void_rate = round(n_voided / n_registered, 4)
    return {
        "closure": closure,
        "registered": n_registered,
        "resolved": n_resolved_non_voided,
        "voided": n_voided,
        "open_predictions": open_predictions,
        "void_rate": void_rate,
    }


def find_reference_tasks(
    portfolio_root: Path,
    *,
    project_id: str,
    complexity: "TaskComplexity | str | None" = None,
    files_scope: list[str] | None = None,
    frameworks: list[str] | None = None,
    success_criteria_text: list[str] | None = None,
    repo_path: Path | None = None,
    k: int = 3,
) -> list[dict]:
    """Find prior similar tasks for reference-class anchoring (CLAWP-023).

    Walks ``~/clawpm/reflections/*.jsonl`` looking for ``task_done`` events
    from the SAME project_id (cross-project isolation per the round-5-8
    sweep) and scores each by similarity to the proposed predictions:

      - +3 if complexity matches the proposed tier exactly
      - +2 per files_scope glob that overlaps the proposed scope (prefix-
        prefix overlap, same heuristic as ``cli._globs_overlap``)
      - +2 per framework intersection
      - +1 per success-criteria-text Jaccard-overlap step (tokenised on
        whitespace, lowercased, stop-words ignored)
      - +1 baseline if the candidate has an actual duration (``active_min``
        or, failing that, wall-clock ``duration_min``) set — otherwise its
        calibration value is zero, skip

    Returns top-k results ordered by score desc, each as a dict carrying
    task_id, similarity_score, predicted vs actual duration, and the
    deltas the corpus already computed.

    The matching is intentionally simple — no embeddings, no LLM. The
    operator/agent gets fast O(reflections-file) suggestions at predict
    time without any subprocess or network. Phase 2 can swap in something
    smarter; the API surface stays the same.
    """
    ref_dir = _reflections_dir_ro(portfolio_root)
    if not ref_dir.exists():
        return []

    # Normalise inputs
    target_complexity: str | None = None
    if complexity is not None:
        if hasattr(complexity, "value"):
            target_complexity = complexity.value
        elif isinstance(complexity, str):
            target_complexity = complexity
    target_scope = files_scope or []
    target_frameworks = {f.lower() for f in (frameworks or [])}
    target_sc_tokens = _tokenise_criteria(success_criteria_text or [])

    # CLAWP-030: resolve target symbols ONCE (not per-candidate) so
    # the subprocess call is amortised. When repo_path isn't given or
    # codegraph isn't installed/indexed, the symbol set is empty and
    # the scoring axis is a no-op (preserves the pre-CLAWP-030 scoring
    # exactly for callers that don't opt in).
    target_codegraph_symbols: set[str] = set()
    if repo_path is not None and target_scope:
        try:
            from .codegraph import search_symbols
            for glob in target_scope:
                target_codegraph_symbols |= search_symbols(glob, repo_path)
        except Exception:
            target_codegraph_symbols = set()

    candidates: list[dict] = []
    for ref_file in ref_dir.glob("*.jsonl"):
        try:
            text = ref_file.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        # Codex round-1 P2 fix: voided events MUST be excluded from
        # reference-class anchoring. `reflect void` is the operator's
        # explicit signal that a reflection is bad calibration data.
        # Surfacing it as a reference would degrade prediction quality
        # with examples the operator already flagged as untrustworthy.
        # We track void events keyed on (task_id, project_id) and skip
        # any task_done event matching a void record. Absent project_id
        # on the void = legacy unscoped void = matches any project (the
        # back-compat rule from the prior PR's round 8).
        done_record: dict | None = None
        voided = False
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            evt = rec.get("event")
            if evt == "void":
                # Void records match this project if their project_id
                # is absent (legacy unscoped) OR matches. Once voided
                # for this project, we don't surface the task as a
                # reference regardless of other event content.
                rec_proj = rec.get("project_id")
                if rec_proj is None or rec_proj == project_id:
                    voided = True
                continue
            if evt != "task_done":
                continue
            if rec.get("project_id") != project_id:
                continue
            # Keep the latest task_done event in the file (some tasks have
            # multiple if re-done after revert — rare but possible).
            done_record = rec
        if done_record is None or voided:
            continue

        actuals = done_record.get("actuals") or {}
        actual_duration, duration_source = _actual_duration_and_source(actuals)
        if actual_duration is None:
            # No real actuals = no calibration value
            continue

        predictions = done_record.get("predictions") or {}

        # CLAWP-030: resolve candidate symbols only when we have a
        # target symbol set to intersect with — skip the codegraph call
        # otherwise.
        candidate_codegraph_symbols: set[str] = set()
        if target_codegraph_symbols and repo_path is not None:
            cand_scope = predictions.get("files_scope") or []
            if cand_scope:
                try:
                    from .codegraph import search_symbols as _search
                    for glob in cand_scope:
                        candidate_codegraph_symbols |= _search(glob, repo_path)
                except Exception:
                    candidate_codegraph_symbols = set()

        score = _similarity_score(
            predictions=predictions,
            target_complexity=target_complexity,
            target_scope=target_scope,
            target_frameworks=target_frameworks,
            target_sc_tokens=target_sc_tokens,
            target_codegraph_symbols=target_codegraph_symbols or None,
            candidate_codegraph_symbols=candidate_codegraph_symbols or None,
        )
        if score <= 0:
            continue

        ratio, _ = _duration_ratio_and_source(done_record)
        candidates.append({
            "task_id": done_record.get("task_id", ref_file.stem),
            "similarity_score": score,
            "predicted_duration_min": predictions.get("duration_min"),
            # CLAWP-112-002 — prefers actuals.active_min over wall-clock
            # duration_min; duration_source says which was used.
            "actual_duration_min": actual_duration,
            "duration_source": duration_source,
            "duration_ratio": ratio,
            "complexity_predicted": predictions.get("complexity"),
            "complexity_actual": actuals.get("complexity"),
            "iterations_predicted": predictions.get("predicted_iterations"),
            "iterations_actual": actuals.get("iterations"),
            "process_lesson": done_record.get("process_lesson"),
            "surprise_taxonomy": done_record.get("surprise_taxonomy") or [],
        })

    candidates.sort(key=lambda c: c["similarity_score"], reverse=True)
    return candidates[:k]


# Stopwords filtered when tokenising success criteria — common English
# function words that don't carry domain signal. Conservative list;
# Phase 2 could swap in a real tokeniser if precision matters.
_SC_STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been",
    "of", "in", "on", "at", "to", "for", "with", "from", "by",
    "and", "or", "not", "no", "yes", "if", "when", "then", "than",
    "this", "that", "these", "those", "it", "its", "as",
})


def _tokenise_criteria(criteria: list) -> set[str]:
    """Tokenise success_criteria text for Jaccard scoring.

    Accepts either bare strings or {criterion, ...} dicts (clawpm's
    structured form per CLAWP-016).
    """
    tokens: set[str] = set()
    for c in criteria:
        if isinstance(c, str):
            text = c
        elif isinstance(c, dict):
            text = c.get("criterion", "")
        else:
            text = str(c)
        for tok in text.lower().split():
            # Strip common punctuation
            tok = tok.strip(".,;:!?\"'()[]{}<>")
            if not tok or tok in _SC_STOPWORDS:
                continue
            tokens.add(tok)
    return tokens


def _similarity_score(
    *,
    predictions: dict,
    target_complexity: str | None,
    target_scope: list[str],
    target_frameworks: set[str],
    target_sc_tokens: set[str],
    target_codegraph_symbols: set[str] | None = None,
    candidate_codegraph_symbols: set[str] | None = None,
) -> int:
    """Compute a simple additive similarity score. Higher = more similar.

    Codex round-7 may flag this — note: the CodeGraph axis (CLAWP-030)
    is opt-in via ``target_codegraph_symbols`` + per-candidate
    ``candidate_codegraph_symbols``. Callers without a CodeGraph index
    omit both and the scoring is unchanged.
    """
    score = 0

    if target_complexity is not None:
        pc = predictions.get("complexity")
        if pc == target_complexity:
            score += 3

    # Scope-glob overlap (prefix-prefix heuristic, same as _globs_overlap)
    pred_scope = predictions.get("files_scope") or []
    if target_scope and pred_scope:
        for a in target_scope:
            for b in pred_scope:
                if _scope_overlap_simple(a, b):
                    score += 2
                    break  # one match per target glob

    # Framework intersection
    pred_frameworks = {
        f.lower() for f in (predictions.get("frameworks") or [])
    }
    if target_frameworks and pred_frameworks:
        score += 2 * len(target_frameworks & pred_frameworks)

    # Success-criteria token Jaccard step-score: every 3 shared tokens
    # adds 1, capped at 4 to prevent a single text-heavy criterion from
    # dominating the ranking.
    if target_sc_tokens:
        pred_sc_tokens = _tokenise_criteria(
            predictions.get("success_criteria") or []
        )
        shared = len(target_sc_tokens & pred_sc_tokens)
        score += min(4, shared // 3)

    # CLAWP-030: CodeGraph semantic-symbol overlap. Catches "same
    # subsystem" relevance even when files_scope strings don't share a
    # glob prefix (e.g. one task touches `src/auth/middleware.py`, the
    # candidate touched `src/api/login.py` — different scope globs but
    # both reference the `authenticate_user` symbol). +1 per shared
    # symbol, capped at +4 to match the sc-token cap.
    if target_codegraph_symbols and candidate_codegraph_symbols:
        shared_symbols = len(
            target_codegraph_symbols & candidate_codegraph_symbols
        )
        score += min(4, shared_symbols)

    # Baseline: candidate has actuals (guaranteed by caller filtering,
    # but the +1 documents that real actuals beat empty ones).
    score += 1

    return score


def _scope_overlap_simple(a: str, b: str) -> bool:
    """Prefix-prefix heuristic — same shape as cli._globs_overlap but
    importable from reflect.py without the circular dep."""
    if a == b:
        return True
    # Strip glob metas to literal prefix
    def _prefix(p: str) -> str:
        for ch in ("*", "?", "["):
            i = p.find(ch)
            if i != -1:
                p = p[:i]
        return p.rstrip("/")
    pa = _prefix(a)
    pb = _prefix(b)
    if pa == "" or pb == "":
        return True
    return pa.startswith(pb) or pb.startswith(pa)


def count_iterations_for_task(
    portfolio_root: Path,
    task_id: str,
    project_id: str | None = None,
) -> int:
    """Count iteration_event lines for a task. Used to populate actuals.iterations.

    Voided events ARE counted — voiding marks a reflection event as bad
    data for calibration, but the iteration still happened. A separate
    decision can exclude voided iterations later if Phase 2 calibration
    demands it.

    **Cross-project isolation** (Codex round-6 P2 fix): the reflection
    JSONL filename is keyed by ``task_id`` alone, so two projects
    sharing a task_id write to the same file. When ``project_id`` is
    provided, this function filters events by project_id to prevent
    one project's iteration cycles being counted into the other's
    actuals. ``project_id=None`` preserves the legacy "count everything
    in this file" behaviour for callers that haven't been threaded yet.
    """
    ref_file = _reflections_dir(portfolio_root) / f"{task_id}.jsonl"
    if not ref_file.exists():
        return 0
    count = 0
    for line in ref_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("event") != "iteration_event":
            continue
        if project_id is not None and rec.get("project_id") != project_id:
            continue
        count += 1
    return count




_DEFAULT_THRASH_THRESHOLD = 4  # conservative default; overridable via env


def detect_thrashing(
    portfolio_root: Path,
    task_id: str,
    project_id: str,
    threshold: int = _DEFAULT_THRASH_THRESHOLD,
) -> bool:
    """Return True when the task is thrashing (looping without progress).

    **Signal (CLAWP-062):** thrashing = the last ``threshold`` iteration_event
    records for this task are ALL ``ok=False`` AND ``impossible=False``.  An
    ``ok=True`` or ``impossible=True`` event resets the consecutive counter to
    zero -- the agent made progress (ok) or declared impossibility (handled by
    the impossible path), so neither is stalled spinning.

    What clawpm DOES track per-iteration: the full verdict (ok/impossible/
    reason).  What it does NOT track: which individual success_criteria are
    satisfied, or which files were modified.  The iteration-without-progress
    signal above is therefore the strongest deterministic detector available
    with the current JSONL schema.  Per-file-mod tracking does not exist in
    the iteration history, so the criterion is framed purely around verdict
    progression.

    Threshold is taken AS PROVIDED by the caller -- this function is pure
    with respect to configuration. The caller owns the per-task > env >
    default precedence (see ``hook_eval_stop`` in cli.py, the single source
    of truth). The ``threshold`` default here is a bare fallback for direct
    callers/tests, NOT a resolution step. The only adjustment applied is a
    ``threshold < 1`` clamp (a safety guard, not config resolution).

    Returns False when the reflection file does not exist (no iterations yet).
    """
    import json as _json_dt

    if threshold < 1:
        threshold = 1

    ref_file = _reflections_dir(portfolio_root) / f"{task_id}.jsonl"
    if not ref_file.exists():
        return False

    # Collect iteration events for this project, in order.
    events: list[dict] = []
    for line in ref_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = _json_dt.loads(line)
        except _json_dt.JSONDecodeError:
            continue
        if rec.get("event") != "iteration_event":
            continue
        if rec.get("project_id") != project_id:
            continue
        events.append(rec)

    if len(events) < threshold:
        return False

    # Walk the last ``threshold`` events.  Any ok=True or impossible=True
    # breaks the consecutive-not-ok run.
    tail = events[-threshold:]
    for ev in tail:
        v = ev.get("verdict", {})
        if v.get("ok") is True or v.get("impossible") is True:
            return False
    return True


def _compute_deltas(
    predictions: Predictions,
    actuals: Actuals,
) -> dict[str, Any]:
    """Compute prediction vs actual deltas.

    Returns a dict with all delta keys; values are None when a comparison is
    not possible (e.g. prediction or actual was not set).
    """
    deltas: dict[str, Any] = {}

    # Duration ratio (actual / predicted)
    if predictions.duration_min and actuals.duration_min is not None:
        deltas["duration_ratio"] = round(
            actuals.duration_min / predictions.duration_min, 4
        )
    else:
        deltas["duration_ratio"] = None

    # Files-changed ratio (actual / predicted)
    if predictions.files_changed and actuals.files_changed is not None:
        deltas["files_changed_ratio"] = round(
            actuals.files_changed / predictions.files_changed, 4
        )
    else:
        deltas["files_changed_ratio"] = None

    # Scope: which files_touched were NOT covered by any predicted glob
    if predictions.files_scope:
        covered = {
            f
            for f in actuals.files_touched
            for g in predictions.files_scope
            if fnmatch.fnmatch(f, g)
        }
        overrun = sorted(set(actuals.files_touched) - covered)
        unused_globs = [
            g
            for g in predictions.files_scope
            if not any(fnmatch.fnmatch(f, g) for f in actuals.files_touched)
        ]
    else:
        overrun = []
        unused_globs = []

    deltas["files_scope_overrun"] = overrun
    deltas["files_scope_unused"] = unused_globs

    # Complexity match
    pred_c = predictions.complexity.value if predictions.complexity else None
    actual_c = actuals.complexity.value if actuals.complexity else None
    if pred_c is not None and actual_c is not None:
        deltas["complexity_match"] = pred_c == actual_c
        deltas["complexity_predicted"] = pred_c
        deltas["complexity_actual"] = actual_c
    else:
        deltas["complexity_match"] = None
        deltas["complexity_predicted"] = pred_c
        deltas["complexity_actual"] = actual_c

    # Iterations ratio (CLAWP-019): predicted vs grader-cycle count.
    # Only meaningful when both sides set; missing data → None. A predicted 0
    # is set but is no usable denominator, so the ratio stays None (the raw
    # values below still carry it).
    if predictions.predicted_iterations and actuals.iterations is not None:
        deltas["iterations_ratio"] = round(
            actuals.iterations / predictions.predicted_iterations, 4
        )
    else:
        deltas["iterations_ratio"] = None
    deltas["iterations_predicted"] = predictions.predicted_iterations
    deltas["iterations_actual"] = actuals.iterations

    return deltas


def resolve_axes(
    predictions: Predictions,
    actuals: Actuals,
    deltas: dict[str, Any],
    kind: str | None = None,
) -> dict[str, Any]:
    """Resolve each calibration axis plus the derived binary ``held`` outcome.

    CLAWP-112-003, calibration-metrics-spec §2.1. Deterministic, no model call.
    Each axis is ``correct`` / ``incorrect`` / ``unresolvable``:

    - ``duration``: ``r = actual / predicted`` with ``active_min`` preferred over
      wall-clock (``duration_source`` says which); correct inside 0.5x-2.0x.
      Unresolvable when either side is missing or zero, and for ``kind:
      decision`` tasks (HITL-contaminated).
    - ``scope``: correct when ``files_scope`` was predicted and nothing overran.
    - ``iterations``: correct when ``iterations_actual <= predicted_iterations``.
    - ``complexity``: scored only from ``deltas["complexity_match"]``, which is
      non-null only when an independent ``--actual-complexity`` was supplied.

    ``held`` is ``correct`` when every resolvable axis is correct, ``incorrect``
    when any resolvable axis is incorrect, ``unresolvable`` when none resolves.
    The duration-debiased variant and everything bucket-based belong to the
    metrics module (M4), which imports this function.
    """
    axes: dict[str, Any] = {}

    duration = "unresolvable"
    source: str | None = None
    if kind != "decision":
        predicted = predictions.duration_min
        actual_val, source = _actual_duration_and_source(actuals.to_dict())
        # Truthiness is deliberate here: spec 2.1 makes a zero on either side
        # unresolvable (predicted is the ratio denominator; a 0 actual is noise).
        if predicted and actual_val:
            ratio = actual_val / predicted
            duration = "correct" if 0.5 <= ratio <= 2.0 else "incorrect"
        else:
            source = None
    axes["duration"] = duration
    axes["duration_source"] = source

    if predictions.files_scope:
        axes["scope"] = "incorrect" if deltas.get("files_scope_overrun") else "correct"
    else:
        axes["scope"] = "unresolvable"

    # 0 is a real prediction ("no revision cycles"); only None is missing.
    if predictions.predicted_iterations is not None and actuals.iterations is not None:
        axes["iterations"] = (
            "correct" if actuals.iterations <= predictions.predicted_iterations else "incorrect"
        )
    else:
        axes["iterations"] = "unresolvable"

    match = deltas.get("complexity_match")
    axes["complexity"] = "unresolvable" if match is None else ("correct" if match else "incorrect")

    resolved = [axes[a] for a in ("duration", "scope", "iterations", "complexity") if axes[a] != "unresolvable"]
    if not resolved:
        axes["held"] = "unresolvable"
    elif "incorrect" in resolved:
        axes["held"] = "incorrect"
    else:
        axes["held"] = "correct"
    return axes


def write_reflection_event(
    portfolio_root: Path,
    event: str,
    task_id: str,
    project_id: str,
    predictions: Predictions,
    actuals: Actuals,
    note: str | None = None,
    meta_reflection: str | None = None,
    process_lesson: str | None = None,
    surprise_taxonomy: list[str] | None = None,
    agent_profile: str | None = None,
    kind: str | None = None,
    miss_category: str | None = None,
) -> Path:
    """Compute deltas and append one JSON line to ~/clawpm/reflections/<task-id>.jsonl.

    Returns the path of the reflection file written.

    Phase 1.5 adds two recursive meta-reflection fields:
    - ``process_lesson``: what update to the prediction *process* would have
      caught the surprise?  Accumulates into a personal calibration manual.
    - ``surprise_taxonomy``: multi-pick tags from the fixed vocabulary in
      ``SURPRISE_TAXONOMY`` (models.py).  Validated before calling this function
      — pass an empty list rather than None when no surprise is provided.

    CLAWP-112-001: ``event`` in {"task_done", "task_blocked"} carries
    ``predictions.prediction_id`` at the top level (``None`` for a task whose
    predictions were never registered — pre-dates this field, or genuinely has
    no predictions). A record with no ``prediction_id`` reads as ``legacy``
    per ``resolve_prediction_registration``.

    CLAWP-111 — ``kind``: the closing task's ``Task.kind``. Recorded only
    when it's not the ("build") default, so existing reflection events and
    consumers keep their current shape.

    CLAWP-112-003 — ``miss_category``: single-pick root cause from
    ``MISS_CATEGORIES`` (models.py), validated by the caller; ``None`` when not
    given (legacy events carry no value, and are never backfilled). Orthogonal
    to ``surprise_taxonomy``; both may be set on the same event.
    """
    deltas = _compute_deltas(predictions, actuals)

    record: dict[str, Any] = {
        "event": event,
        "task_id": task_id,
        "project_id": project_id,
        "prediction_id": predictions.prediction_id,
        "agent_profile": agent_profile,
        "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "predictions": predictions.to_dict(),
        "actuals": actuals.to_dict(),
        "deltas": deltas,
        "note": note,
        "meta_reflection": meta_reflection,
        "process_lesson": process_lesson,
        "surprise_taxonomy": surprise_taxonomy if surprise_taxonomy is not None else [],
        "miss_category": miss_category,
    }
    if kind and kind != "build":
        record["kind"] = kind

    ref_dir = _reflections_dir(portfolio_root)
    ref_file = ref_dir / f"{task_id}.jsonl"
    with open(ref_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")

    return ref_file


# ---------------------------------------------------------------------------
# CLAWP-040 — calibration consumers: aggregate the corpus (summarize) and
# apply the learned ratio to deflate/inflate a new estimate (suggest).
#
# This closes the loop the corpus was built for: predictions + actuals +
# deltas have been recorded since Phase 1, but nothing read them back. The
# load-bearing number is the duration ratio = actual / predicted: <1 means
# the estimate was inflated (the "Claude says days, ships in hours" bias),
# >1 means it was optimistic. Pure arithmetic over the JSONL — no model call.
# ---------------------------------------------------------------------------


def _iter_done_events(portfolio_root: Path, project_id: str | None = None):
    """Yield the latest non-voided ``task_done`` record per (file, project).

    Reflection files are keyed by ``task_id`` alone, so when two projects
    share a task_id (e.g. both have ``TEST-001``) they write to the SAME
    JSONL file. We therefore key per (project_id, file) — the latest
    ``task_done`` for each project_id within a file is kept, so a cross-
    project summary (``project_id=None``) doesn't silently drop one project
    because its record came earlier in the file (codex round-1 P2 fix).

    Void handling: an UNSCOPED void event (no ``project_id``) drops the
    entire file. A SCOPED void event drops only that project's record
    within the file. When the caller passes ``project_id``, only that
    project's records are considered.
    """
    ref_dir = _reflections_dir_ro(portfolio_root)
    if not ref_dir.exists():
        return
    for ref_file in ref_dir.glob("*.jsonl"):
        try:
            text = ref_file.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        per_project: dict[str | None, dict] = {}  # latest done per project_id
        voided_projects: set[str | None] = set()
        unscoped_void = False
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            evt = rec.get("event")
            if evt == "void":
                rec_proj = rec.get("project_id")
                if rec_proj is None:
                    unscoped_void = True
                else:
                    voided_projects.add(rec_proj)
                continue
            if evt != "task_done":
                continue
            rec_proj = rec.get("project_id")
            if project_id is not None and rec_proj != project_id:
                continue
            per_project[rec_proj] = rec  # latest wins per project
        if unscoped_void:
            continue  # entire file voided
        for proj, rec in per_project.items():
            if proj in voided_projects:
                continue
            yield rec


def _parse_ts(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (``Z`` ok) to an aware datetime, else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _actuals_from_dict(data: dict[str, Any]) -> Actuals:
    complexity = None
    if c := data.get("complexity"):
        try:
            complexity = TaskComplexity(c)
        except ValueError:
            pass
    return Actuals(
        duration_min=data.get("duration_min"),
        complexity=complexity,
        files_changed=data.get("files_changed"),
        files_touched=data.get("files_touched") or [],
        iterations=data.get("iterations"),
        active_min=data.get("active_min"),
    )


_KNOWN_EVENTS = (
    "task_done", "task_blocked", "void", "prediction_registered",
    "prediction_revised", "iteration_event",
)


def load_calibration_rows(
    portfolio_root: Path,
    project_id: str | None = None,
    include_decisions: bool = False,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build the rows + closure ledger that ``calibration.compute_calibration`` scores.

    CLAWP-112-004. Same per-(file, project) keying and void semantics as
    ``_iter_done_events`` (an unscoped void drops the file, a scoped void drops
    that project). Per project the latest ``task_done`` is the outcome.

    Scored snapshot (spec 2.5): the REGISTERED prediction, plus any revision
    stamped at or before the first start (``occurred_at - actuals.duration_min``);
    with no duration the latest revision is used. A done event with no
    ``prediction_id`` is legacy and scores its own embedded predictions. The
    ``held`` outcome is recomputed from that snapshot via ``resolve_axes``.

    Ledger: ``registered`` counts distinct prediction ids (registered events
    plus any id a done event carries), ``resolved`` the non-voided done events
    with an id, ``voided`` the ids of voided tasks, ``legacy_resolved`` done
    events with no id (counted apart, not in the closure rate).

    CLAWP-112-005: ``registered_30d`` / ``resolved_30d`` / ``voided_30d`` are
    the same counts restricted to ids whose timestamp (``registered_at``, else
    the done event's ``occurred_at``) falls in the 30 days up to ``now``
    (default: current time); an id with no parseable timestamp is not in the
    window. Spec 2.3 rolling closure.
    """
    rows: list[dict[str, Any]] = []
    ledger: dict[str, Any] = {
        "registered": 0, "resolved": 0, "voided": 0, "legacy_resolved": 0,
        "registered_30d": 0, "resolved_30d": 0, "voided_30d": 0,
        "malformed_lines": 0, "non_object": 0, "unknown_events": 0,
        "skipped_rows": [],
    }
    now = now or datetime.now(timezone.utc)
    window_start = now - timedelta(days=30)
    ref_dir = _reflections_dir_ro(portfolio_root)
    if not ref_dir.exists():
        return rows, ledger
    for ref_file in sorted(ref_dir.glob("*.jsonl")):
        try:
            text = ref_file.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        states: dict[str | None, dict[str, Any]] = {}
        voided_projects: set[str | None] = set()
        unscoped_void = False
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                ledger["malformed_lines"] += 1
                continue
            if not isinstance(rec, dict):
                ledger["non_object"] += 1
                continue
            evt = rec.get("event")
            proj = rec.get("project_id")
            pid = rec.get("prediction_id")
            if project_id is not None and isinstance(proj, str) and proj != project_id:
                continue  # another project's record: out of scope, never counted
            if not isinstance(evt, str) or evt not in _KNOWN_EVENTS:
                ledger["unknown_events"] += 1
                continue
            if not (proj is None or isinstance(proj, str)) or not (
                pid is None or isinstance(pid, str)
            ):
                # An unhashable or non-string id cannot key a ledger entry.
                ledger["malformed_lines"] += 1
                continue
            if evt == "void":
                if proj is None:
                    unscoped_void = True
                else:
                    voided_projects.add(proj)
                continue
            if project_id is not None and proj != project_id:
                continue
            st = states.setdefault(
                proj, {"registered": {}, "registered_at": {}, "revisions": {}, "done": None}
            )
            snap = rec.get("predictions")
            if evt == "prediction_registered":
                if pid and isinstance(snap, dict):
                    st["registered"].setdefault(pid, snap)
                    st["registered_at"].setdefault(pid, _parse_ts(rec.get("registered_at")))
            elif evt == "prediction_revised":
                if pid and isinstance(snap, dict):
                    st["revisions"].setdefault(pid, []).append(
                        (_parse_ts(rec.get("revised_at")), snap)
                    )
            elif evt == "task_done":
                st["done"] = rec
        for proj, st in states.items():
            done = st["done"]
            done_pid = done.get("prediction_id") if done else None
            ids = set(st["registered"]) | ({done_pid} if done_pid else set())
            ledger["registered"] += len(ids)
            done_at = _parse_ts(done.get("occurred_at")) if done else None
            in_window = 0
            for i in ids:
                ts = st["registered_at"].get(i) or done_at
                if ts is not None and window_start <= ts <= now:
                    in_window += 1
            if unscoped_void or proj in voided_projects:
                # Voided work is cancelled: counted only in voided(_30d), never
                # in registered_30d, so it cannot sit in the window denominator
                # without a matching resolution.
                ledger["voided"] += len(ids)
                ledger["voided_30d"] += in_window
                continue
            ledger["registered_30d"] += in_window
            if done is None:
                continue
            if done_pid:
                ledger["resolved"] += 1
                if done_pid in ids and in_window:
                    ts = st["registered_at"].get(done_pid) or done_at
                    if ts is not None and window_start <= ts <= now:
                        ledger["resolved_30d"] += 1
            else:
                ledger["legacy_resolved"] += 1
            try:
                rows.append(
                    _calibration_row(done, st, ref_file.stem, proj, include_decisions)
                )
            except (ValueError, TypeError) as exc:
                # CLAWP-164: one unparseable row (e.g. an unquoted-colon
                # success_criterion) must not abort the corpus. Recorded, never
                # silent: the scorecard lists every skipped row.
                ledger["skipped_rows"].append({
                    "project": proj or "",
                    "task_id": done.get("task_id") or ref_file.stem,
                    "reason": f"{type(exc).__name__}: {exc}",
                })
    return rows, ledger


def metareflection_nudge(
    portfolio_root: Path,
    project_id: str | None,
    now: datetime | None = None,
) -> str | None:
    """One-line metareflection nudge for ``project_id``, or None (CLAWP-112-005).

    Fail-open by design: any failure reading or scoring the ledger yields None
    so the hook / state-change paths that call this never change behaviour.
    """
    try:
        from clawpm.calibration import compute_calibration, render_metareflection_nudge

        rows, ledger = load_calibration_rows(portfolio_root, project_id, now=now)
        block = compute_calibration(rows, ledger, now=now)
        line = render_metareflection_nudge(block["metareflection_due"])
        skipped = len(ledger.get("skipped_rows") or [])
        if line and skipped:
            line += f" ({skipped} rows skipped: run reflect scorecard)"
        return line
    except Exception:
        return None


def _calibration_row(
    done: dict[str, Any],
    state: dict[str, Any],
    file_stem: str,
    project: str | None,
    include_decisions: bool,
) -> dict[str, Any]:
    pid = done.get("prediction_id")
    actuals = _actuals_from_dict(done.get("actuals") or {})
    occurred = _parse_ts(done.get("occurred_at"))
    preds = Predictions.from_dict(done.get("predictions") or {})
    if pid and pid in state["registered"]:
        snap = state["registered"][pid]
        first_start = None
        if occurred is not None and actuals.duration_min is not None:
            first_start = occurred - timedelta(minutes=actuals.duration_min)
        for ts, rev in state["revisions"].get(pid, []):
            if first_start is None or (ts is not None and ts <= first_start):
                snap = rev
        preds = Predictions.from_dict(snap)
    deltas = _compute_deltas(preds, actuals)
    axes = resolve_axes(
        preds, actuals, deltas, kind=None if include_decisions else done.get("kind")
    )
    ratio = None
    if axes["duration"] != "unresolvable":
        actual_val, _src = _actual_duration_and_source(actuals.to_dict())
        ratio = actual_val / preds.duration_min
    return {
        "project_id": project or "",
        "task_id": done.get("task_id") or file_stem,
        "occurred_at": occurred,
        "confidence": preds.confidence,
        "held": axes["held"],
        "duration_ratio": ratio,
        "complexity": preds.complexity.value if preds.complexity else None,
        "agent_profile": done.get("agent_profile"),
        "miss_category": done.get("miss_category"),
        "legacy": not pid,
    }


def _actual_duration_and_source(actuals: dict) -> tuple["int | float | None", "str | None"]:
    """Pick the actual-duration value to score against, and say which it was.

    CLAWP-112-002: ``active_min`` (work_log-derived) is preferred over the
    wall-clock ``duration_min`` whenever it is present, since a task parked
    for days between log entries otherwise scores a wildly inflated ratio.
    Returns ``(None, None)`` when neither is set.
    """
    active = actuals.get("active_min")
    if active is not None:
        return active, "active"
    wall = actuals.get("duration_min")
    if wall is not None:
        return wall, "wallclock"
    return None, None


def _duration_ratio_and_source(rec: dict) -> tuple["float | None", "str | None"]:
    """actual/predicted duration for a done record, and which actual it used.

    Always recomputed from ``predictions``/``actuals`` (not the ``deltas``
    ``duration_ratio`` written at event time, which is wall-clock-only) so
    ``active_min`` — added to ``actuals`` after older events were written —
    is picked up wherever it is present without a corpus rewrite.

    Codex round-7 P2: a zero/negative ratio (e.g. a task started + completed
    within the same minute → ``duration_min == 0``) is treated as noise, not
    signal, and excluded. Including it would (a) pull bucket medians toward 0
    and (b) crash ``_interpret_ratio`` with a divide-by-zero when converting
    the inverse for the "Nx faster" message.
    """
    preds = rec.get("predictions") or {}
    acts = rec.get("actuals") or {}
    p = preds.get("duration_min")
    actual_val, source = _actual_duration_and_source(acts)
    if not p or not actual_val:
        return None, None
    ratio = round(actual_val / p, 4)
    if ratio <= 0:
        return None, None
    return ratio, source


def _bucket_stats(ratios: list[float]) -> dict:
    if not ratios:
        return {"n": 0, "median_ratio": None, "mean_ratio": None}
    return {
        "n": len(ratios),
        # Spec 2.3 bias: exp(median(ln r)), one formula shared with calibration.
        "median_ratio": round(_median_factor(ratios), 4),
        "mean_ratio": round(statistics.fmean(ratios), 4),
    }


def _interpret_ratio(median_ratio: float | None) -> str:
    if median_ratio is None:
        return "No usable predicted-vs-actual duration pairs yet."
    # Defensive guard: _duration_ratio_and_source already excludes zero
    # ratios, but keep this branch so a malformed corpus row can't crash
    # the command.
    if median_ratio <= 0:
        return (
            f"Median actual/predicted = {median_ratio}: non-positive — likely "
            f"zero-duration actuals slipped through; check work_log timestamps."
        )
    if median_ratio < 1:
        return (
            f"Median actual/predicted = {median_ratio}: tasks finish ~"
            f"{round(1 / median_ratio, 1)}x FASTER than predicted "
            f"(estimates are inflated — deflate future durations)."
        )
    if median_ratio > 1:
        return (
            f"Median actual/predicted = {median_ratio}: tasks take ~"
            f"{median_ratio}x LONGER than predicted (estimates optimistic)."
        )
    return "Median actual/predicted = 1.0: well calibrated."


def summarize_calibration(
    portfolio_root: Path,
    project_id: str | None = None,
    include_decisions: bool = False,
    now: datetime | None = None,
    with_calibration: bool = True,
) -> dict:
    """Aggregate predicted-vs-actual duration ratios across the corpus.

    Buckets by complexity, operator confidence, and agent_profile (CLAWP-038).
    Rows whose duration ratio can't be computed (missing/zero predicted or
    actual) are counted as ``dirty_flagged`` and excluded from the stats so
    they don't poison the ratio. ``project_id=None`` aggregates all projects.

    CLAWP-112-004: the result also carries ``calibration`` (spec 2.3), scored
    from the registered prediction snapshots. ``include_decisions`` scores
    ``kind: decision`` tasks on the duration axis too (excluded by default).
    ``with_calibration=False`` skips that second corpus read.
    """
    done = list(_iter_done_events(portfolio_root, project_id))
    usable: list[float] = []
    dirty = 0
    by_complexity: dict[str, list[float]] = {}
    by_confidence: dict[str, list[float]] = {}
    by_profile: dict[str, list[float]] = {}
    source_counts = {"active": 0, "wallclock": 0}

    for rec in done:
        r, source = _duration_ratio_and_source(rec)
        if r is None:
            dirty += 1
            continue
        preds = rec.get("predictions") or {}
        usable.append(r)
        if source in source_counts:
            source_counts[source] += 1
        cx = preds.get("complexity") or "unknown"
        cf = preds.get("confidence")
        cf_key = str(cf) if cf is not None else "unset"
        ap = rec.get("agent_profile") or "unspecified"
        by_complexity.setdefault(cx, []).append(r)
        by_confidence.setdefault(cf_key, []).append(r)
        by_profile.setdefault(ap, []).append(r)

    overall = _bucket_stats(usable)
    # CLAWP-112-002 — which actual-duration source dominated this corpus:
    # "active" (active_min, work_log-derived) whenever it was used for at
    # least as many usable rows as wallclock (ties favour the honest signal),
    # "wallclock" when the corpus is wallclock-only, None when nothing was
    # usable at all. duration_source_counts gives the exact split.
    if source_counts["active"] >= source_counts["wallclock"] and source_counts["active"] > 0:
        duration_source = "active"
    elif source_counts["wallclock"] > 0:
        duration_source = "wallclock"
    else:
        duration_source = None
    result = {
        "project_id": project_id or "ALL",
        "total_done": len(done),
        "with_usable_duration": len(usable),
        "dirty_flagged": dirty,
        "overall": overall,
        "duration_source": duration_source,
        "duration_source_counts": source_counts,
        "by_complexity": {
            k: _bucket_stats(v) for k, v in sorted(by_complexity.items())
        },
        "by_confidence": {
            k: _bucket_stats(v) for k, v in sorted(by_confidence.items())
        },
        "by_agent_profile": {
            k: _bucket_stats(v) for k, v in sorted(by_profile.items())
        },
        "interpretation": _interpret_ratio(overall["median_ratio"]),
    }
    if with_calibration:
        from .calibration import compute_calibration

        rows, ledger = load_calibration_rows(
            portfolio_root, project_id, include_decisions, now=now
        )
        result["calibration"] = compute_calibration(rows, ledger, now=now)
    return result


def suggest_duration(
    portfolio_root: Path,
    complexity: str | None = None,
    confidence: int | None = None,
    agent_profile: str | None = None,
    predicted_min: int | None = None,
    project_id: str | None = None,
    min_bucket: int = 5,
) -> dict:
    """Suggest a calibrated duration by deflating ``predicted_min`` by the
    learned ratio for the most specific bucket with enough data.

    Selection: the ``complexity`` bucket if it has >= ``min_bucket`` samples,
    else the global ratio (``fell_back_to_global=True``). Deterministic — no
    model call. ``calibrated_duration_min`` is only returned when a predicted
    duration is supplied and a ratio exists.
    """
    summary = summarize_calibration(portfolio_root, project_id, with_calibration=False)

    chosen = summary["overall"]
    chosen_key = "global"
    if complexity:
        b = summary["by_complexity"].get(complexity)
        if b and b["n"] >= min_bucket:
            chosen, chosen_key = b, f"complexity={complexity}"

    ratio = chosen["median_ratio"]
    result: dict = {
        "bucket": chosen_key,
        "n": chosen["n"],
        "median_ratio": ratio,
        "fell_back_to_global": chosen_key == "global",
        "min_bucket": min_bucket,
        "confidence": confidence,
        "agent_profile": agent_profile,
        "interpretation": _interpret_ratio(ratio),
    }
    if predicted_min is not None and ratio is not None:
        result["predicted_duration_min"] = predicted_min
        result["calibrated_duration_min"] = int(round(predicted_min * ratio))
    elif predicted_min is not None:
        # No corpus signal yet — echo the estimate unchanged so callers
        # always get a usable number.
        result["predicted_duration_min"] = predicted_min
        result["calibrated_duration_min"] = predicted_min
    return result
