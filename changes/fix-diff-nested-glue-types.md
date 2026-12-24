### Fixed

- **`fluid diff` reports no drift on an unchanged Glue table with a struct, array or map.** It
  compared the declared type's name, `struct`, with the whole type Glue returns. It now compares
  the Hive type `fluid apply` writes, fields and elements included, as `fluid verify` does, so a
  field that changed inside a struct is drift. The report's `contract_type` and
  `last_applied_type` of a Glue column are that Hive type too: `string` for a declared `VARCHAR`.
