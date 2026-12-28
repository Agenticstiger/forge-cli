### Added

- **`plan.json` carries `contentDigest`, the digest to compare between checkouts and runners.** It covers the
  plan as `planDigest` does, without the absolute paths of the contract and the bundle, so the same contract
  planned in two folders has one value. `fluid apply` checks it when the plan has one.

### Upgrade notes

- `planDigest` is calculated and checked as before, and plans made by an older version still apply, also
  one with a build that names a `computeClass`: it runs without the class, as it did. `planDigest`
  covers the new field, so a contract that is planned again has another `planDigest` than the plan an older
  version made. An approval names the plan it was given for: approve the new plan, or apply the old one.
- To see whether two runners planned the same thing, compare `contentDigest`, not `planDigest`. Both must run
  the same version with the same options and environment, and plan the contract file, or both the same bundle.
  A plan made with `--tofu` cannot be compared so: it names its own saved OpenTofu plan. The digest does not
  say where relative local paths land: each runner writes below its own checkout.
