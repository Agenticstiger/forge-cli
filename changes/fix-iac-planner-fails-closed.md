### Fixed

- **`fluid generate iac` and `fluid apply` stop when the AWS planner fails on a contract.**
  What the OpenTofu engine does not create is refused from the AWS planner's actions. A
  contract the planner could not read gave no actions, so `generate iac` wrote a module
  without the declared view and exited 0. It now exits 1, names the product and what to
  change, and writes no module; `fluid plan` refuses the contract too. A missing AWS account
  or provider still leaves the module to the contract's exposes, as before. The first expose
  that names a platform still decides which planner runs: with another cloud first, the AWS
  planner does not.
- **`generate iac` checks sovereignty for a platform written as `glue`, `athena` or `s3`.** It
  wrote the AWS module for it without running the AWS planner. What the planner refuses for
  `aws` is refused for `glue` and `athena` too.
- **A task written as a name alone (`tasks: [load, publish]`) no longer stops the AWS
  planner.** It asks AWS for nothing, and the rest of the contract is planned.
- **`fluid validate` reports an AWS plan check that did not run.** When the planner stopped on
  an error it did not expect, on a contract with no schema error, that was passed over
  without a word. It is an error now, and the contract is not reported valid. What the
  planner refuses in its own words is still reported by `fluid plan` and `generate iac`.

### Upgrade notes

- Some AWS contracts that `fluid validate` already reports as invalid used to generate a
  module and are refused now. Where a contract has a list and one value belongs
  (`bucket: [my-bucket]`), write the value. In a contract with no `id`, add one.
- A contract whose schema is valid is refused as well when the AWS planner cannot read a value
  in it, such as a number for a bucket in an `orchestration.tasks` entry. Correct the value.
  Write `orchestration.tasks` as a list whose entries are tasks or names, not as a mapping
  or a single name, and with no empty entry. A `provider_action` task may depend only on
  another `provider_action` task, not on a name.
- `fluid plan` refuses such a contract too, and writes no `plan.json`. It still writes the plan
  while an `{{ env.* }}` the contract uses is not set, with a warning, and for a contract that
  binds several clouds when no `--provider` says which one to check.
- `--provider` with another cloud still gets that cloud's module when the AWS planner stops on
  an error. A sovereignty, plan or schedule refusal of the AWS planner, `orchestration.tasks`
  in a shape it does not read included, still holds for every `--provider`.
- `fluid validate` now exits 1 when its AWS plan check stops on an error, on a contract
  whose schema is valid.
