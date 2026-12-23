### Fixed

- **`fluid plan` checks a region written as `{{ env.NAME }}` by its value.** It checked the
  placeholder, so a `strict` policy with allowed regions or a jurisdiction refused every such
  contract, and an `advisory` one passed a blocked region without a word. In the check `fluid
  plan` runs by default, a variable that is set is now filled in, unless its name reads as a
  secret's, and `plan.json` keeps the placeholder.

### Upgrade notes

- When the plan is not refused, `fluid plan` without `--check-sovereignty` prints a line for
  each finding on an expose whose region comes from the environment. A `strict` policy with
  allowed regions or a jurisdiction still refuses a region whose variable is not set where the
  plan runs, and the finding says that it was not read.
- `fluid validate` still checks the placeholder, so such a `strict` policy refuses the contract
  there, whatever the variable holds.
