**LocalStack version**: 2026.8.2 (`localstack/localstack:2026.8.2`)
**Client**: boto3 / botocore 1.44.17

### Summary

botocore 1.44.17 switched Athena from the JSON 1.1 protocol to REST-JSON
(changelog: "The AWS SDKs for Athena now use the REST-JSON format").
LocalStack cannot route the new requests, so every Athena call from a
current AWS SDK fails.

### Steps to reproduce

```bash
pip install 'botocore==1.44.17' 'boto3==1.44.17'
python - <<'PY'
import boto3
athena = boto3.client(
    "athena", endpoint_url="http://localhost:4566", region_name="us-east-1",
    aws_access_key_id="test", aws_secret_access_key="test",
)
athena.start_query_execution(
    QueryString="SELECT 1",
    ResultConfiguration={"OutputLocation": "s3://results/"},
)
PY
```

Expected: a `QueryExecutionId`, as with botocore 1.44.16.

Observed:

```
botocore.exceptions.ClientError: An error occurred (InternalError) when
calling the StartQueryExecution operation (reached max retries: 2):
exception while calling athena with unknown operation: An unknown error
occurred when trying to parse the request.
```

### Likely cause

A rest-json call no longer carries `X-Amz-Target: AmazonAthena.StartQueryExecution`;
it is a REST-JSON request whose operation is named by its method and path.
LocalStack's service specs for Athena still describe JSON 1.1, so the
operation cannot be resolved.

### Expected behaviour

Athena requests in either protocol are accepted, as AWS accepts both.
