### Fixed

- **An import no longer writes over a file you have worked on.** `fluid import` with singer,
  meltano, dlt, dbt, airbyte, schema-registry or a plugin, `fluid import` over a folder,
  `fluid odcs import`, `fluid odps import`, `fluid forge data-model from-ddl`, `from-intent` and
  `from-source`, `fluid init --discover`, `fluid product-new` and
  `fluid market --blueprint-id <id> --instantiate --output` replaced an existing contract, and the files
  beside it, without a word. Now they stop, exit 1, name the file and write nothing. `--force`
  overwrites and says what it replaced. A file that already holds what the command would write
  stops nothing.
- With a model or a metadata catalog, `fluid forge data-model` stops before it asks when the
  contract or a file beside it is there. A file in the way in the folder of `--emit-ddl-dir` or
  `--emit-dimensional-variants` is found only after the answer.
- `fluid forge --template` and `fluid forge --offline` stop when the contract, or for a template
  the `README.md`, is there already, as `fluid forge --blank` does. `--dry-run` says so.
- `fluid forge data-model` with a directory as `--output` left two files behind and ended in a
  traceback. It is refused before anything is written, and so is a directory for
  `fluid odcs import` and `fluid odps import`.
- `fluid forge data-model from-source --dry-run` wrote the contract when the source was a
  database. It writes nothing now.
- `fluid import --out` with a directory that exists writes a single contract into it.
- `fluid forge` shows the reason of a refusal, not only its headline and the way on.

### Upgrade notes

- **A pipeline that imports into the same file again and again needs `--force`**, or it stops
  as soon as the source has changed. `fluid import singer`, `meltano`, `dlt` and `dbt` accept
  the flag in 0.55.0 already and ignore it, so you can add it before you upgrade. It is new for
  `fluid import` over a folder, `fluid odcs import`, `fluid odps import`,
  `fluid forge data-model from-ddl`, `from-intent` and `from-source`, `fluid init --discover`,
  `fluid product-new` and `fluid market --instantiate`: add it there with the upgrade. To learn only whether something has changed, `fluid import airflow` and
  `fluid import pyspark` have `--check`, which writes nothing.
- A symbolic link where one of these commands writes is refused, with `--force` too. All but
  `fluid import` with a tool replaced or followed one. Name the file that the link leads to, or
  remove the link where the command chooses the name.
