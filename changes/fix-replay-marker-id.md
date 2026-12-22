### Fixed

- **A downstream product whose id is not a valid identifier gets no replay marker, with a
  warning.** When an upstream cursor rewinds, `fluid apply` marks every product that consumes it
  as pending a replay, in a folder named after the product's id under `.fluid`. That folder is now
  named only by an id that follows the rule every other state folder uses (it starts with a
  letter or an underscore, holds letters, digits, `_`, `.` and `-`, and is at most 128 characters)
  and that resolves inside the `.fluid` folder. For any other id, `fluid apply` logs a warning that
  names the id and writes no marker, and the other downstream products are marked as before.
  Clearing a marker applies the same rule. A downstream product whose marker folder cannot be
  made no longer stops the others from being marked.

### Upgrade notes

- Markers for ids such as `bronze.crm.customers` are unchanged. A contract id that does not follow
  the identifier rule gets no replay marker, and no dbt run record for a build in its folder.
