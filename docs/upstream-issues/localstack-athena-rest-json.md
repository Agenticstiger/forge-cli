# Upstream issue draft: LocalStack Athena and the rest-json protocol

Not filed. Kept here so the decision to file it, and where, is made once.

From botocore 1.44.17 (released 2026-12-01) the AWS SDKs call Athena over
the REST-JSON protocol instead of JSON 1.1. The botocore changelog entry for
`athena` says so: "The AWS SDKs for Athena now use the REST-JSON format."
LocalStack 2026.8.2 still finds an Athena operation by the `X-Amz-Target`
header that only JSON 1.1 requests carry, so every Athena call from a
current SDK fails before LocalStack reaches its Athena provider:

```
botocore.exceptions.ClientError: An error occurred (InternalError) when
calling the StartQueryExecution operation (reached max retries: 2):
exception while calling athena with unknown operation: An unknown error
occurred when trying to parse the request.
```

The forge-cli test
`tests/iac/test_iac_aws_localstack_e2e.py::test_athena_can_address_iceberg_table_via_glue_catalog`
passed with botocore 1.44.16 and has failed on every run with 1.44.17. It is
now a strict xfail whenever the installed botocore speaks rest-json to
Athena, so it turns red (XPASS) once a LocalStack image that parses the new
protocol is pinned in `.github/workflows/integration-emulated-heavy.yml`:
remove the mark then.

Nothing in forge-cli itself calls Athena through the SDK; real AWS accepts
both protocols. Only the emulated lane is affected.

## Before filing

- Check the newest LocalStack image (2026.11.2 was the newest tag on
  2026-12-03) against a current botocore: the fix may already be released.
  If it is, bump the pinned image instead of filing.
- LocalStack's public GitHub repository is archived and the Pro repository is
  private; file through LocalStack's support portal or community Slack, as
  `localstack-lakeformation-grant-auth.md` describes.

The text to paste is in `localstack-athena-rest-json.body.md`.
