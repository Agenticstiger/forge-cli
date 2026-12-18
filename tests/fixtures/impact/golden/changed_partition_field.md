# Contract changelog

##  Info (1)

- **expose_field_not_compared** `exposes[0].binding` — `binding of expose 'orders' changed; not compared (where the expose lands; --impact lists its platform, format, location and partitioning), so review it in the contract`

**Summary:** 0 breaking · 0 non-breaking · 1 info

## Impact

### Consumer interface

**Status:** unchanged

- No column, field, expose or stream changed.
- Consumers (1; `readers outside the workspace, or in files not named contract.fluid.yaml, are not listed`):
  - `finance.revenue` (`workspace`, reads `orders`): not broken

### Governance and target

**Status:** changed

- Partitioning of `orders`: `location.partitionBy` `["order_date"]` to `["order_id"]`; provider impact unknown: `no plan given: pass --plan with the output of fluid plan --tofu`
- info: `exposes[0].binding`: `binding of expose 'orders' changed; not compared (where the expose lands; --impact lists its platform, format, location and partitioning), so review it in the contract`

### Resource impact

**Status:** unknown: `no plan given: pass --plan with the output of fluid plan --tofu`
