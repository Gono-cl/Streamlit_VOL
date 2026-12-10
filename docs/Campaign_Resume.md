# Resuming initialization and optimization

Both optimization pages save initialization progress with the run. To continue an existing campaign, select it under **Resume from Previous Run** (or the multi-objective equivalent) and click **Load Previous Run**. This loads the accepted observations and optimizer, restores the remaining initialization points, and resumes execution. The existing real/hybrid mode can reconnect hardware and continue experiments when the run is loaded.

**Start Optimization** starts a new execution. **Load Campaign Setup** restores a configuration for a new campaign. Neither is the saved-run resume action.

## What is saved

The run folders remain `resumable_runs/<campaign>/` and `resumable_multiobjective_runs/<campaign>/`. Existing files retain their roles:

| File | Content |
| --- | --- |
| `experiment_data.csv` | Accepted results, including the phase of newly executed experiments |
| `optimizer.pkl` | Optimizer trained on the completed observations |
| `metadata.json` | Campaign configuration and initialization progress |
| `pending_next_params.json` | Active experiment, its phase, and the number of observations preceding it |

The `initialization_state` section in metadata records its format version, planned initialization observations, completed initialization observations, total checkpoint observations and the complete ordered list of remaining initial points. Categorical labels are preserved.

A checkpoint is written before the first optimization experiment, even when there are zero accepted results. The zero-row results CSV has headers and can be loaded. A point is written as pending before experiment execution. Initial points remain in the queue until execution returns successfully and its objective is observed by the optimizer. Results/model/initialization metadata are then saved and the completed pending marker is removed. Individual checkpoint files are replaced atomically.

For example, with 10 initial observations planned and 4 completed, a new-format checkpoint restores the exact remaining 6 points in their saved order. The pending initial point is the head of that queue, not a second copy of the experiment. After the sixth remaining initial point completes, subsequent proposals come from the Bayesian optimizer.

New result rows have `Phase` set to `Initialization` or `Optimization`. Historical rows without that field remain loadable. Reused observations and accepted startup reproducibility seeds count toward the initialization target as before. Periodic sentinel QC runs do not consume initialization points or optimization iterations.

## Interruptions and retries

Stopping, a measurement/hardware error, or restarting the application does not discard the unfinished initialization queue. When execution has not completed successfully, the pending point is retried on resume. This can repeat a physically started but uncompleted experiment; it does not add a duplicate completed observation merely because the pending point was also present at the queue head.

A pending record whose preceding-observation count is older than the saved results is ignored because its result has already reached the checkpoint. Queue entries already represented by newer results are consumed only when their variable values match. Inconsistent progress, invalid categories or pending points outside the saved campaign bounds are reported before the resume action creates a new runner. The loader does not rely on a queue left in memory by another campaign.

The saved optimizer's observation history must also match the saved results. If an interrupted checkpoint write left those files inconsistent, loading reports the mismatch before reconnecting hardware. Restore a consistent checkpoint rather than continuing with missing training observations.

## Older saved campaigns

Older checkpoints did not preserve the full initial design. If accepted observations are fewer than the saved `initial_experiments` target, the loader generates only the missing number of initial points with the saved LHS/Random method and random seed, taking the existing points into account. A valid legacy single-objective pending point is retained as the next initial point, once. A notice explains that the missing design was recovered.

This preserves completed observations and finishes initialization, but cannot recreate the exact order or coordinates of original points that were never saved. Existing observations count toward the target, including observations collected by an older version that entered Bayesian optimization early. If the initialization target is already reached, the loader proceeds to optimization and retains a valid pending optimization point.

The next checkpoint upgrades the campaign to the new progress format. No bulk migration or modification of other saved campaigns is performed.
