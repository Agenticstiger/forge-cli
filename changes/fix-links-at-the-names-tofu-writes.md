### Security

- **forge looks at the names OpenTofu writes itself before it runs it.** `fluid apply`, `fluid plan
  --tofu`, `fluid diff` and `fluid verify --state-drift` check them in the workdir
  (`.fluid/iac/...`). A link at a saved plan or at the lock beside a state is removed. A
  link at `terraform.tfstate`, its backups, the state of a workspace, `errored.tfstate`, or a data
  directory that `TF_DATA_DIR` names below the project is followed while it stays in the project;
  one that leads outside stops the run with `output_path_leads_outside`.

### Upgrade notes

- A project that keeps its local state behind a link to a place outside it is now stopped. Put the
  state file itself in the link's place, or keep the whole workdir in another folder with
  `--workspace-dir` and move the file into it.
- A data directory below the project that is a link to a place outside it, such as a shared cache, is
  stopped too: set `TF_DATA_DIR` to the absolute path of that folder.
