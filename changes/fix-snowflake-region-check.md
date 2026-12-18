### Fixed

- **A Snowflake binding's `location.region` is checked against the account.** It names the
  region the Snowflake account is in, and the sovereignty policy is evaluated on it, but
  nothing compared it with the account `fluid apply` signed in to. The module now reads the
  account's region (`data.snowflake_current_account`, which is `CURRENT_REGION()`), and the
  plan stops before any change when the account is in another region, with one line naming
  both. The region may be written as Snowflake's region id (`AWS_EU_CENTRAL_1`, with or
  without its region group) or as the cloud's code (`eu-central-1`). `fluid verify` reports a
  `region` dimension for the same comparison.
- **`fluid validate` refuses a Snowflake region the check cannot compare, and two Snowflake
  exposes that declare different regions.** One account is in one region. A region the AWS,
  Azure and GCP region tables do not know is a warning, not a refusal. A blank region declares
  none, as before, and spaces around a region are dropped, by the region check and by the
  sovereignty policy alike.
- **Sovereignty findings name a Snowflake region as the contract writes it.** A finding for
  `AWS_EU_CENTRAL_1` reads `'AWS_EU_CENTRAL_1' (eu-central-1)`, and a denied region with no
  `allowedRegions` no longer suggests "one of the allowed regions: none specified".
  `mexicocentral` (Azure, Mexico Central) resolves to the `MX` jurisdiction.

### Upgrade notes

- A Snowflake contract with `binding.location.region` now needs an account in that region.
  `fluid apply`, `fluid apply --dry-run` and a `fluid generate iac` module run with `tofu`
  stop at the plan, before any change, when the account is in another region. Set the region to the
  account's region (`SELECT CURRENT_REGION()` shows it), remove it, or point
  `SNOWFLAKE_ACCOUNT` at an account in that region.
- `fluid validate`, `generate iac` and `apply` refuse these Snowflake `binding.location.region`
  values, which applied before without being checked:
  - a multi-region or dual-region (`EU`, `US`, `ASIA`, `EUR4`, `NAM4`): no account is in one.
    Write the account's own region. A sovereignty policy that requires the EU jurisdiction is
    still met by any region in the EU.
  - a Snowflake region id written with `-` for `_` (`AWS-EU-CENTRAL-1`): write
    `AWS_EU_CENTRAL_1`, or the cloud's code `eu-central-1`.
  - text with a dot that is not a region group before a region id (`PUBLIC.eu-central-1`,
    `eu.central`, `AWS_EU_CENTRAL_1.`): write `PUBLIC.AWS_EU_CENTRAL_1`, `AWS_EU_CENTRAL_1` or
    `eu-central-1`.
  - anything else that is neither a region id nor a cloud code, and a value that is not text.
  Write the region as `SELECT CURRENT_REGION()` shows it, or as its cloud code. A region the
  region tables do not know is only a warning: the plan still compares it with the account's.
