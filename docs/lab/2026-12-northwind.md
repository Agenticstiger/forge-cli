# Lab report: Northwind, September to November 2026

Written on 4 December 2026 from the lab's own records. Nothing was re-run for this
report: each result is stated as it was recorded on the day it ran, with the forge-cli
release it ran on. Where a run stopped, the report says where and why. The lab's records
are private; this report is their public, dated summary.

The lab is where the maintainers try the Forge Engine (forge-cli: the `fluid` command,
package `data-product-forge`) on whole data products, on real cloud accounts. Two
fictional companies live in it:

- **Northwind Telecom**: three data products over a subscription source modeled on the
  TM Forum SID. Each product is one FLUID contract, plus one overlay per cloud. The
  contracts and overlays are in [`2026-12-northwind/`](2026-12-northwind/), as they ran.
- **Northwind Towers**: the 19 data products of a tower-management industry model, on
  Databricks. The model's files are not public, so this report only describes them.

The data is synthetic: a seeded script fills each source, so two builds land the same
rows. No real company, person or account appears in the lab. The maintainers built the
lab, ran it and wrote this report, so it is not an independent test.

## The products

| Company | Product | Layer | What it holds |
|---|---|---|---|
| Northwind Telecom | `customer_subscriptions` | Source-aligned (Bronze) | 10,172 subscriptions; each phone number (`msisdn`) hashed when it lands |
| Northwind Telecom | `subscription_status_summary` | Aggregate (Silver) | Subscriptions counted by product and status: 200 groups that sum to 10,172 |
| Northwind Telecom | `retention_candidates` | Consumer (Gold) | 1,019 suspended or expired subscriptions, in cohorts of at least 10 |
| Northwind Towers | 19 products | 5 source, 8 refined, 6 consumer | Sites, leases, landlords, meters and alarms, and the products built on them, up to a 360-degree view of each site |

## 1. Portability: one contract, an overlay per platform

A Northwind Telecom contract holds the whole product: schema, quality gate, residency,
access policy and service levels. Its overlay for a cloud patches only the expose's
`binding`: where the data lands, its encryption key, and which real identities the
contract's logical principals are on that cloud. The lab refuses an overlay that
patches anything else. This is the whole Google Cloud overlay of
`customer_subscriptions`, apart from its header:

```yaml
exposes:
- binding:
    platform: gcp
    format: bigquery_table
    location:
      path: gs://northwind-telco-staging/bronze/customer_subscriptions/
      project: '{{ env.FLUID_GCP_PROJECT }}'
      dataset: demo_bronze
      table: customer_subscriptions
      region: europe-west1
    encryption:
      kms: product
    principals:
      group:data-stewards@northwind.example: 'serviceAccount:fluid-demo-lab-steward@{{ env.FLUID_GCP_PROJECT }}.iam.gserviceaccount.com'
      group:data-platform@northwind.example: 'serviceAccount:fluid-demo-lab-analyst@{{ env.FLUID_GCP_PROJECT }}.iam.gserviceaccount.com'
      serviceAccount:fluid-pipeline@northwind.example: 'serviceAccount:fluid-demo-lab-deploy@{{ env.FLUID_GCP_PROJECT }}.iam.gserviceaccount.com'
```

The same three contracts landed the same rows on each target:

| Product | Local (DuckDB to Parquet) | AWS (S3, Glue, Athena) | Google Cloud (BigQuery) |
|---|---:|---:|---:|
| `customer_subscriptions` | 10,172 | 10,172 | 10,172 |
| `subscription_status_summary` | 200 | 200 | 200 |
| `retention_candidates` | 1,019 | 1,019 | 1,019 |

- **Local:** 28 September 2026, forge-cli 0.16.6, offline. The gold's 1,019 rows equal
  the contract's own join over the landed files, the silver's 200 groups equal a direct
  count over the source product, and `fluid verify` passes on all three.
- **AWS:** first deployed on 28 September 2026, on forge-cli 0.16.7, in Jenkins pipelines
  that forge-cli generated, in `eu-north-1`.
- **Google Cloud:** first deployed on 4 October 2026, on forge-cli 0.18.0, in the same
  pipelines, in `europe-west1`. This run skipped one stage by hand: see section 2.

The AWS and Google Cloud counts are from the lab's record of 5 October 2026.

**Databricks.** Northwind Towers went from an empty Unity Catalog catalog to 19
governed products on a Databricks Free Edition workspace, from a laptop, with forge-cli
alone. Measured on 12 November 2026, on forge-cli 0.29.0: the first product in 3 minutes
5 seconds, the other 18 in 11 minutes 51 seconds. On 13 November, on forge-cli 0.30.1, all 19 contracts passed
`fluid validate --env databricks --strict`; 14 of them printed a note that a dbt-built
table's comments come from dbt ([#876]).

**Snowflake.** No Northwind product has run on Snowflake. forge-cli's own live tests
apply a table to a real Snowflake account and read back the table's comment and each
column's comment ([HONESTLY_TESTED.md](../../HONESTLY_TESTED.md#snowflake), recorded with
[#140] on 25 May 2026). On Snowflake, its live command matrix covers two steps of six:
rejecting a tampered plan, and the bypass for it.

## 2. Safety: what stopped a run

Three runs stopped. In each, a check refused something, the run went no further, and
the next release fixed the cause.

| Date | Where | Release | What stopped it | Fixed in |
|---|---|---|---|---|
| 28 Sep 2026 | AWS, first run | 0.16.5 | `tofu plan` refused the analyst's Lake Formation grant: it excluded columns without the wildcard the provider needs. The run stopped at the drift check, which plans first, before any apply. | 0.16.6 ([#675]) |
| 28 Sep 2026 | AWS, second run | 0.16.6 | Lake Formation refused the grant at apply: it asked for DESCRIBE and SELECT on a column-limited table (`InvalidInputException`). | 0.16.7 ([#679]) |
| 4 Oct 2026 | Google Cloud | 0.18.0 | The drift check read the overlay's `{{ env.FLUID_GCP_PROJECT }}` as written and refused it as a BigQuery id, so every build failed there. The lab then ran each job by hand with that stage switched off; the deployment in section 1 is that run. | 0.18.1 ([#692]) for source products, 0.18.2 ([#696]) for SQL-built ones |

Checks that held:

- **Residency.** Northwind Towers' industry model allows two regions, and the Free
  Edition workspace exists only in `us-west-2`. `fluid validate` refuses a product moved
  to that region without saying so. The lab's overlay declares the deviation instead,
  and the table carries it as a tag (`residency_override = declared`), so the catalog
  shows it. Northwind Telecom's contracts allow only EU regions and deny `us-east-1` and
  `us-west-2`; from 4 October 2026 its pipelines plan with `--check-sovereignty`.
- **Drift.** On 28 September 2026 (forge-cli 0.16.6, offline), `fluid diff` read
  `match` for all three Telecom products after a local build. With one column dropped
  from a copy of the source product's file, it read `drift` and exited 1.
- **Quality rules.** On Databricks, from forge-cli 0.30.0, each Towers contract's
  quality rules run as dbt tests inside its build, so a failing rule fails the build.

## 3. Governance: declared once, enforced by each platform

On 4 October 2026 (forge-cli 0.18.0), the columns the analyst may not read moved into
the contract, in fields that name no cloud. `policy.authz.columnRestrictions` says which
columns a logical principal may not read. Each overlay's `binding.principals` says who
that principal is on that cloud. From them forge-cli writes Lake Formation's excluded
columns on AWS and Data Catalog policy tags on Google Cloud
([governance-parity.md](../governance-parity.md)). Before, each AWS overlay listed its
excluded columns itself. The lab compared the AWS modules forge-cli emitted before and
after, product by product: the only differences were in the order of the excluded
columns, which the provider holds as a set.

| Product | Hidden from the analyst |
|---|---|
| `customer_subscriptions` | `msisdn` |
| `subscription_status_summary` | none |
| `retention_candidates` | `customer_id`, `msisdn` |

The lab then tested each rule on the platform itself, as three identities:

| Platform | Recorded | The analyst | The steward | An outsider |
|---|---|---|---|---|
| AWS: Athena on Lake Formation | 28 Sep 2026, forge-cli 0.16.7, `customer_subscriptions` and `retention_candidates` | A hidden column answers `COLUMN_NOT_FOUND` | Reads it, with the same IAM permissions | Not part of this record |
| Google Cloud: BigQuery | 4 Oct 2026, forge-cli 0.18.0, all three products | Counts each table; each hidden column is refused by its policy tag | Reads each hidden column | Refused the table |

Personal data is hashed before it lands. On 28 September 2026 (forge-cli 0.16.6, local
build), each of the 10,172 `msisdn` values was the SHA-256 hash of a secret salt and the
source number. The salt comes from the environment, never from the contract.

On Databricks, measured on 12 November 2026 (forge-cli 0.29.0): 19 tables, each with its
tags, a sensitivity tag on every column, 25 masks, comments and grants, and table and
column lineage as the contracts' `consumes` declare. `fluid verify` of Site 360, one of the
consumer products, matched. forge-cli writes each mask from its column's
sensitivity. In Landlord Contracts, for example, an analyst sees a landlord's name as its
first four characters, lease and landlord ids as their last four, and ground rent as
NULL.

## What this report does not show

- **Scale, speed under load, or cost.** The largest Telecom table has 10,172 rows. The
  Towers timings come from a free workspace.
- **Weeks of operation.** Each result is a deployment and its checks on one day.
- **Northwind Telecom on Databricks or Snowflake.** Neither is part of this report.
- **The current release.** Each result holds for the release named beside it. Later
  releases may behave differently, and nothing here was re-run on them.
- **An independent test.** The maintainers built the lab, ran it and wrote this report.

## How to check it

- **The contracts.** Bundle a contract with one of its overlays and validate it on the
  release that ran. No cloud account is needed. From `docs/lab/2026-12-northwind/`:

  ```bash
  uvx --from data-product-forge==0.18.0 fluid bundle customer_subscriptions/contract.fluid.yaml --env gcp --format tgz --out /tmp/customer_subscriptions-gcp.tgz
  uvx --from data-product-forge==0.18.0 fluid validate /tmp/customer_subscriptions-gcp.tgz --env gcp
  ```

  Checked when this report was written: all three contracts, with each overlay, report
  0 issues.
- **The fixes.** Pull requests [#675], [#679], [#692], [#696] and [#876], and each
  release on [PyPI](https://pypi.org/project/data-product-forge/#history).
- **The governance fields.** [governance-parity.md](../governance-parity.md).
- **forge-cli's own live tests.** [HONESTLY_TESTED.md](../../HONESTLY_TESTED.md).

[#140]: https://github.com/Agenticstiger/forge-cli/pull/140
[#675]: https://github.com/Agenticstiger/forge-cli/pull/675
[#679]: https://github.com/Agenticstiger/forge-cli/pull/679
[#692]: https://github.com/Agenticstiger/forge-cli/pull/692
[#696]: https://github.com/Agenticstiger/forge-cli/pull/696
[#876]: https://github.com/Agenticstiger/forge-cli/pull/876
