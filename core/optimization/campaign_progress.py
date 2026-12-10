"""Checkpoint initialization queues and pending points for both BO workflows."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile

import dill as pickle
import numpy as np
import pandas as pd

from core.campaigns.variables import coerce_value, is_categorical, variable_domains
from core.optimization.initial_design import augmented_lhs_with_reuse, gap_aware_initial_points


def _point(values, domains):
    if not isinstance(values, (list, tuple)) or len(values) != len(domains):
        raise ValueError("Saved pending/initial point has the wrong number of variables.")
    point = []
    for value, domain in zip(values, domains):
        if isinstance(value, bool):
            raise ValueError("Saved experiment points cannot contain boolean values.")
        value = coerce_value(value, domain)
        if not is_categorical(domain) and not domain[0] <= value <= domain[1]:
            raise ValueError("Saved pending/initial point is outside the campaign bounds.")
        point.append(value)
    return point


def _same(left, right):
    return len(left) == len(right) and all(
        a == b if isinstance(a, str) or isinstance(b, str) else math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=1e-12)
        for a, b in zip(left, right))


def initialization_state(queue, target, observations):
    target, observations = int(target), int(observations)
    if target < 0 or observations < 0 or len(queue) != max(0, target - observations):
        raise ValueError("Initialization queue does not match the saved observation count.")
    return {
        "version": 1, "planned_observations": target,
        "completed_observations": min(target, observations),
        "checkpoint_observations": observations,
        "remaining_points": [list(point) for point in queue],
    }


def restore_progress(metadata, variables, completed_points, pending=None, saved_optimizer=None):
    """Restore an exact new queue, or fill a legacy run's missing design.

    Reused observations count toward initialization, as on a fresh campaign.
    The pending initial point remains the queue head until successful completion.
    A stale pending record from an already saved result is ignored.
    """
    target = int(metadata.get("initial_experiments", 5))
    if target < 0:
        raise ValueError("Saved initialization count cannot be negative.")
    completed = len(completed_points)
    if saved_optimizer is not None:
        history = getattr(saved_optimizer, "x_iters", None)
        if history is None:
            history = getattr(saved_optimizer, "Xi", None)
        if history is None or len(history) != completed or any(
                not _same(saved, point) for saved, point in zip(history, completed_points)):
            raise ValueError("Saved optimizer and experiment results disagree; restore a consistent checkpoint.")
    missing = max(0, target - completed)
    domains = variable_domains(variables)
    state = metadata.get("initialization_state")
    recovered = state is None and missing > 0
    if state is not None:
        if state.get("version") != 1 or int(state["planned_observations"]) != target:
            raise ValueError("Unsupported or inconsistent saved initialization state.")
        previous_count = int(state["checkpoint_observations"])
        if previous_count > completed:
            raise ValueError("Initialization checkpoint is ahead of the saved experiment results.")
        queue = [_point(point, domains) for point in state["remaining_points"]]
        # If results reached disk before metadata, consume only matching initial
        # points; never silently skip an unmatched planned experiment.
        for observed in completed_points[previous_count:]:
            if queue:
                if not _same(queue[0], observed):
                    raise ValueError("Saved results and initialization queue disagree; checkpoint needs review.")
                queue.pop(0)
        if len(queue) != missing:
            raise ValueError("Saved initialization queue is incomplete or inconsistent.")
    else:
        queue = []

    pending_point = None
    if pending is not None:
        if isinstance(pending, dict):
            if pending.get("version") != 1 or pending.get("phase") not in ("initialization", "optimization"):
                raise ValueError("Unsupported pending experiment state.")
            count = int(pending["completed_experiments"])
            if count > completed:
                raise ValueError("Pending experiment is ahead of the saved results.")
            if count == completed:
                pending_point = _point(pending["point"], domains)
                if (pending["phase"] == "initialization") != (missing > 0):
                    raise ValueError("Pending experiment phase disagrees with initialization progress.")
        elif isinstance(pending, list):
            # Legacy single-objective checkpoints stored only the next point.
            pending_point = _point(pending, domains)
            if missing and completed_points and _same(pending_point, completed_points[-1]):
                pending_point = None
        else:
            raise ValueError("Invalid pending experiment file.")

    if state is None and missing:
        if pending_point is not None:
            queue.append(pending_point)
        existing = [list(point) for point in completed_points] + queue
        rng = np.random.default_rng(int(metadata.get("random_seed", 42)))
        if metadata.get("init_strategy", "Random") == "LHS":
            generated = augmented_lhs_with_reuse(domains, target, rng, reused_points=existing, trials=30)
        else:
            generated = gap_aware_initial_points(domains, missing - len(queue), rng,
                                                 existing_points=existing, method="Random", pool_factor=30)
        queue.extend(generated)
        if len(queue) != missing:
            raise ValueError("Could not recover the remaining initialization design.")
    if queue and pending_point is not None and not _same(queue[0], pending_point):
        raise ValueError("Pending initialization point does not match the remaining queue.")
    return {"initial_queue": queue, "pending_next_params": pending_point,
            "recovered_initialization": recovered}


def read_pending(run_path):
    path = Path(run_path) / "pending_next_params.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def next_point(queue, pending, suggest):
    if queue:
        if pending is not None and not _same(queue[0], pending):
            raise ValueError("Pending point disagrees with initialization queue.")
        return list(queue[0]), True
    return (list(pending) if pending is not None else list(suggest())), False


def complete_point(queue, point, initializing):
    if initializing:
        if not queue or not _same(queue[0], point):
            raise ValueError("Completed point disagrees with initialization queue.")
        queue.pop(0)


def _atomic_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".checkpoint_", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_pending(run_path, point, initializing, completed, optimizer=None):
    payload = {"version": 1, "point": list(point), "phase": "initialization" if initializing else "optimization",
               "completed_experiments": int(completed)}
    payload_bytes = json.dumps(payload, allow_nan=False).encode("utf-8")
    if optimizer is not None:
        # Asking can advance RNG/cache state even before observing a result.
        _atomic_bytes(Path(run_path) / "optimizer.pkl", pickle.dumps(optimizer))
    _atomic_bytes(Path(run_path) / "pending_next_params.json", payload_bytes)


def save_checkpoint(run_path, rows, optimizer, metadata, queue, *, clear_pending=False):
    """Write results/model before committing their initialization state metadata."""
    metadata = dict(metadata)
    metadata["initialization_state"] = initialization_state(queue, metadata["initial_experiments"], len(rows))
    frame = pd.DataFrame(rows)
    if frame.empty:
        columns = ["Experiment #", "Timestamp"] + [
            variable["name"] if isinstance(variable, dict) else variable[0] for variable in metadata["variables"]]
        columns += metadata.get("objectives", [metadata.get("response", "Measurement")])
        frame = pd.DataFrame(columns=list(dict.fromkeys(columns)))
    # Serialize before replacing any artifact, so serialization errors cannot
    # commit only a subset. Each individual file is replaced atomically.
    csv_bytes = frame.to_csv(index=False).encode("utf-8")
    model_bytes = pickle.dumps(optimizer)
    metadata_bytes = json.dumps(_json_safe(metadata), indent=4, allow_nan=False).encode("utf-8")
    run_path = Path(run_path)
    _atomic_bytes(run_path / "experiment_data.csv", csv_bytes)
    _atomic_bytes(run_path / "optimizer.pkl", model_bytes)
    _atomic_bytes(run_path / "metadata.json", metadata_bytes)
    if clear_pending:
        (run_path / "pending_next_params.json").unlink(missing_ok=True)
    return metadata


def _json_safe(value):
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.generic):
        value = value.item()
    return None if isinstance(value, float) and not math.isfinite(value) else value
