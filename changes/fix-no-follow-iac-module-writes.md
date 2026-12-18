### Security

- The OpenTofu module that `fluid apply`, `fluid plan --tofu`, `fluid diff` and `fluid verify
  --state-drift` write as `main.tf.json` in their workdir (`.fluid/iac/<provider>/<contract>`
  in the project) is now written where it is named, as forge's own files are. A symbolic link
  at `main.tf.json` is replaced, unless it leads to a file in the same folder or below it. The
  state check of `fluid diff` no longer writes through such a link, or reads the file it leads
  to: it puts the link back as it was after its plan. A folder on the way to the workdir that
  is a link leading outside the project (the folder whose `.fluid/iac` holds the apply's local
  state) is refused with `output_path_leads_outside` before anything is written; one that leads
  to another folder in the project is followed.
- The run id kept in `.fluid/run-id.txt` between the stages of a pipeline is now read and
  written only as a regular file inside the workspace: a symbolic link at that name is replaced
  and never read through, and a `.fluid` that leads outside the workspace keeps no run id.

### Upgrade notes

- `fluid apply` and `fluid plan --tofu` stop with `output_path_leads_outside`, and the state
  check of `fluid diff` and `fluid verify --state-drift` fails, when `.fluid`, `.fluid/iac` or a
  folder below it is a symbolic link that leads outside the project. Move the folder the link
  leads to into the project and remove the link, or keep the workdir in another folder with
  `--workspace-dir` (`fluid apply`, `diff` and `verify`): its `.fluid/iac` then holds it. A
  folder, named pipe or other special file at `main.tf.json` stops `fluid apply` with
  `opentofu_module_not_written`.
- When `.fluid` leads outside the workspace, the stages of a pipeline run as separate commands
  no longer share a run id: each command uses one of its own and says so once. `fluid ship`
  still hands its stages one id through `FLUID_RUN_ID`.
