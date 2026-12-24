# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The record of a forge stays in the model file: masked, and out of what a model reads."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli.mcp.dispatch import _call_tool
from fluid_build.cli.mcp.models import TOOL_CAPABILITIES
from fluid_build.copilot.agents.base import BaseStageAgent, StageSession
from fluid_build.copilot.agents.contract_forge_agent import ContractForgeAgent
from fluid_build.copilot.agents.coordinator import StageCoordinator
from fluid_build.copilot.agents.modeler_agent import ModelerAgent
from fluid_build.copilot.confidence import AnnotationLog, ClaimProvenance
from fluid_build.copilot.forge_record import claims
from fluid_build.copilot.schemas.intent import BusinessIntent, DataProduct, Dimensions, Grain
from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
from fluid_build.copilot.store.backends.null import NullBackend

pytestmark = pytest.mark.unit

_INTENT = BusinessIntent(
    data_product=DataProduct(name="library_loans", domain="library"),
    grain=Grain(entity="loan", time_dimension="loan_date"),
    dimensions=Dimensions(entities=["member", "book"]),
)


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)


def _logical(**session: Any) -> LogicalDraft:
    result = StageCoordinator().from_intent(
        StageSession(store=NullBackend(), **session), intent=_INTENT, technique="dimensional"
    )
    return result.logical


def test_a_secret_in_a_repair_is_masked_in_the_record_and_in_the_label() -> None:
    secret = "sw0rdf1sh-library"  # pragma: allowlist secret
    session = StageSession(store=NullBackend())
    session.record_repair(
        stage="modeler",
        reason="schema_validation_failed",
        detail=f"input_value='postgresql://reader:{secret}@db.library.example/loans'",
    )
    logical = _logical()

    labels = ContractForgeAgent().forge_contract(session, logical=logical)["labels"]

    record = logical.source_summary["forge_record"]
    assert "db.library.example" in record["repairs"][0]["detail"]
    assert "db.library.example" in labels["agenticRepairDetails"]
    assert secret not in json.dumps(record) and secret not in json.dumps(labels)


def test_a_secret_is_masked_before_a_long_repair_is_cut() -> None:
    session = StageSession(store=NullBackend())
    secret = "sw0rdf1sh-library"  # pragma: allowlist secret
    text = "x" * 470 + f" postgresql://reader:{secret}@db.library.example/loans"

    session.record_repair(stage="modeler", reason="schema", detail=text)
    session.record_repair(
        stage="modeler", reason="schema", detail=ModelerAgent._schema_error_detail(ValueError(text))
    )

    assert "sw0r" not in json.dumps(session.repair_events)


def test_tables_named_like_a_token_stay_apart() -> None:
    log = AnnotationLog()
    tables = ["BSA_suspicious_activity_report", "BSA_suspicious_activity_review"]
    for table in tables:
        log.annotate(
            f"dv2.hubs.{table}.business_key_columns",
            provenance=ClaimProvenance(kind="ddl_constraint", ref=f"input:{table}#PK"),
        )
    log.annotate(
        "metadata.owner",
        provenance=ClaimProvenance(
            kind="catalog_tag",
            ref="postgresql://reader:sw0rdf1sh@db.library.example/loans",  # pragma: allowlist secret
        ),
    )

    first, second, owner = claims(log)

    assert [first["path"].split(".")[2], second["path"].split(".")[2]] == tables
    assert first["sources"][0]["ref"] == f"input:{tables[0]}#PK"
    assert "sw0rdf1sh" not in owner["sources"][0]["ref"]


def test_a_long_repair_is_whole_in_the_record_and_short_in_the_label() -> None:
    session = StageSession(store=NullBackend())
    detail = "a loan names no member; " * 20
    session.record_repair(stage="modeler", reason="schema_validation_failed", detail=detail)
    logical = _logical()

    labels = ContractForgeAgent().forge_contract(session, logical=logical)["labels"]

    assert logical.source_summary["forge_record"]["repairs"][0]["detail"] == detail
    assert len(labels["agenticRepairDetails"]) == 256
    assert labels["agenticRepairDetails"].endswith("...")


def test_the_command_writes_every_claim_into_the_model_file(tmp_path: Path) -> None:
    ddl = tmp_path / "library.sql"
    ddl.write_text("CREATE TABLE members (member_id INT PRIMARY KEY, joined DATE);")
    written = tmp_path / "library.fluid.yaml"

    code = main(
        ["forge", "data-model", "from-ddl", "--ddl", str(ddl), "-o", str(written), "--no-cache"]
    )

    assert code == 0
    labels = yaml.safe_load(written.read_text(encoding="utf-8"))["labels"]
    model = json.loads((tmp_path / labels["modelSidecar"]).read_text(encoding="utf-8"))
    rows = model["source_summary"]["forge_record"]["provenance"]
    assert rows and all(row["sources"] for row in rows)
    assert labels["provenance"].startswith(f"{len(rows)} claims, ")
    assert "forge_record" not in (tmp_path / labels["modelDoc"]).read_text(encoding="utf-8")

    # A contract made from that model file is not the forge the record is about.
    reused = tmp_path / "branch.fluid.yaml"
    custom = ["--modeling-technique", "custom", "--logical-model", f"{written}.model.json"]
    command = ["forge", "data-model", "from-ddl", "--ddl", str(ddl), "-o", str(reused), *custom]
    assert main(command) == 0
    model = json.loads(Path(f"{reused}.model.json").read_text(encoding="utf-8"))
    assert "forge_record" not in model["source_summary"]


def test_the_tool_that_reads_a_model_file_leaves_the_record_out(tmp_path: Path) -> None:
    logical = _logical()
    path = tmp_path / "library.model.json"
    path.write_text(logical.model_dump_json(by_alias=True), encoding="utf-8")

    answer = _call_tool("read_logical_model", {"path": str(path)}, read_only=True)

    whole = json.loads(path.read_text(encoding="utf-8"))
    assert whole["source_summary"].pop("forge_record")["stages"]
    assert answer == whole
    assert "forge_record" in TOOL_CAPABILITIES["read_logical_model"].description


def test_no_prompt_carries_a_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider's answer may bring a record of its own: it is replaced, and none of it is in a
    prompt of the run or of the run after."""
    answer = _logical()
    answer.source_summary["forge_record"] = {"provenance": [{"path": "from-the-provider"}]}
    prompts: List[str] = []

    def call(self: Any, session: Any, **request: Any) -> Any:
        prompts.append(request["system_prompt"] + request["user_prompt"])
        if len(prompts) == 1:
            LogicalDraft.model_validate({"name": "library_loans"})
        return answer.model_copy(deep=True)

    monkeypatch.setattr(BaseStageAgent, "call", call)
    strict: Dict[str, Any] = {"llm_config": object(), "active_provider": "ollama"}

    first = _logical(require_llm=True, **strict)
    asked = len(prompts)
    _logical(require_llm=True, **strict)

    assert asked >= 2 and len(prompts) > asked
    assert not [p for p in prompts if "forge_record" in p or "from-the-provider" in p]
    record = first.source_summary["forge_record"]
    assert "from-the-provider" not in json.dumps(record)
    assert record["repairs"][0]["reason"] == "schema_validation_failed"
