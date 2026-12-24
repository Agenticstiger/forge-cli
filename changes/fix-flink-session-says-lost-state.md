### Fixed

- **`fluid apply` says when a managed Flink session job ended by itself and a new one starts without
  its state.** It names the job and how it ended, what starts empty, where the new job reads the
  topic from, and how to go back to a checkpoint or savepoint by hand. Before, it was silent
  when this machine had an ordinary run record of the job.

### Known issues

- Forge does not restore such a job by itself. Flink keeps a checkpoint of a job that failed or was
  cancelled only when the cluster is set to
  (`execution.checkpointing.externalized-checkpoint-retention`), and none of a job that finished.
