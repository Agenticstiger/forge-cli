# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Validation result caching system.

Provides efficient caching of validation results to reduce API calls and improve
performance, especially in CI/CD environments.
"""

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from fluid_build.providers.validation_provider import ResourceSchema, ValidationResult
from fluid_build.util.masked_values import mask_stored

# Part of every schema's cache key. Raise it when a provider's schema read changes the type
# text it writes (BigQuery now states a column's precision, scale and length), so a schema
# cached before is read as a miss instead of being compared with a declaration it cannot answer.
_TYPE_TEXT_VERSION = 2


class ValidationCache:
    """
    Cache for validation results and resource schemas.

    Stores validation results to disk with configurable TTL to avoid
    repeated expensive API calls to cloud providers.
    """

    def __init__(self, cache_dir: Optional[Path] = None, ttl: int = 3600):
        """
        Initialize validation cache.

        Args:
            cache_dir: Directory to store cache files (default: ~/.fluid/cache)
            ttl: Time-to-live in seconds for cache entries (default: 1 hour)
        """
        if cache_dir is None:
            cache_dir = Path.home() / ".fluid" / "cache"

        self.cache_dir = Path(cache_dir)
        self.ttl = ttl
        self._ensure_cache_dir()

    def _ensure_cache_dir(self):
        """Create cache directory if it doesn't exist"""
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _get_cache_key(self, resource_fqn: str, provider: str) -> str:
        """
        Generate cache key for a resource.

        Args:
            resource_fqn: Fully qualified resource name
            provider: Provider name (gcp, snowflake, etc.)

        Returns:
            Cache key (hash of resource and provider)
        """
        key_string = f"{provider}:{resource_fqn}:types{_TYPE_TEXT_VERSION}"
        return hashlib.sha256(key_string.encode()).hexdigest()

    def _get_cache_path(self, cache_key: str) -> Path:
        """Get file path for cache entry"""
        return self.cache_dir / f"{cache_key}.json"

    def get_schema(self, resource_fqn: str, provider: str) -> Optional[ResourceSchema]:
        """
        Retrieve cached resource schema.

        Args:
            resource_fqn: Fully qualified resource name
            provider: Provider name

        Returns:
            ResourceSchema if cached and fresh, None otherwise
        """
        return self.get_schema_and_age(resource_fqn, provider)[0]

    def get_schema_and_age(
        self, resource_fqn: str, provider: str
    ) -> Tuple[Optional[ResourceSchema], Optional[float]]:
        """The cached schema and how many seconds ago it was written, or ``(None, None)`` when
        no fresh entry holds one. A caller that reports a check this schema answered says how
        old it is: the table may have changed since."""
        cache_key = self._get_cache_key(resource_fqn, provider)
        cache_path = self._get_cache_path(cache_key)

        try:
            cache_age = time.time() - cache_path.stat().st_mtime
        except FileNotFoundError:
            return None, None
        if cache_age > self.ttl:
            # Cache expired, remove it (another run may have removed it first)
            cache_path.unlink(missing_ok=True)
            return None, None

        # Load and parse cache
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))

            # Reconstruct ResourceSchema
            from fluid_build.providers.validation_provider import FieldSchema, ResourceType

            fields = [
                FieldSchema(
                    name=f["name"],
                    type=f["type"],
                    mode=f.get("mode", "NULLABLE"),
                    description=f.get("description"),
                )
                for f in data.get("fields", [])
            ]

            schema = ResourceSchema(
                resource_type=ResourceType(data["resource_type"]),
                fully_qualified_name=data["fully_qualified_name"],
                fields=fields,
                row_count=data.get("row_count"),
                size_bytes=data.get("size_bytes"),
                last_modified=data.get("last_modified"),
                metadata=data.get("metadata", {}),
            )
            return schema, cache_age
        except Exception:
            # If cache is corrupted, remove it
            cache_path.unlink(missing_ok=True)
            return None, None

    def set_schema(self, resource_fqn: str, provider: str, schema: ResourceSchema):
        """
        Store resource schema in cache.

        Args:
            resource_fqn: Fully qualified resource name
            provider: Provider name
            schema: ResourceSchema to cache
        """
        cache_key = self._get_cache_key(resource_fqn, provider)
        cache_path = self._get_cache_path(cache_key)

        # Convert schema to dict
        data = {
            "resource_type": schema.resource_type.value,
            "fully_qualified_name": schema.fully_qualified_name,
            "fields": [
                {"name": f.name, "type": f.type, "mode": f.mode, "description": f.description}
                for f in schema.fields
            ],
            "row_count": schema.row_count,
            "size_bytes": schema.size_bytes,
            "last_modified": schema.last_modified,
            "metadata": schema.metadata,
        }

        # Write to cache
        cache_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        self._remove_expired()

    def _remove_expired(self) -> None:
        """Remove the entries older than the TTL.

        An entry is otherwise removed only when its own key is read again, and a key that never
        comes back stays for ever: a local file's key holds its modification time, so each
        rewrite of the file made one.
        """
        now = time.time()
        for entry in self.cache_dir.glob("*.json"):
            try:
                if now - entry.stat().st_mtime > self.ttl:
                    entry.unlink()
            except OSError:
                continue  # another run removed it first

    def invalidate(self, resource_fqn: str, provider: str):
        """
        Invalidate cache entry for a resource.

        Args:
            resource_fqn: Fully qualified resource name
            provider: Provider name
        """
        cache_key = self._get_cache_key(resource_fqn, provider)
        cache_path = self._get_cache_path(cache_key)

        if cache_path.exists():
            cache_path.unlink()

    def clear(self):
        """Clear all cache entries"""
        for cache_file in self.cache_dir.glob("*.json"):
            cache_file.unlink()

    def get_cache_stats(self) -> Dict[str, Any]:
        """
        Get cache statistics.

        Returns:
            Dictionary with cache stats
        """
        # Ensure cache directory exists
        self._ensure_cache_dir()

        cache_files = list(self.cache_dir.glob("*.json"))
        total_files = len(cache_files)

        fresh_count = 0
        stale_count = 0
        total_size = 0

        current_time = time.time()

        for cache_file in cache_files:
            cache_age = current_time - cache_file.stat().st_mtime
            total_size += cache_file.stat().st_size

            if cache_age <= self.ttl:
                fresh_count += 1
            else:
                stale_count += 1

        return {
            "total_entries": total_files,
            "fresh_entries": fresh_count,
            "stale_entries": stale_count,
            "total_size_bytes": total_size,
            "cache_dir": str(self.cache_dir),
            "ttl_seconds": self.ttl,
        }


def _join_key(text: Any, key: bytes) -> str:
    """The HMAC-SHA256 of ``text`` under the history's own key: a key to join records on that does
    not depend on which credential values were registered when a record was written.

    Keyed, because a record's text is masked and a plain digest beside it would let anyone who reads
    the file confirm a guess at the value the mask hides. A password in a URI is masked by position
    first, so the digest never holds one either.
    """
    import hmac

    from fluid_build.observability.secret_redactor import _redact_url_userinfo

    return hmac.new(
        key, _redact_url_userinfo(str(text)).encode("utf-8"), hashlib.sha256
    ).hexdigest()


class ValidationResultHistory:
    """
    Track validation results over time for drift detection.

    Stores validation results in append-only log format for historical analysis.
    """

    def __init__(self, history_dir: Optional[Path] = None):
        """
        Initialize validation history tracker.

        Args:
            history_dir: Directory to store history files (default: ./runtime)
        """
        if history_dir is None:
            history_dir = Path("runtime")

        self.history_dir = Path(history_dir)
        self.history_file = self.history_dir / "validation-history.jsonl"
        self._key_file = self.history_dir / "validation-history.key"
        self._ensure_history_dir()

    def _read_join_key(self) -> Optional[bytes]:
        """The key file's bytes, or ``None`` when there is none (yet) or it cannot be read."""
        try:
            data = self._key_file.read_bytes()
        except OSError:
            return None
        return data if len(data) >= 32 else None

    def _join_secret(self) -> Optional[bytes]:
        """The history's own random key (owner-only file), made on first use; ``None`` when it can
        be neither read nor made, and records then join on their text alone."""
        import os
        import secrets

        data = self._read_join_key()
        if data is not None:
            return data
        try:
            fd = os.open(self._key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return self._read_join_key()  # another process made it first
        except OSError:
            return None
        data = secrets.token_bytes(32)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return data

    def _ensure_history_dir(self):
        """Create history directory if it doesn't exist"""
        self.history_dir.mkdir(parents=True, exist_ok=True)

    def record_validation(self, contract_path: str, result: ValidationResult, provider: str):
        """
        Record a validation result.

        Args:
            contract_path: Path to contract file
            result: ValidationResult to record
            provider: Provider name
        """
        from datetime import datetime

        record = {
            "timestamp": datetime.now().isoformat(),
            "contract": contract_path,
            "provider": provider,
            "resource": result.resource_name,
            "success": result.success,
            "error_count": len([i for i in result.issues if i.severity == "error"]),
            "warning_count": len([i for i in result.issues if i.severity == "warning"]),
            "issues": [
                {
                    "severity": issue.severity,
                    "category": issue.category,
                    "message": issue.message,
                    "path": issue.path,
                }
                for issue in result.issues
            ],
        }

        # Append to history file. The record stays on disk, and quotes the contract.
        try:
            with self.history_file.open("a", encoding="utf-8") as f:
                masked = mask_stored(record)
                # What :meth:`detect_drift` joins on, added after the masking so no registered
                # value can rewrite a digest. The text above is masked as the record is, so which
                # values were registered when it was written decides how it reads; the digests do
                # not, and a URI's password is out of them (``_join_key``).
                secret = self._join_secret()
                if secret is not None:
                    masked["contract_key"] = _join_key(contract_path, secret)
                    masked["resource_key"] = _join_key(result.resource_name, secret)
                f.write(json.dumps(masked) + "\n")
        except Exception as e:
            # Log but don't fail validation if history recording fails
            import logging

            logging.getLogger("fluid.validation.history").warning(
                f"Failed to record validation history: {e}"
            )

    def get_recent_validations(self, limit: int = 10) -> list:
        """
        Get recent validation results.

        Args:
            limit: Maximum number of results to return

        Returns:
            List of recent validation records
        """
        if not self.history_file.exists():
            return []

        # Read last N lines
        with self.history_file.open("r", encoding="utf-8") as f:
            lines = f.readlines()

        recent_lines = lines[-limit:] if len(lines) > limit else lines
        return [json.loads(line) for line in recent_lines]

    def _matcher(self, contract_path: str, resource_name: str) -> Callable[[Dict[str, Any]], bool]:
        """Whether a record is the history of ``contract_path`` and ``resource_name``: its digests
        equal the query's (written by this version, whatever was registered at the time), or its
        text is the query as written (written while a value was unknown) or as masked now
        (written while it was known)."""
        secret = self._join_secret()
        wanted = (
            (_join_key(contract_path, secret), _join_key(resource_name, secret))
            if secret is not None
            else None
        )
        keys = mask_stored({"contract": contract_path, "resource": resource_name})
        contract_forms = {contract_path, keys["contract"]}
        resource_forms = {resource_name, keys["resource"]}

        def same(record: Dict[str, Any]) -> bool:
            if wanted is not None and "contract_key" in record:
                return (record["contract_key"], record.get("resource_key")) == wanted
            return record["contract"] in contract_forms and record["resource"] in resource_forms

        return same

    def detect_drift(
        self, contract_path: str, resource_name: str, lookback: int = 5
    ) -> Dict[str, Any]:
        """
        Detect drift in validation results over time.

        Args:
            contract_path: Path to contract file
            resource_name: Resource to check
            lookback: Number of historical validations to analyze

        Returns:
            Drift analysis results
        """
        if not self.history_file.exists():
            return {"drift_detected": False, "message": "No historical data"}
        # The records are masked when written (record_validation), so the keys are masked as
        # the record's own fields are: under the same names, a plain identifier stays as it is.
        # A record is the same history as the query when its digests equal the query's (written by
        # this version, whatever was registered at the time), or its text is the query as written
        # (written while the value was unknown) or as masked now (written while it was known).
        same_history = self._matcher(contract_path, resource_name)

        # Find relevant validations
        relevant_validations = []
        with self.history_file.open("r", encoding="utf-8") as f:
            for line in f:
                record = json.loads(line)
                if same_history(record):
                    relevant_validations.append(record)

        if len(relevant_validations) < 2:
            return {"drift_detected": False, "message": "Insufficient historical data"}

        # Analyze recent validations
        recent = relevant_validations[-lookback:]

        # Check for degradation
        error_counts = [v["error_count"] for v in recent]
        _warning_counts = [v["warning_count"] for v in recent]  # noqa: F841

        # Detect increasing error trend
        if len(error_counts) >= 2:
            if error_counts[-1] > error_counts[0]:
                return {
                    "drift_detected": True,
                    "type": "degradation",
                    "message": f"Error count increased from {error_counts[0]} to {error_counts[-1]}",
                    "previous_errors": error_counts[0],
                    "current_errors": error_counts[-1],
                }

        # Check for new issues
        latest = recent[-1]
        if len(recent) > 1:
            previous = recent[-2]
            latest_categories = {i["category"] for i in latest["issues"]}
            previous_categories = {i["category"] for i in previous["issues"]}

            new_categories = latest_categories - previous_categories
            if new_categories:
                return {
                    "drift_detected": True,
                    "type": "new_issues",
                    "message": f"New issue categories detected: {', '.join(new_categories)}",
                    "new_categories": list(new_categories),
                }

        return {"drift_detected": False, "message": "No significant drift detected"}
