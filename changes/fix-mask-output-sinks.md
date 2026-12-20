### Fixed

- **Text and documents that `fluid` prints or writes mask registered values and `key=value`
  secrets in their strings,** as the console masks what it prints. This covers:
  - the message, details, fix and suggestions of an error (`FluidCLIError` and the actionable
    error), and `cprint` of an exception, mapping, list, tuple, bytes or path, with its `sep` and
    `end`;
  - the JSON of `fluid doctor --json`, `--env` and `--scope`, `agents list` and `show`, `stats`,
    `datamesh-manager` (list, list-contracts, get-contract and status), `ai test`, `runs`
    (status, diff, logs, verify-release, receipt and deploy), `secrets`, `marketplace search`, and
    `market --format json` on stdout and in its `--output` file (a JSON document that was masked
    is written as indented JSON; `datamesh-manager get-contract` prints a masked copy of the
    contract, so a string under a credential-named key, a `${VAR}` placeholder included, reads
    `***REDACTED***` in it);
  - text printed through Rich consoles: the `doctor` store and secrets tables, the `apply`
    orchestration lines, the `forge` engine lines, the `publish` results table, `marketplace`
    messages, and the error lines of `init`, `ide`, `workspace`, `import` and `auth`;
  - text written straight to a stream: the error lines of `bundle` and `split`, every line of
    `ship --explain`, the
    preview panel, `odcs` and `odps_standard`, and the group keys of the `stats` and `agents`
    text views;
  - the `docs_url` of a `forge.error` event.
- **Log records and tracebacks are masked on every handler `fluid` adds.** The stderr handler of
  `fluid bundle --out -`, the stage log that the engine returns as `stderr`, and the access and
  error logs of the HTTP MCP server (a query string is masked one `name=value` pair at a time)
  carry the redacting filter. The filter also masks the template of a record that has arguments,
  `log_safe` masks the values inside `extra`, and the verbose tracebacks of `publish`, `export`,
  `generate schedule` and `generate speed-transformation` print masked text.
- **Text built from child output and the records `fluid` keeps are masked.** The message of a
  state migration error, the error of a deployment and its saved record, and the payload of a
  copilot audit event (file, store copy and webhook copy) are masked, as are the Meltano
  `tap_discover_stderr.log` and `target_stderr.log` files, which are written with mode `0600`.
  The apply reports and state file, the receipts of `forge`, `init` and `demo`, the contract
  that `marketplace instantiate` prints, the `stderr` and error text of the results the engine
  returns, the error text of the acquisition runners, and the validator and refusal messages of
  the IDE server are masked. The
  git remote URL in an attestation and in the observability record is recorded without its
  userinfo, query and fragment.
- **The structured masker masks a string under a credential-named key** (`password`, `token`,
  `client_secret` and the like) and each string of a list under such a key, and the template of a log record is masked between its
  placeholders. The access log of the HTTP MCP server masks percent-encoded parameter names.
- **`fluid marketplace instantiate --output` writes the contract as rendered,** so its
  `{{ secret.* }}`, `{{ env.* }}` and `${VAR}` references stay, and **`fluid market --format json`
  writes one unwrapped, valid JSON document to stdout.**
- **The generated Airflow, Prefect and Dagster tasks log the names of their parameters,** not their
  values. The values stay in the generated file.
- **An unrecognised `FLUID_STORE_BACKEND` is quoted as written** in the `backend` and `status`
  fields of `store_backend`, and a URL store location is shown as written with its password
  masked.

### Upgrade notes

- A string in these outputs that holds a value the process knows as a secret, a `key=value`
  secret, a password in a URL or a token-shaped value reads `***REDACTED***` in its place, and so
  does a string under a credential-named key (`password`, `api_key`, `client_secret`, `secret_id`
  and the like; a key that names a thing, such as `credential_store`, `token_url`, `secret_name`
  or `token_id`, keeps its value, and a URL under it keeps its host with the password masked).
  Numbers, ids and every other value are unchanged. A registered value of fewer than 6 characters
  is not masked, as in the console's output. The apply state file and the deployment record keep
  such a short value; the audit trail, the receipt inputs and the state migration messages mask it.
- `StageResult.stdout` of the library engine is returned as the stage wrote it, so
  `engine.bundle()` to stdout returns the bundled contract with its references; `stderr`, the
  captured log text and the error text of a stage are masked.
- A log record that has arguments has the literal parts of its message masked as well, and a
  record that a handler of `fluid` filters is changed in place for the handlers that run after it.
  `marketplace info --show-template` shows a masked template.
- The `error` and `logs` of a `DeploymentResult` hold the masked text. The exception objects, the
  `TofuResult` output and the dictionary that `run_ai_test` returns keep their raw values.
- The log line of a generated Airflow, Prefect or Dagster task shows the parameter names, not
  their values. Regenerate a DAG to pick this up.
- The Meltano stderr log files are replaced with a `0600` file on each run.
