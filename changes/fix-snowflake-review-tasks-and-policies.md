### Fixed

- **On Snowflake, `fluid apply` and `fluid plan --tofu` take over a task or a row access policy that already exists only when its comment names this product, and otherwise only with `--adopt-tables`.** The rule also applies when the database and the schema around it are already in the OpenTofu state. forge writes `FLUID product: <contract id>` as the comment of each task and row access policy it creates.
- **With `--adopt-tables`, the line for each Snowflake object says what is true: the plan imports it without replacing it, and nothing of it is compared with the contract.** When the object's comment names another product, the line names it.
- The refusal for a database or a schema also says how to declare it as referenced in `packaging`, so forge writes into it without taking it over.
- Snowflake tasks that run after one another (`after`) are created and changed one at a time, each after the tasks it runs after. Snowflake changes a task of a graph only while the graph's root is suspended, so two changes at once could stop the apply.

### Upgrade notes

- The first `fluid apply` after the upgrade writes the marker on each task and row access policy the OpenTofu state manages: the comment is updated in place, nothing is created again, and a task keeps the run state the contract declares. For a task that runs after others, the root of its graph is suspended for a moment and started again, also when the root belongs to another product.
- A task or a row access policy without the marker that the state does not hold, such as one made by hand or by an earlier release, needs the `ALTER ... SET COMMENT` statement the refusal prints, or `--adopt-tables`, which takes it over and writes the marker. Snowflake changes a task only while the root of its graph is suspended, so the refusal also says to suspend a started root before the statement and resume it after.
