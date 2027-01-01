### Fixed

- **On Databricks, an apply without its earlier state takes over the dbt job and the owner
  alert.** A new checkout or a rebuilt CI agent adopted the tables, grants and tags. Then it made
  a second job of the same name, and stopped part way at the alert. `fluid apply` and
  `fluid plan --tofu` now find both by their names, say which ones, and change those.
- **Tests of a rule the contract no longer has leave the uploaded dbt project.** After a lost
  state they stayed in the workspace, and `dbt build` went on running them.
- **`fluid verify` on Databricks reads the list of jobs to its end.** It read the first page only.

### Upgrade notes

- An apply whose state does not hold the job or the alert can now stop where it went on before. It
  stops when the workspace has several of that name, when another identity made it, when a job
  of that name lacks the tags of this product and build, when the alert was made for another
  product that watches the same table, or when the workspace does not answer.
  Nothing is changed then, and the message names the ids and the way on.
- A hand-over from one identity to another needs the state, as a job or an alert is taken over
  only by the identity that made it.
- Every apply now deletes each file in the workspace folder `<test path>/fluid_dq/` of an uploaded
  dbt project that the contract does not write, and names it. forge-cli makes that folder. A
  file that somebody put there by hand in the workspace goes too. Files that the dbt project
  itself brings along stay.
- Both need the extra `data-product-forge[databricks]`. Without it a run that would look for a
  job or an alert says so and goes on as before, and no file is deleted.
