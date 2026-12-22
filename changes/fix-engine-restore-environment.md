### Fixed

- **An in-process engine call runs with `.env` loading by libraries switched off, and leaves
  `os.environ` as it found it.**
  - Every `fluid_build.engine` call (`validate`, `plan`, `apply`, `diff`, `publish`, `bundle`,
    `verify`, `policy_apply`, `generate_artifacts`, `validate_artifacts` and `schedule_sync`)
    sets python-dotenv's `PYTHON_DOTENV_DISABLED` switch from its first line, as the command line
    does, so a library a stage runs, such as dbt or litellm, does not load a project's `.env`
    without the filter for protected names. A value the operator exported for the switch is kept.
  - It also takes a snapshot of `os.environ` before it runs and puts it back when it ends, also
    when it raises: names the call added are removed, and names it changed or removed are put
    back. The switch, and what the credential store recorded about the project files it read, are
    put back with it. A name a stage loads from the `.env` of the working directory does not stay
    in the host process.
  - The store token that `fluid ship` hands a stage (`FLUID_VAULT_SHIP_TOKEN_FD`,
    `FLUID_VAULT_SHIP_TOKEN`) is read once and taken out of the environment on purpose; the
    restore does not put those two names back.
  - A stage that stops being awaited because of a timeout or a cancelled task keeps running in its
    thread and puts the environment back when it ends; `publish` puts it back when it is
    cancelled. The lock around engine calls serialises engine calls only, so a change a host thread
    or task makes to `os.environ` while a call runs can be undone. The engine documentation says
    so.

### Upgrade notes

- A program that embeds the engine and relied on a name, or the switch `PYTHON_DOTENV_DISABLED`,
  staying in `os.environ` after a call now sets it itself, between engine calls.
  While an engine call runs, python-dotenv's `load_dotenv` does nothing in the whole process (unless
  the host exported the switch with a value that leaves loading on), so a
  host that loads its own `.env` does it between calls. The command line is not affected: each
  command runs in its own process.
