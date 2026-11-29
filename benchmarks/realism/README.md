# Realism benchmark

How close synthetic rows come to the joint structure of a real table, scored one way for
every method: FLUX's exact profile, its releases under differential privacy, and any other
generator whose rows are scored with the same command. Records are read here, in the
repository's benchmarks, never by the engine.

## What it scores

For each synthetic table, against the rows the profile was taken from:

| Score | What it is |
|---|---|
| `cramerv_gap` | mean over all column pairs of the absolute difference in Cramér's V |
| `mi_gap` | mean over all column pairs of the absolute difference in mutual information (nats) |
| `tvd1`, `tvd2_mean`, `tvd2_p90`, `tvd3_mean` | total variation distance over every column, pair and triple (mean; 90th percentile for pairs) |
| `tstrAuc` | ROC AUC on the held-out rows of a gradient-boosted classifier trained on the synthetic rows |

Every score is formed twice, on two binnings of the number columns:

- `profile`: the edges of the exact profile's `marginalHistogram/1`, the bins the engine draws
  on, so the shape inside a bin does not count;
- `sdmetrics`: ten equal-width bins over the real column's range with open outer edges, as
  SDMetrics forms them (SDMetrics v0.33.1, MIT).

A category has one cell per declared level and one more for a null or any other value. In both
binnings a null is a cell of its own, in the one-, two- and three-way tables alike, so one null
rule holds for every score.

Two references come with every run: `holdout`, the held-out real rows (the floor), and
`independent`, every column drawn on its own from the profiled rows (no joint information). The
closure of a method is the share of the gap between them that it removes:
`(independent - method) / (independent - holdout)`.

## The rule a target is met by

A seed is one independent run of a whole method: a new release for a private profile, a new
draw for every run. A target needs at least five seeds. Its interval is a percentile bootstrap
over the seeds, each method resampled on its own, with both tails widened for few seeds as
Hesterberg gives it ("What Teachers Should Know About the Bootstrap", The American Statistician,
2015): with five seeds it reaches close to the range of the seeds. A `<=` target is met only by
the interval's upper bound, a `>=` target only by its lower bound. The scorecard is the standard
library alone, with a fixed seed, so the same files give the same bytes on any machine.

`targets.json` holds the targets of two milestones, each line with its method, privacy loss,
score, binning and threshold. A development line that checks a change keeps what forge already
does is set from the interval of the commit its `baseline` names, plus the margin given there,
and records the bound it was set from. A line that measures an improvement keeps the value it was
first stated at.

## Run it

From the repository root, in an environment with forge's `[privacy]` extra (it brings
scikit-learn) and, for an `.xls` member, `xlrd` (BSD-3-Clause). The engine can live in its own
environment: pass its `fluxsim` with `--fluxsim`.

```bash
python -m benchmarks.realism fetch --cache ~/.cache/realism
python -m benchmarks.realism run --cache ~/.cache/realism --work /tmp/realism \
    --out /tmp/realism/results.json --methods holdout,independent,flux-exact,flux-aim,flux-mst \
    --seeds 42-46 --jobs-check 4 --fluxsim /path/to/fluxsim
python -m benchmarks.scorecard --milestone private-release-runs \
    --results /tmp/realism/results.json --out card.json --page card.md
python -m benchmarks.scorecard --milestone private-release-runs \
    --results /tmp/realism/results.json --check card.json
```

Every stage runs as a subprocess with one thread for each numeric library (`OMP_NUM_THREADS`,
`MKL_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`, `NUMEXPR_NUM_THREADS` and
`XLA_FLAGS`), and its wall and CPU seconds are recorded beside its scores. `methods.json` holds
the `fluid profile` flags of each method.

To score rows another tool wrote, prepare the table with `run` first, then:

```bash
python -m benchmarks.realism score --work /tmp/realism --table adult --method other \
    --seed 0 --rows other.csv --out other.json \
    --tool-name other --tool-version 1.2 --licence MIT
```

`score` writes a `realism-references/1` file (the table's data digests and the method's one
seed) that the scorecard reads with `--references`. Score each seed to its own file and give the
scorecard every file: the seeds of one method are merged, and a seed given twice is refused.
The three `--tool-*` flags go together and fill the method's `tool` entry.

The results file is rewritten after each table with `"complete": false` and ends with
`"complete": true`; the scorecard refuses a file that is not complete.

`results.schema.json` describes the results file and the reference file the scorecard reads with
`--references`.

## Manifests

`datasets.json` names the development tables: where each archive is fetched, its sha256 and
size cap, the sha256 of each member read, how its rows split into profiled and held-out rows, and
every column's declared domain. `manifest.schema.json` is its format. An archive is kept only
when its digest is the manifest's; members are read by name, never extracted, through a nested
archive or a gzip layer, each read bounded by the bytes it yields. A one-hot group folds into one
category.

A manifest with `"role": "sealed"` is a gate path: give it with `--manifest` and a
`--sealed-log`. Its cache, work directory, results and log must lie outside every git checkout.
Each run appends two lines per table to the log: `started` before the table is prepared (the
run's number, one more than the highest logged for that table) and `scored` once the results file
is written (the same number, the data digests and the digest of the results file). A sealed run
prints no scores. The scorecard decides a sealed line only when every sealed results file of the
table is one the log lists as scored, only while the table's logged run numbers stay within the
targets' budget, over every table the log or the results name, and reports its bound to a coarse
step, after the reusable holdout (Dwork et al., Science, 2015)
and the Ladder leaderboard (Blum and Hardt, ICML 2015).

## Limits

- The run budget counts the runs one sealed log records. A run against a new log path starts the count
  again, so keep one log per gate table for good; the scorecard decides only on files that log lists.
- The scorecard accepts the results file of any one logged run. Choosing among runs is what the budget
  accounts for: each run spends one of the table's runs, whether or not its file is used.
- Lines checked by hand (`attested`) or only reported (`compare`) are shown on the scorecard but sit
  outside its verdict.
- At 20,000 replicates, the interval of five seeds rests on about 19 replicates in each tail. The bound
  is the same on every machine, but coarse; `replicates` in `targets.json` can be raised.
- A sealed bound is printed rounded to the report step with a tolerance of 1e-9, so a bound a hair below
  the threshold can print as the threshold. The verdict is decided on the unrounded bound.

## Tests

The unit tests in `tests/benchmarks/realism/` mock every fetch. The end-to-end test carries the
`benchmark` marker and runs only when `FLUID_FLUXSIM` names a `fluxsim` executable:

```bash
FLUID_FLUXSIM=/path/to/fluxsim python -m pytest tests/benchmarks -m benchmark
```

## Data and credit

The development tables are fetched from the UCI Machine Learning Repository, never committed,
and used under the Creative Commons Attribution 4.0 International licence
(https://creativecommons.org/licenses/by/4.0/):

- Adult: B. Becker and R. Kohavi (1996). UCI Machine Learning Repository.
  https://doi.org/10.24432/C5XW20
- Bank Marketing: S. Moro, P. Rita and P. Cortez (2014). UCI Machine Learning Repository.
  https://doi.org/10.24432/C5K306

The benchmark changes them only as `prepare.py` states: category values are mapped to FLUID enum
levels and Bank Marketing's rows are split 70/30 with a fixed seed.
