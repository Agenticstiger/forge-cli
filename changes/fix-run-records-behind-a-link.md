### Security

- **The records of a run are not written through a link that leads outside the project.** The cost
  receipt, the checkpoints, the enrichment and a rejected draft below `.fluid/agents`, and
  `.fluid/forge-receipt.json`, now follow the rule for forge's other files: a folder link that stays
  in the project is followed, one that leads outside is not, and a link at a file's own name is
  replaced unless it leads to a file in the same folder or below it. `fluid forge data-model
  from-ddl`, `from-intent` and `from-source` with a catalog stop with `output_path_leads_outside`
  before they start, and `fluid agents prune` moves or deletes nothing behind such a link.
- **`fluid forge data-model from-source` with a database writes its contract by the same rule.** An
  output folder that a link leads outside the working folder is refused before the database is asked.

### Fixed

- `fluid forge --refine` puts the original contract back when the agent's version cannot be kept as
  a draft.

### Upgrade notes

- A project whose `.fluid` or `.fluid/agents` is a link to a folder outside it is now refused by these
  `data-model` commands and by `fluid agents prune`. Move the runs into the project's own
  `.fluid/agents` and remove the link, or point the link at a folder inside the project. To keep the
  records in another place, set `FLUID_WORKSPACE_ROOT` to the folder whose `.fluid` should hold them.
- `fluid forge` still runs in such a project, but keeps no cost record and no forge receipt there, and
  says so on stderr. `FLUID_WORKSPACE_ROOT` moves the cost record, not the forge receipt.
