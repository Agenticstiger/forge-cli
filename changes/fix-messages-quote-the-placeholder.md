### Fixed

- **`fluid test` and `fluid contract-validation` quote a `{{ env.NAME }}` as the contract writes
  it** when what the variable holds does not fit the schema, or is no known platform, layer or
  column type. The message showed the value. `fluid validate` does it already.
