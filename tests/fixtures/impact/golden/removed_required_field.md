# Contract changelog

##  Breaking (2)

- **column_removed** `exposes[0].contract.schema.amount` — `column 'amount' removed from expose 'orders'`
- **version_not_bumped** `exposes[0].version` — `expose 'orders' has a breaking change, and its version stayed at 1.0.0: raise the major version`

**Summary:** 2 breaking · 0 non-breaking · 0 info

## Impact

### Consumer interface

**Status:** breaking

- breaking: `exposes[0].contract.schema.amount`: `column 'amount' removed from expose 'orders'`
- Consumers (1; `readers outside the workspace, or in files not named contract.fluid.yaml, are not listed`):
  - `finance.revenue` (`workspace`, reads `orders`): breaks on `exposes[0].contract.schema.amount`

### Governance and target

**Status:** changed

- breaking: `exposes[0].version`: `expose 'orders' has a breaking change, and its version stayed at 1.0.0: raise the major version`

### Resource impact

**Status:** unknown: `no plan given: pass --plan with the output of fluid plan --tofu`
