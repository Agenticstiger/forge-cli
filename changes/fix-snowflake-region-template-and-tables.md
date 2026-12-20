### Changed

- **A Snowflake region the region tables do not know is a note at the plan, not a `fluid validate`
  warning.** `fluid validate --strict`, and `fluid ship`, which validates strictly, passed such a
  region before 0.52.0 and failed on it in 0.52.0. The plan still compares the region with the
  account's (`SELECT CURRENT_REGION()`) and stops when they differ. A sovereignty policy that
  requires a jurisdiction still refuses a region it cannot place, as before.
- **The region tables know the Azure regions `usgovvirginia` and `usgovarizona` (jurisdiction
  `US-GOV`, as the AWS GovCloud regions), `qatarcentral` (`QA`), `italynorth`, `polandcentral` and
  `spaincentral` (`EU`).** Snowflake runs accounts in them (`AZURE_USGOVVIRGINIA` and the like),
  and a sovereignty policy now places them in their jurisdiction, for Snowflake and Azure bindings.

### Fixed

- **The Snowflake region check shows a region only when the region tables know it.**
  `fluid apply` and `fluid generate iac` read the contract with its `{{ env.NAME }}`
  placeholders filled in, so a region may come from an environment variable.
  The refusal of a region that is no region name, the module's check and the message the plan
  prints when the account is in another region used to quote it. Now they name the field
  (`exposes[<id>].binding.location.region`) and point to `fluid validate`, which shows the region
  as written. A region the tables know is named in its canonical spelling (`AWS_EU_CENTRAL_1`, the
  region group left out), and a region they do not know is compared by the SHA-256 digests of its
  region ids, so the module's check, and what `tofu` prints when the check fails, hold none of its
  text. `fluid verify` shows such a region as the contract writes it. The table comment still
  carries the contract as it was rendered, as it does for every field.
- **A region written with a placeholder whose variable name reads as a secret's
  (`{{ env.SHELF_TOKEN }}`) is refused by `fluid validate` and by the emitter, by its
  placeholder.** Such a variable is never filled in, so the region could never be compared.

### Upgrade notes

- The 0.52.0 note on a Snowflake `binding.location.region` the region tables do not know no
  longer applies: `fluid validate --strict` and `fluid ship` pass on such a region again, unless
  a sovereignty policy requires a jurisdiction, and the regions that note named are known.
  `--no-strict` is not needed for them.
- A contract whose `sovereignty.jurisdiction` is `US` and whose Snowflake or Azure binding is in
  `usgovvirginia` or `usgovarizona` (`AZURE_USGOVVIRGINIA`, `AZURE_USGOVARIZONA`) now fails the
  jurisdiction check (a warning under `enforcementMode: advisory`), as one in an AWS GovCloud
  region does: those regions are in the `US-GOV` jurisdiction, and naming them in
  `sovereignty.allowedRegions` no longer turns the finding into a warning. Before, the region
  read as unknown.
- A Snowflake region written as `{{ env.NAME }}` whose variable name reads as a secret's
  (password, secret, token, key, auth and the like) now fails `fluid validate`, where it failed
  only at `fluid apply` before. Write the region, or name a variable whose name does not read as
  a secret's.
