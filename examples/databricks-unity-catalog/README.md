# Databricks: a Unity Catalog table

One table, `garden.produce.harvests`, that `fluid apply` creates in a Databricks workspace
through OpenTofu, with SELECT for one reader group.

- `binding.platform: databricks` and `binding.format: delta_table` make it a managed Delta
  table in Unity Catalog.
- `location.database` is the Unity Catalog catalog; `location.schema` and `location.table`
  are the schema and the table in it. `fluid apply` creates the schema and the table, and
  grants the reader group USE SCHEMA and SELECT.
- The workspace and the credential come from the environment only: `DATABRICKS_HOST`, then
  `DATABRICKS_TOKEN` (or `DATABRICKS_CONFIG_PROFILE` for a `databricks auth login` profile),
  and `DATABRICKS_WAREHOUSE_ID` for the SQL warehouse its statements run on.

The catalog belongs to the workspace, not to the product, so it must exist before the first
apply, and a reader group can reach the table only with USE CATALOG on it. `fluid apply` never
grants on a catalog; it prints the statement, and an admin of the catalog runs it once:

```sql
GRANT USE CATALOG ON CATALOG `garden` TO `garden-analysts`;
```

Then, from the repository root:

```bash
fluid validate examples/databricks-unity-catalog/contract.fluid.yaml --strict
```

```bash
fluid generate iac examples/databricks-unity-catalog/contract.fluid.yaml --out /tmp/garden-iac --validate
```

```bash
fluid doctor --contract examples/databricks-unity-catalog/contract.fluid.yaml --operation apply --live
```

```bash
fluid apply examples/databricks-unity-catalog/contract.fluid.yaml
```

```bash
fluid diff examples/databricks-unity-catalog/contract.fluid.yaml
```

```bash
fluid verify examples/databricks-unity-catalog/contract.fluid.yaml --strict
```

`fluid diff` compares the live table with the contract, and `fluid verify --strict` fails when
a reader group still lacks USE CATALOG, naming the statement above.
