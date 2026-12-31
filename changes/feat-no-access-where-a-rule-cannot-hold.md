### Security

- **A task that asks for an approval is no longer scheduled without it.** With
  `accessControl.approvalRequired: true` on a task, `fluid generate schedule`,
  `fluid generate artifacts`, `fluid export`, `fluid init` and `fluid scaffold-composer` write no
  file for Airflow, Dagster or Prefect, and `fluid plan`, `fluid apply` and `fluid generate iac`
  stop when the contract declares work that starts by itself. The field was accepted and ignored
  before. `requiredRoles` and `approvers` are not checked, and a note now says so.
- **`fluid policy compile` refuses a Lakekeeper grant past a rule on rows or columns**, in every
  version. A table with `policy.privacy.rowLevelPolicy`, `policy.authz.rowFilters` or
  `policy.authz.columnRestrictions` is refused, because Lakekeeper grants whole tables and
  `fluid policy apply` writes the grant. That holds for a grant through another output of the
  same table too. A row filter was granted past without a warning before.
- **`fluid mcp output-port serve` serves nothing of an expose with a `rowLevelPolicy`**, in every
  version. It does not apply that rule, and served every row before. For an output that limits no
  rows while another output of its table does, it prints a warning when it starts.
- **From FLUID 0.8.0, `fluid policy compile` leaves out a binding that would read past such a
  rule** and that nothing applies, such as an IAM statement on AWS beside a Lake Formation
  filter. A warning names the reader, the expose and the rule, and `fluid apply` gives the access
  where it can keep the rule. Contracts of 0.7 compile these bindings as before.

### Upgrade notes

- **Breaking:** a run that wrote a schedule for a task with `approvalRequired: true` now stops.
  Give the approval where the work is started, for example in a pipeline with a manual approval
  step, and remove the field. To keep the field, declare the task in a build whose
  `execution.trigger.type` is `manual`: `fluid plan` and `fluid apply` accept it there, and you
  start the work yourself.
- **Breaking:** `fluid policy compile`, and `fluid generate artifacts` with it, now stop for a
  Lakekeeper table with a rule on rows or columns that somebody is granted. Enforce the rule in
  the query engine that reads the table and grant that engine's identity in Lakekeeper itself,
  or remove the rule.
- **Breaking:** `fluid mcp output-port serve` no longer starts for an expose with a
  `rowLevelPolicy`. Write the rule as `policy.authz.rowFilters`, which the gateway applies.
- A schedule file written earlier for a task that asks for an approval is still in place: remove
  it where it runs.
