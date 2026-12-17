# fluid profile speed benchmark

How long `fluid profile` takes, and how much memory it holds, on tables of known shape and
size, beside what DuckDB needs for the same aggregates. It is the yardstick for work on the
profiler's speed: run it before and after a change, on the same machine.

## Cases

| Case | What runs | Scales (`audit` preset) |
|---|---|---|
| `wide-<rows>` | an output-checked profile of one table of 16 columns: whole numbers, exact decimals, text with nulls, dates, timestamps, a boolean (`wide.fluid.yaml`) | 100,000 and 1,000,000 rows |
| `release-<rows>` | a private release of the six-column `orders` table of `tests/profiler/fixtures/release`, rho 1, keyed on `customer_id`, at most 3 rows per customer | 100,000 and 1,000,000 rows |
| `billing-<accounts>` | an output-checked profile of the five related tables of the billing contract in `tests/profiler/dp/_follow_data.py`, with its rich request (relationship statistics, rank correlations, cliques) | 20,000, 100,000 and 300,000 accounts: about 0.22M, 1.1M and 3.3M rows |
| `billing-release-<accounts>` | the same tables as a private release that follows each account's invoices (at most 3) and each invoice's lines (at most 2) | as above |
| floor | the same aggregate shapes as two DuckDB queries over the largest `wide` table, on one thread and on every core, and the read alone (every value fetched into Python) | 1,000,000 rows |

The `smoke` preset runs each case once at about 20,000 rows. Every table is written by DuckDB
from `hash(i, seed)`, so a scale is the same data on every run, and is written once per work
folder and reused.

## Running it

From the repository root, with the `[privacy]` extra installed for the release cases:

```bash
python -m benchmarks.profiler run --work /tmp/profile-bench --out head.json
python -m benchmarks.profiler reference --head head.json
```

Each run is a fresh `fluid` process. The document records, per run, the wall time, the peak
resident memory of that one process (`os.wait4`), and for an output-checked profile the read,
measure and check seconds `--timings` prints. A private release prints no timings, since they
follow the row count. Run it alone on the machine, with `OMP_NUM_THREADS` and its siblings at 1.
The child runs without `PYTHONDONTWRITEBYTECODE`, so only a first run compiles the package; take
the median of a few runs (`--repeat`), or run once to warm up.

`--case REGEX` (repeatable) runs the cases whose name the expression is found in (`wide-100000$`
for that case alone); `--repeat N` runs each case N times;
`--fluid PATH` times another install on the same tables, such as a base revision's environment.

## Head against base

```bash
python -m benchmarks.profiler run --work W --out base.json --fluid base-env/bin/fluid --repeat 3
python -m benchmarks.profiler run --work W --out head.json --repeat 3
python -m benchmarks.profiler compare --base base.json --head head.json
```

`compare` holds each case to the rule of `scripts/cli_timing_gate.py`: the head's median wall
time and peak memory may be 10 % above the base's, or as much as the base's own spread when that
is larger. A case the base ran that the head lost or failed fails the comparison. `--base` and
`--head` repeat: runs taken in alternating rounds, one file each, pool by case.

`reference.json` holds the numbers of the first full run, with the machine it ran on; `reference`
prints a head beside them as a ratio, which reads only on similar hardware.
