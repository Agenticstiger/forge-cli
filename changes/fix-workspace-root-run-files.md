### Fixed

- **The run id and the agent runs follow `FLUID_WORKSPACE_ROOT`.** The variable names the folder
  that holds `.fluid/`, so that runs of different tenants keep apart. `.fluid/run-id.txt` and
  `.fluid/agents/` ignored it and went into the working directory or beside the contract, and two
  tenants could share one run id. `fluid agents` and `fluid stats` look in the same folder now.

### Upgrade notes

- Only for those who set `FLUID_WORKSPACE_ROOT`: `.fluid/run-id.txt` and `.fluid/agents/` are now
  under that folder, which must be one the command can write to. Nothing moves or deletes the old
  ones: `fluid agents list --root <old folder>` and `fluid stats --root <old folder>` show them. A
  pipeline that is half way through at the upgrade gets a new run id: set `FLUID_RUN_ID` for it.
