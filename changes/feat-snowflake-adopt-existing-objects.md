### Added

- **`fluid apply` adopts the Snowflake tasks and row access policies it would create when they already exist, in a database and a schema the product creates.** An apply that lost its state, or a product whose objects were made by hand or without the marker (with `--adopt-tables`), no longer fails with "already exists" for a task declared in the contract's `orchestration.tasks` section, or for a row access policy (one under `security.policies`, or one derived from the contract's access declarations). Each is imported into state before the apply, and an object that does not exist is skipped, so a first apply is unchanged.
- **An apply that stops on a view of the contract's `views` list that already exists now says how to go on.** The provider re-creates a view after an import, and a tag, a row access policy or a grant set on it outside forge does not survive that, so forge does not adopt it. The failure names the view, says what to check first, and says to drop or rename it so that the apply creates it again. A view holds no data of its own, and a view that selects from it fails until the apply creates it again.

### Changed

- **`fluid validate` and `fluid apply` refuse a masking or row access policy name that cannot be quoted.** A name with a double quote, a control or format character, or more than 255 characters is refused with the part of the contract it sits in. Before, such a name was written into the module as it stood.

### Upgrade notes

- A task or a row access policy whose comment names this product is adopted without a flag; any other needs `--adopt-tables`. One with other attributes than the contract declares is updated in place by the plan, which you review like any plan; one without the marker gets it that way too. An object this module made comes back as no change once it carries the marker.
- A row access policy that exists with another signature than the contract declares is replaced by the plan, and the provider refuses while a table or a view uses it: the apply fails and the policy stays as it was. The failure says to declare the existing signature in the contract.
- A task takes the run state the contract declares: it is started unless the contract sets `enabled: false` on it. The plan therefore starts an adopted task that is suspended, and suspends an adopted task that is running when the contract disables it.
- A task or a row access policy is adopted only in a database and a schema the product creates: in a database or a schema it only references, another product may own an object of that name, so the apply stops on it.
- A warehouse is not adopted yet, and nor is a stream, a masking policy, a procedure, a function, an external volume or a Glue catalog integration.
