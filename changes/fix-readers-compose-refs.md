### Fixed

- **`fluid generate ci` stops on a `$ref` that does not resolve.** The error names the ref,
  the file it is written in and its JSON pointer, and no pipeline file is written.
- **`fluid validate` gives the packaging overlay warning for a contract kept in
  fragments.** With `--strict` it fails then, as it does for a single file.
- **`fluid diff --last-applied` reads a contract kept in fragments whole.** A ref that does
  not resolve is reported as `diff_last_applied_invalid`, with the ref, the file and the
  JSON pointer.
- **`fluid product-add` sees an item that lives in a fragment.** It says the item is already
  present and leaves every file as it was.
- **A dbt run record is written under the product that owns the build**, also when the
  build is kept in a fragment.
- **A build that reads another product finds it when that product's `id` comes from a
  `$ref`.**
- **`fluid plan` and `fluid apply` recognise the source contract of a bundle when its `id`
  comes from a fragment**, in the contract or in the overlay.

### Upgrade notes

- `fluid generate ci` now stops on a `$ref` that does not resolve, in the contract or with
  any overlay in `overlays/` or named `<contract>.<env>.yaml`. Before, it wrote a pipeline without the package extras and the
  build id. An overlay file that cannot be read at all is passed over, as before.
- dbt run records of a build kept in a fragment are written under its own product from now
  on. Older records stay where they are.
- `fluid product-add` now fails on a contract that keeps `consumes` or `exposes` in fragments
  and does not compose, whichever `$ref` is the reason: it cannot tell whether the item is
  there.
- A contract with a key written twice is not found as the upstream of a build, and not taken by
  `fluid diff --last-applied`, as every other command refuses it.
