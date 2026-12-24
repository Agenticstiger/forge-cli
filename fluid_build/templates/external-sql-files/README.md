# SQL Stages: One Build, Several Steps

**Time to Complete**: 5 minutes  
**Difficulty**: Beginner  
**Track**: Foundation  

## Overview

Learn how to split a transformation into stages of one build, each with its own SQL, where a later stage reads what an earlier one produced. The SQL is written inline in `contract.fluid.yaml`, under `builds[].properties.stages[].properties.sql`.

## Quick Start

### 1. Create Project from Template

```bash
fluid init my-sales-analytics --template external-sql-files
cd my-sales-analytics
```

### 2. Explore the File Structure

```
my-sales-analytics/
├── contract.fluid.yaml
└── data/
    └── sales.csv
```

### 3. Run Locally

```bash
# Validate contract
fluid validate

# Execute pipeline
fluid apply contract.fluid.yaml --yes

# Query results
python3 -c "import duckdb; print(duckdb.sql(\"SELECT * FROM 'output/daily_sales_summary.parquet'\"))"
```

## Expected Output

### Sales with Revenue Table
Revenue calculations from the first stage:
```
sale_id | product_id | quantity | gross_revenue | discount_amount | net_revenue
1       | 101        | 5        | 149.95        | 0.00            | 149.95
2       | 102        | 3        | 149.97        | 15.00           | 134.97
3       | 101        | 2        | 59.98         | 3.00            | 56.98
...
```

### Daily Sales Summary Table
Aggregated by the second stage:
```
sale_date   | total_transactions | unique_customers | total_net_revenue
2024-01-05  | 1                  | 1                | 149.95
2024-01-06  | 1                  | 1                | 134.97
2024-01-07  | 1                  | 1                | 56.98
...
```

## Understanding the Pattern

Each stage has a `name`, its `outputs` and its SQL. A stage that reads another stage names it in `dependsOn` and selects from that stage's output:

```yaml
builds:
  - id: sales_analytics_pipeline
    pattern: multi-stage
    engine: sql
    properties:
      stages:
        - name: calculate_revenue
          outputs: [sales_with_revenue]
          properties:
            sql: |
              SELECT sale_id, sale_date, ROUND(quantity * unit_price, 2) AS gross_revenue
              FROM read_csv_auto('data/sales.csv', header=true)
        - name: daily_summary
          dependsOn: [calculate_revenue]
          outputs: [daily_sales_summary]
          properties:
            sql: |
              SELECT sale_date, SUM(gross_revenue) AS total_gross_revenue
              FROM sales_with_revenue
              GROUP BY sale_date
```

Declare the stages in the order they run: a stage comes after the stages it depends on.

## Success Criteria

- [ ] All stages execute successfully
- [ ] Output tables match the expected schema

## Next Steps

### Related Templates

- **005-data-quality-validation**: Add validations to SQL transformations
- **009-testing-your-contract**: Write tests for your transformations
- **010-contract-documentation**: Generate docs from your contract
- **006-multiple-outputs**: Create many outputs from one build

## Resources

- [Builds, exposes and bindings](https://agenticstiger.github.io/forge_docs/concepts/builds-exposes-bindings.html)
