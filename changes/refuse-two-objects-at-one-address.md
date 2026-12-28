### Fixed

- **Two objects of one contract that would share an OpenTofu address are refused.** The address joins
  the parts of a name with `_` and writes every other sign as `_`. So on Snowflake the tables
  `SHELF.LENDING.RAW_LOANS` and `SHELF.LENDING_RAW.LOANS` were one resource, as were `RAW_LOANS` and
  `RAW-LOANS` in one schema, and the module held only one of the two tables. With the first one live
  and the second one added, the plan replaced the live table in the first case, and the data-loss gate
  of `fluid apply` stopped it. In the second case it renamed the live table, and nothing stopped it.
  On AWS the plan replaced the Glue table in both cases, and the gate stops that too. This is read
  from plans, not from a real account. `fluid validate`, `fluid plan`, `fluid apply` and
  `fluid generate iac` now name both objects and stop before anything is planned, as they do on
  Databricks. So do `fluid generate flink`, and `fluid diff` for a contract with managed Flink
  builds. `fluid apply` stops before it asks AWS anything, so no sign-in is needed to see it.
- The check covers what the module writes for the exposes on Snowflake (databases, schemas, tables,
  views, warehouses), AWS (Glue databases and tables, S3 buckets, Kinesis streams, Redshift external
  schemas) and Google Cloud (Cloud Storage buckets, Pub/Sub topics and subscriptions). A table that
  forge-cli only maintains counts too, with its bucket and database: a team's bucket `lake-raw`
  beside the product's own `lake.raw` is refused, not taken over. Two exposes on the same object are
  still one resource.

### Upgrade notes

- If a contract is refused for two objects at one address, and one of them is new, rename the new one
  or give it a product of its own.
- If the contract has had two such tables for longer, the module created only one of them. Look in
  the warehouse first (`SHOW TABLES` in both schemas), then rename the expose whose table does not
  exist, or give it a product of its own. In one schema, the table that exists can be the other
  expose's table under a new name, with its rows. If both exist, because a build made one, keep the
  name that `tofu state show <address>` prints for the address in the message, and rename the other.
  Renaming the one in the state makes the next plan replace or rename it.
- If the contract has had two such databases or schemas for longer, the module created only one of
  them, as a rule the first in the contract, and put the tables of both exposes into it. Look which
  one exists (`SHOW DATABASES`, or `SHOW SCHEMAS IN DATABASE <database>`, or
  `tofu state show <address>`) and write that name in both exposes. Any other name makes the next
  plan replace the tables.
