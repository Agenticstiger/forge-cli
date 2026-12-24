### Fixed

- **`fluid demo` runs its pipeline.** The run crashed on an internal error, and the demo
  still said "Your data product is ready!" and exited 0. It now writes the two tables of the
  example to `fluid-demo/output/` and lists them at the end. When the pipeline fails, the demo
  shows no success panel, prints the error of `fluid apply` and exits with its code.
- `fluid demo "My Demo"` names the folder it makes, `my-demo`, in its messages. It named
  `My Demo`, and wrote its receipt there.

### Upgrade notes

- `fluid demo` needs DuckDB to run its pipeline and now fails without it, where it exited 0
  before: install it with `pip install 'data-product-forge[local]'`, or pass `--no-run`.
