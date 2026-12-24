# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One table for the questions a name is asked.

* ``is_credential_variable_name``: may a contract's ``{{ env.NAME }}`` be filled in?
* ``is_sensitive_key_name``: is a key, of a mapping or a log line, shaped like a credential's?
* ``masked_values._is_credential_key``: is the value under this key of a document a secret?

They differ on purpose, and all start from the word list in ``secret_redactor``.
"""

from __future__ import annotations

import pytest

from fluid_build.credentials.protected_env import (
    ENDPOINT_CREDENTIAL_GROUPS,
    UNLISTED_LLM_ENDPOINTS,
)
from fluid_build.observability.secret_redactor import (
    is_credential_variable_name,
    is_sensitive_key_name,
)
from fluid_build.util.masked_values import _is_credential_key

pytestmark = [pytest.mark.unit]

# name: (variable held back, key shaped like a credential's, value under it a secret)
_ANSWERS = {
    "DB_PASSWORD": (True, True, True),
    "DB_PASS": (True, True, True),
    "GITHUB_PAT": (True, True, True),
    "DB_SECRET_ARN": (True, True, True),
    "SNOWFLAKE_PRIVATE_KEY": (True, True, True),
    "GOOGLE_APPLICATION_CREDENTIALS": (True, True, True),
    # Held back by the suffix, or by the whole name.
    "FLUID_ENCRYPTION_KEY": (True, False, False),
    "AZURE_PRIMARY_KEY": (True, False, False),
    "TEAM_KEY": (True, False, False),
    "APP_PWD": (True, False, False),
    "GCP_SERVICE_ACCOUNT_JSON": (True, False, False),
    "GOOGLE_SERVICE_ACCOUNT_JSON": (True, False, False),
    "GOOGLE_CLOUD_KEYFILE_JSON": (True, False, False),
    "GCLOUD_KEYFILE_JSON": (True, False, False),
    "SNOWFLAKE_CONNECTIONS": (True, False, False),
    "SNOWFLAKE_PASSCODE": (True, False, False),
    "COSIGN_PKCS11_PIN": (True, False, False),
    "IDENTITY_HEADER": (True, False, False),
    # The value under such a key is no secret, but the variable is not a contract's to read.
    "FLUID_PII_MEMBERS_KEY": (True, True, False),
    "FLUID_DISTORTION_GYM": (True, True, False),
    "AWS_ACCESS_KEY_ID": (True, True, False),
    "SECRET_NAME": (True, True, False),
    "TOKEN_URL": (True, True, False),
    "PASSWORD_FILE": (True, True, False),
    "AUTH_TYPE": (True, True, False),
    # The word before KEY says it is no secret.
    "KMS_KEY": (False, False, False),
    "WAREHOUSE_KMS_KEY": (False, False, False),
    "SIGNING_PUBLIC_KEY": (False, False, False),
    "PARTITION_KEY": (False, False, False),
    "SORT_KEY": (False, False, False),
    # A working directory. ``PWD`` alone is also how a password is written in short.
    "OLDPWD": (False, False, False),
    "PWD": (True, True, True),
    # Settings.
    "STAGE": (False, False, False),
    "S3_BUCKET": (False, False, False),
    "MONKEY": (False, False, False),
    "KEYSPACE": (False, False, False),
}


#: Credentials by the dotenv policy whose value is no secret: a path, a name or a setting.
_POINTS_TO_ONE = {
    "AZURE_CLIENT_CERTIFICATE_PATH",
    "BIGQUERY_KEYFILE_PATH",
    "DATABRICKS_CONFIG_PROFILE",
    "GCP_KEYFILE",
    "PGPASSFILE",
    "PGSSLKEY",
}


def test_every_credential_of_the_dotenv_policy_is_held_back():
    """A name added there needs an answer here: held back, or a value that is no secret."""
    groups = (*ENDPOINT_CREDENTIAL_GROUPS, UNLISTED_LLM_ENDPOINTS)
    names = {name for group in groups for name in group.credentials}
    filled_in = {name for name in names if not is_credential_variable_name(name)}
    assert filled_in == _POINTS_TO_ONE


@pytest.mark.parametrize("name", sorted(_ANSWERS))
def test_the_answers_for_a_name(name):
    assert (
        is_credential_variable_name(name),
        is_sensitive_key_name(name),
        _is_credential_key(name),
    ) == _ANSWERS[name]


@pytest.mark.parametrize(
    "name",
    [
        "fluid_encryption_key",
        "Team-Key",
        "TEAM_\u200bKEY",
        "TEAM.KEY",
        "DB_PA\u017f\u017fWORD_2",
    ],
)
def test_a_variable_is_read_as_it_shows(name):
    assert is_credential_variable_name(name)


def test_an_operator_namespace_wins_over_a_harmless_word():
    assert is_credential_variable_name("FLUID_PII_PUBLIC_KEY")
