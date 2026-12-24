### Security

- **The records of a run are not written through a link that leads outside the project.** The cost
  receipt, the checkpoints and the enrichment below `.fluid/agents`, and `.fluid/forge-receipt.json`,
  now follow the rule for forge's other files: a link that stays in the project is followed, one
  that leads outside is not, and a link at a file's own name is replaced. `fluid forge data-model
  from-ddl`, `from-intent` and `from-source` stop with `output_path_leads_outside` before they
  start, and `fluid agents prune` moves or deletes nothing behind such a link.

### Upgrade notes

- A project whose `.fluid` or `.fluid/agents` is a link to a folder outside it is now refused by these
  commands. Move the runs into the project's own `.fluid/agents` and remove the link, or point the
  link at a folder inside the project. To keep the records in another place, set
  `FLUID_WORKSPACE_ROOT` to the folder whose `.fluid` should hold them.
