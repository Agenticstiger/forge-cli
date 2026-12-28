### Changed

- **The Open Data Product Specification export (4.1 and 4.2) states only what the contract
  says.** It now writes service levels and quality targets for each output, in a definition
  named like the output's data access profile (`default` for the first), with the output
  named in its text. A quality target also names its column. The export names on stderr each
  service level, quality target, date and output it left out, and why, and each required
  value the contract does not state. This includes a `qos` value or a quality rule it has no
  field for, and a `window` or a rule description it does not write.

  Values that are no longer written:

  - `SLA` dimension `updateFrequency`, from a build schedule, from `qos.freshnessSLO` or from
    `metadata.sla.freshness.maxAgeHours`. A schedule says when a build is planned, and a
    freshness objective limits the time since the last write. Neither says how often the data
    is updated.
  - `SLA.freshness.schedule`, and a `maxAgeHours` worked out from a build schedule.
  - `SLA.freshness` and `SLA.availability.target` for a contract with several outputs. They name
    no output, and they stated the first one's values for the whole product. For a contract with
    one output they stay, and `maxAgeHours` is its `qos.freshnessSLO`, as
    [issue 1382](https://github.com/Agenticstiger/forge-cli/issues/1382) asked.
  - A quality objective that was rounded. A target of 99.5 percent was written as 100; it is
    now left out, because an objective is a whole number.
  - The objective 100 of a rule without a `threshold`, for every type but `completeness` and
    `uniqueness`. A `valid_values` rule needs a `threshold` to state a target.
  - The quality target of an `accuracy` rule. Its threshold is a limit on values, not a share
    of rows.
  - The quality target of a rule whose `operator` is not `>=` (`== 1` is the same as `>= 1`).
    An objective is a level to reach, so `<= 0.01` read as a target of 1 percent.
  - The quality target of a rule whose `selector` names no column of the output.
  - `details.created` and `details.updated` set to the day of the export, when the contract
    states no `metadata.created_at` or `metadata.updated_at`.
  - `execution.sla` of a build. It is not a field of the contract and names no output.
  - A quality target of a rule without a `type`, which was written as `validity`.
  - The filler name `data_access` and description `Data access endpoint` of a data access
    profile whose output has no id or description of its own.
  - `details.status` `production` for a `metadata.status` word the export does not know, such as
    `preview` or `experimental`. It is written as `draft`.
  - `details.status` `draft` for a contract whose `lifecycle.state` is `active`, `deprecated` or
    `retired`. It is now `production`, `sunset` or `retired`: the export reads
    `lifecycle.state`, and `metadata.status` only without it.

### Fixed

- **An output named like a secret keeps its profiles.** For a second output called, say,
  `user_credentials`, the export dropped the whole data access profile. Its profiles are now
  named by position (`port2`), and their text names the output.
- **An API output keeps its data access profile.** `binding.format` `http_api` is the port
  type `API` and `grpc_api` is `gRPC`, whatever the location says; `redshift_serverless` and
  `redshift_external_schema` are `SQL`. `binding.location.baseUrl` is written as the
  `accessURL`. ODPS 4.2 dropped such an output before.
- **An availability is no longer rounded up.** `99.99999999999999999%` was written as 100.
- **ODCS `latency` and `frequency` are no longer read as FLUID promises.** `latency` is the
  delay until data is available, not the response time `qos.latencyP95` states, and
  `frequency` is how often data is updated, not the time since the last write
  `qos.freshnessSLO` limits. Both are kept as they came, under `qos.labels` and in the
  verbatim copy, so an ODCS round trip writes them unchanged.
- **`qos.latencyP95` is no longer written to ODCS as `latency`.** It is written as the
  property `latencyP95`, which the import reads back into `qos.latencyP95`.

### Upgrade notes

- **Existing exports change the next time they are written.** An ODPS 4.1 or 4.2 document
  written again from the same contract can lose or change the values listed above. An ODCS
  export of a contract with `qos.latencyP95` writes `latencyP95` in place of `latency`. An ODCS file
  that an earlier version wrote still holds that value as `latency`, and an import now keeps it as a
  label: export the file again from the FLUID contract.
- A definition of `metadata.sla.declarative` named like an output's (`default`) is written
  beside it as `default-2`, not in place of it.
- A consumer that reads `SLA.availability` or `SLA.freshness` from the ODPS document of a
  contract with several outputs finds neither. Read the dimensions under `SLA.declarative`, and
  `qos.freshnessSLO` in the FLUID contract.
- A contract imported from ODCS before this release can hold a `qos.latencyP95` or
  `qos.freshnessSLO` that came from `latency` or `frequency`. Check those values, and keep
  them only where you mean them.
