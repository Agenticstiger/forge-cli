### Fixed

- **Restricted columns of two BigQuery tables never carry one policy tag.** A policy tag's name joins
  the dataset, the table and the column, with every other character as `_`. Two tables of one contract
  with `columnRestrictions` got one tag when those names joined to the same text: the table `loans` in
  the dataset `a_b` and the table `b_loans` in the dataset `a`, or `late-loans` and `late_loans` in one
  dataset. Such a tag has the readers of both tables, so the readers of one could read the other's
  column, and with a masking rule on both columns, both got the rule of the last table. `fluid validate`,
  `fluid plan` and `fluid apply` now refuse such a contract. It concerns 0.17.0 to 0.55.0. Two exposes
  that name the same dataset and table are one table, unless they name two different projects.
  All other tags keep their names.

### Upgrade notes

- Run `fluid validate` on contracts with `columnRestrictions` on BigQuery. It names the two tables if
  the contract is one of these. Then rename one of them, apply, and look in the Google Cloud console,
  under the policy tag's permissions, who could read it until then.
