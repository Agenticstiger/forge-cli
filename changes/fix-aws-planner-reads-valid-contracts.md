### Fixed

- **The warning about a Glue build names a way that works.** For a build with
  `engine: glue`, the plan for AWS makes no Glue job, and its warning
  `glue_job_skipped` asked for two settings that `fluid validate` refuses. It now
  says how to have forge create a job: an entry in `orchestration.tasks`, beside
  `orchestration.engine`, with a `taskId`, `type: provider_action`,
  `action: aws.glue.ensure_job` and `params` with `name`, `role` and
  `script_location`.
