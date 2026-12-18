# FLUID Build Consolidated Test Suite

This is the consolidated test structure for FLUID Build, designed to provide comprehensive coverage of CLI commands, runtimes, error handling, and integration scenarios.

## Test Organization

```
tests/
├── README.md                    # This file
├── TESTING_GUIDE.md            # Comprehensive testing guide
├── test_runner.py              # Enhanced test runner with coverage
├── test_error_framework.py     # Error handling tests
├── test_policy_engine.py       # Policy engine tests
├── test_policy_check_cli.py    # Policy CLI tests
├── run_tests.py                # Legacy test orchestrator
├── cli/                        # CLI command tests (24 files)
│   ├── base_test.py           # Base test utilities
│   ├── test_validate.py       # Contract validation
│   ├── test_plan.py           # Plan generation
│   ├── test_apply.py          # Resource deployment
│   ├── test_diff.py           # Drift detection ⭐ NEW
│   ├── test_product_add.py    # Add sources/exposures ⭐ NEW
│   ├── test_forge.py          # Code generation
│   ├── test_doctor.py         # System diagnostics
│   └── ... (20+ more)
└── individual/                 # Individual test modules
    └── ... (legacy tests)
```

## Quick Start

### Run All Tests

```bash
# Standard test run
python tests/test_runner.py

# With coverage report
python tests/test_runner.py --coverage

# Via admin command
fluid admin test
```

### Run Specific Tests

```bash
# CLI tests only
python tests/test_runner.py --cli

# Runtime tests only
python tests/test_runner.py --runtime

# Specific test files
python tests/test_runner.py diff product_add

# Single test file directly
python tests/cli/test_diff.py
```

### Snowflake Live Tests (the release gate)

Live Snowflake tests sign in to a test account with a key pair and create and drop
real objects, so they skip unless asked and run on a person's machine, never in a
workflow. Put the account in the environment first, and never in a file of the
repository:

```bash
export SNOWFLAKE_ACCOUNT=<org>-<account>   # or SNOWFLAKE_ORGANIZATION_NAME and SNOWFLAKE_ACCOUNT_NAME
export SNOWFLAKE_USER=<service user>
export SNOWFLAKE_ROLE=<a role with CREATE DATABASE, CREATE ROLE, CREATE WAREHOUSE and CREATE EXTERNAL VOLUME ON ACCOUNT; never an admin role>
export SNOWFLAKE_WAREHOUSE=<warehouse>
export SNOWFLAKE_PRIVATE_KEY_PATH=<key.p8>  # with SNOWFLAKE_PRIVATE_KEY_PASSPHRASE when encrypted

make snowflake-live-gate                       # every live tier, then the sweep
make snowflake-live-gate ARGS="--list"         # what it would run
make snowflake-live-gate ARGS="--tier policy"  # one folder under tests/
```

`scripts/snowflake_live_gate.py` finds the live tests by their marks
(`integration` and `snowflake`), runs them folder by folder, fails on any failed or
skipped test, drops what the run made (every object name starts with
`FLUID_GATE_<run>`), and writes a report under `build/snowflake-live-gate/`. Besides
`FLUID_IAC_LIVE_SNOWFLAKE`, it sets `FLUID_POLICY_LIVE_DB_PREFIX` and
`FLUID_SNOWFLAKE_TEST_PREFIX` so each harness names its objects from the run. The role
also needs `USAGE` on the warehouse it signs in with, because the live tests create and
drop a scratch warehouse and roles, and the iac tier creates and drops an Iceberg external
volume (hence `CREATE EXTERNAL VOLUME ON ACCOUNT`; the sweep handles volumes too), and the
output_ports tier creates a scratch database with a seeded table and signs in the way the
output-port server does: with the key file and, when the key has one, the passphrase from
`SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`. The account
must be Enterprise Edition or higher: the masking-policy and row-access-policy live tests skip
on Standard, and a skip fails the gate. OpenTofu (`tofu`) must be on PATH, and the gate
refuses to start without it. One file runs alone with
`FLUID_IAC_LIVE_SNOWFLAKE=1 .venv/bin/pytest <file>`.

What the gate says about a run:

- `passed` is for the whole gate only, on a clean tree. A run narrowed with `--tier`, with
  arguments after `--`, or with `--allow-skips`, or one let through with `--allow-dirty` on a
  tree with uncommitted changes, ends in `partial` and names why, for example
  `partial (tiers policy, cli; extra pytest arguments; skips allowed)` or
  `partial (uncommitted changes)`. The exit code is still 0
  when everything that ran passed. A line starting `options:` at the start of the run lists the
  non-default options, which also shows a stray `ARGS` that `make` took from the environment.
  `report.json` records `selected_tiers`, `all_tiers`, `pytest_args`, `allow_skips` and
  `allow_dirty`.
- A tier that runs past `--tier-timeout`, a process left running in its group after pytest
  ended (which also fails the tier), and Ctrl-C, SIGTERM or a closed terminal, stop the tier's
  whole process group: SIGINT first, so pytest runs its fixture teardown, then SIGTERM, then
  SIGKILL. The gate then waits for statements already sent to the account to finish and sweeps.
  The sweep and the report ignore a second signal. A gate started with `nohup` keeps ignoring
  SIGHUP and runs on after the terminal closes.
- The sweep drops only what the session role owns. Its final listing covers every object of the
  run's family, also one that another role owns: that object is reported as not dropped, and
  the gate does not say "nothing left". Run `--sweep-only FLUID_GATE_<run>` as the role that
  made the objects.
- The gate and every sweep, including the one that ends a run and `--sweep-only`, refuse an admin role, also one that reaches the session through a
  grant or a default secondary role (use a test user that holds none of them, or turn off the
  user's default secondary roles).
- Exit codes, in the order they win: 2 the gate could not start, 3 the sweep left objects or
  could not run (also after an interrupt), 130 interrupted with a clean sweep, 1 a test failed
  or skipped, 0 passed or partial. For 3 and 130 the last lines give the command that runs the
  sweep again.
- `build/snowflake-live-gate/<run>/` is created with mode 0700: its `.log` and `.xml` files are
  pytest output that is not scrubbed.

## New Test Coverage (Recent Additions)

### ✅ diff Command Tests (`tests/cli/test_diff.py`)
- Command registration and argument parsing
- Drift detection (added/removed/unchanged resources)
- State file comparison
- Exit codes with `--exit-on-drift` flag
- Report format validation
- Resource ID extraction logic

**Key Tests:**
- `test_diff_with_no_state_shows_all_added()` - No previous state
- `test_diff_detects_removed_resources()` - Resource removal detection
- `test_diff_exit_code_with_drift()` - CI/CD integration
- `test_diff_output_format()` - Report structure validation

### ✅ product-add Command Tests (`tests/cli/test_product_add.py`)
- Adding sources with all options
- Adding exposures with descriptions
- Adding data quality checks
- Deduplication logic
- Contract modification
- JSON output validation

**Key Tests:**
- `test_add_source_to_contract()` - Source addition
- `test_add_exposure_to_contract()` - Exposure addition
- `test_deduplication_on_add()` - Duplicate handling
- `test_get_section_key()` - Section mapping

### ✅ Error Framework Tests (`tests/test_error_framework.py`)
- Error codes (E001-E999)
- Error categories and severity
- Auto-fix capabilities
- CI/CD formatting
- Helper functions
- Exception conversion

**Key Tests:**
- `test_fluid_error_with_auto_fix()` - Auto-fix execution
- `test_format_error_for_ci_github()` - GitHub Actions format
- `test_handle_exception_converts_file_not_found()` - Exception wrapping
- `test_create_provider_error_gcp()` - Provider-specific errors

## Test Coverage Summary

### Coverage by Component

| Component | Files | Tests | Coverage |
|-----------|-------|-------|----------|
| CLI Commands | 24 | 450+ | 95%+ |
| Runtimes | 1 | 12 | 85%+ |
| Error Framework | 1 | 40+ | 100% |
| Policy Engine | 2 | 20+ | 90%+ |
| **Total** | **28+** | **520+** | **93%+** |

## Running Tests with Coverage

```bash
# Generate coverage report
python tests/test_runner.py --coverage

# View HTML report
# Windows:
start runtime\coverage\index.html

# macOS/Linux:
open runtime/coverage/index.html
```

## Test Development

### Using Base Test Class

All CLI tests should extend `CLITestCase`:

```python
from tests.cli.base_test import CLITestCase

class TestMyCommand(CLITestCase):
    def test_command_works(self):
        contract_path = self.create_test_contract()
        args = self.mock_args(contract=str(contract_path))
        logger = self.mock_logger()
        
        result = my_command.run(args, logger)
        self.assertEqual(result, 0)
```

### Available Utilities

- `create_test_contract()` - Generate test contracts
- `create_test_plan()` - Generate test plans
- `mock_logger()` - Mock logger instance
- `mock_args()` - Mock command arguments
- `assert_json_output()` - Validate JSON
- `assert_file_exists()` - Check files
- `assert_file_contains()` - Check content

## Continuous Integration

### GitHub Actions

```yaml
- name: Run tests with coverage
  run: python tests/test_runner.py --coverage
  
- name: Upload coverage
  uses: codecov/codecov-action@v3
```

### Pre-commit Hook

```bash
#!/bin/bash
python tests/test_runner.py --cli --verbose 1
```

## Test Categories

### 🖥️ CLI Tests (`tests/cli/`)
Core CLI commands, validation, planning, drift detection

### ⚙️ Runtime Tests (`tests/runtimes/`)
dbt, Dataform, and other runtime integrations

### 🔒 Policy Tests (`tests/test_policy_*.py`)
Policy engine, compliance, guardrails

### 🐛 Error Tests (`tests/test_error_framework.py`)
Error handling, codes, formatting, auto-fix

### 🔄 Integration Tests
End-to-end workflows, multi-component tests

## Documentation

See [TESTING_GUIDE.md](./TESTING_GUIDE.md) for:
- Detailed testing guide
- Writing new tests
- Best practices
- Troubleshooting
- Performance testing
- Contributing guidelines

## Recent Improvements

✅ **December 2025:**
- Added comprehensive tests for new `diff` command
- Added tests for `product-add` command with deduplication
- Added Dataform runtime integration tests
- Enhanced error framework tests (40+ test cases)
- Created comprehensive testing guide
- Improved test runner with coverage support

## Next Steps

- [ ] Add integration tests for multi-command workflows
- [ ] Add performance benchmarks for large contracts
- [ ] Add load tests for concurrent operations
- [ ] Expand provider-specific tests
- [ ] Add E2E tests with real cloud resources (optional)

## Support

For issues or questions about testing:
1. Check [TESTING_GUIDE.md](./TESTING_GUIDE.md)
2. Review existing test files for patterns
3. Check test output for specific errors

### Report Locations
Reports are saved to `runtime/test_runs/run_TIMESTAMP/`:
- `consolidated_test_report.html` - Interactive HTML report
- `consolidated_test_report.json` - Machine-readable results

## Design Philosophy

This consolidated test structure emphasizes:

1. **Command Visibility**: Every test clearly shows the exact command being executed
2. **Clean Structure**: Organized by logical test categories
3. **Shared Utilities**: Common framework eliminates code duplication
4. **Rich Reporting**: HTML reports focus on usability over complex summaries
5. **Easy Integration**: Works with existing `fluid admin test` command
6. **Individual Execution**: Each test file can run independently

## Migration from Legacy Tests

The new structure replaces these legacy test scripts:
- `scripts/run_all_tests.py` ❌
- `scripts/test_all.py` ❌  
- `scripts/ultimate_test_suite.py` ❌

All functionality has been consolidated into the new structure with improved:
- Organization and maintainability
- Report quality and command visibility
- Execution consistency and reliability

## Integration with Admin Command

The `fluid admin test` command automatically detects and uses the new consolidated test structure when available, falling back to legacy scripts for backward compatibility.

### Quick Mode Mapping
- `fluid admin test --quick` runs: CLI + Admin test categories
- `fluid admin test` (full) runs: All test categories

## Adding New Tests

To add new tests:

1. **Choose the appropriate category** (cli, core, templates, providers, integration)
2. **Add test definitions** to the corresponding `get_*_tests()` function
3. **Follow the test structure**: 
   ```python
   {
       'name': 'Test Name',
       'description': 'What this test validates',
       'command': ['command', 'args'],
       'expect_success': True  # or False for negative tests
   }
   ```
4. **Test individually** before committing: `python tests/category/test_file.py`

The shared framework handles all execution, reporting, and integration automatically.
