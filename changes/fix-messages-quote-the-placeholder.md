### Fixed

- **`fluid test` and `fluid contract-validation` quote a `{{ env.NAME }}` as the contract writes
  it** when what the variable holds does not fit the schema, as `fluid validate` does. The message
  showed the value.
