# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for fluid_build.cli.viz_provider_actions — 0% coverage module.
Targets all public functions: visualize_provider_actions_dot,
visualize_provider_actions_html, _render_action_item, and
add_provider_actions_to_viz.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest

from fluid_build.cli.viz_provider_actions import (
    _render_action_item,
    add_provider_actions_to_viz,
    visualize_provider_actions_dot,
    visualize_provider_actions_html,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

SIMPLE_ACTIONS = [
    {
        "action_id": "act-001",
        "action_type": "create",
        "provider": "gcp",
        "resource": "my_table",
    },
    {
        "action_id": "act-002",
        "action_type": "update",
        "provider": "gcp",
        "resource": "other_table",
    },
]

MULTI_PROVIDER_ACTIONS = [
    {
        "action_id": "act-gcp-1",
        "action_type": "create",
        "provider": "gcp",
        "resource": "bq_table",
    },
    {
        "action_id": "act-aws-1",
        "action_type": "query",
        "provider": "aws",
        "resource": "s3_bucket",
    },
    {
        "action_id": "act-sf-1",
        "action_type": "transform",
        "provider": "snowflake",
        "resource": "sf_table",
    },
]

EMPTY_DEPS: dict = {}


# ---------------------------------------------------------------------------
# Tests: visualize_provider_actions_dot
# ---------------------------------------------------------------------------


class TestVisualizeProviderActionsDot:
    def test_returns_string(self):
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert isinstance(result, str)

    def test_contains_digraph_header(self):
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert "digraph ProviderActions {" in result

    def test_contains_closing_brace(self):
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert result.strip().endswith("}")

    def test_contains_action_ids(self):
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert '"act-001"' in result
        assert '"act-002"' in result

    def test_contains_provider_subgraph(self):
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert "subgraph cluster_gcp" in result

    def test_provider_label_uppercased(self):
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert 'label="GCP"' in result

    def test_contains_rankdir(self):
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert "rankdir=TB" in result

    def test_multiple_providers_create_multiple_subgraphs(self):
        result = visualize_provider_actions_dot(MULTI_PROVIDER_ACTIONS, EMPTY_DEPS)
        assert "subgraph cluster_gcp" in result
        assert "subgraph cluster_aws" in result
        assert "subgraph cluster_snowflake" in result

    def test_dependency_edges_rendered(self):
        deps = {"act-002": ["act-001"]}
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, deps)
        assert '"act-001" -> "act-002"' in result
        assert 'label="depends"' in result

    def test_sequential_order_edges_rendered_when_no_dependency(self):
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert '"act-001" -> "act-002"' in result
        assert 'label="then"' in result

    def test_order_edge_present_even_when_dependency_exists(self):
        # Both dependency and order edges are emitted (source does not deduplicate).
        deps = {"act-002": ["act-001"]}
        result = visualize_provider_actions_dot(SIMPLE_ACTIONS, deps)
        # The edge appears twice: once as dependency, once as "then" order edge.
        assert result.count('"act-001" -> "act-002"') == 2

    def test_execution_time_in_label_when_present(self):
        actions = [
            {
                "action_id": "act-t",
                "action_type": "create",
                "provider": "gcp",
                "resource": "tbl",
                "execution_time": 3.5,
            }
        ]
        result = visualize_provider_actions_dot(actions, EMPTY_DEPS)
        assert "(3.5s)" in result

    def test_fallback_color_for_unknown_provider(self):
        actions = [
            {
                "action_id": "act-x",
                "action_type": "create",
                "provider": "custom_cloud",
                "resource": "tbl",
            }
        ]
        result = visualize_provider_actions_dot(actions, EMPTY_DEPS)
        # Unknown provider uses fallback colour #607D8B
        assert "#607D8B" in result

    def test_known_provider_colors_used(self):
        for provider, color in [
            ("aws", "#FF9900"),
            ("azure", "#0078D4"),
            ("databricks", "#FF3621"),
            ("airflow", "#017CEE"),
        ]:
            actions = [
                {
                    "action_id": f"act-{provider}",
                    "action_type": "create",
                    "provider": provider,
                    "resource": "x",
                }
            ]
            result = visualize_provider_actions_dot(actions, EMPTY_DEPS)
            assert color in result, f"Expected colour {color} for provider {provider}"

    def test_action_type_color_applied(self):
        for atype, color in [
            ("delete", "#EA4335"),
            ("query", "#4285F4"),
            ("schedule", "#F538A0"),
            ("monitor", "#00ACC1"),
        ]:
            actions = [
                {
                    "action_id": f"act-{atype}",
                    "action_type": atype,
                    "provider": "gcp",
                    "resource": "r",
                }
            ]
            result = visualize_provider_actions_dot(actions, EMPTY_DEPS)
            assert color in result, f"Expected colour {color} for action type {atype}"

    def test_empty_actions_list(self):
        result = visualize_provider_actions_dot([], EMPTY_DEPS)
        assert "digraph ProviderActions {" in result

    def test_action_with_id_key_fallback(self):
        """Actions using 'id' key instead of 'action_id'."""
        actions = [{"id": "fallback-id", "type": "create", "provider": "gcp", "resource": "t"}]
        result = visualize_provider_actions_dot(actions, EMPTY_DEPS)
        assert '"fallback-id"' in result

    def test_action_resource_from_params(self):
        """resource falls back to params.table when 'resource' key absent."""
        actions = [
            {
                "action_id": "act-p",
                "action_type": "create",
                "provider": "gcp",
                "params": {"table": "param_table"},
            }
        ]
        result = visualize_provider_actions_dot(actions, EMPTY_DEPS)
        assert "param_table" in result

    def test_multiple_dependencies_per_action(self):
        actions = [
            {"action_id": "a", "action_type": "create", "provider": "gcp", "resource": "x"},
            {"action_id": "b", "action_type": "create", "provider": "gcp", "resource": "y"},
            {"action_id": "c", "action_type": "create", "provider": "gcp", "resource": "z"},
        ]
        deps = {"c": ["a", "b"]}
        result = visualize_provider_actions_dot(actions, deps)
        assert '"a" -> "c"' in result
        assert '"b" -> "c"' in result


# ---------------------------------------------------------------------------
# Tests: visualize_provider_actions_html
# ---------------------------------------------------------------------------


class TestVisualizeProviderActionsHtml:
    def test_returns_string(self):
        result = visualize_provider_actions_html(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert isinstance(result, str)

    def test_html_doctype_present(self):
        result = visualize_provider_actions_html(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert "<!DOCTYPE html>" in result

    def test_contains_dot_content(self):
        result = visualize_provider_actions_html(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert "digraph ProviderActions" in result

    def test_stat_total_actions(self):
        result = visualize_provider_actions_html(SIMPLE_ACTIONS, EMPTY_DEPS)
        # 2 actions — value appears in the stat block
        assert '<div class="stat-value">2</div>' in result

    def test_stat_providers_count(self):
        result = visualize_provider_actions_html(MULTI_PROVIDER_ACTIONS, EMPTY_DEPS)
        # 3 unique providers
        assert '<div class="stat-value">3</div>' in result

    def test_stat_dependencies_count(self):
        deps = {"act-002": ["act-001"]}
        result = visualize_provider_actions_html(SIMPLE_ACTIONS, deps)
        # 1 dependency edge
        assert '<div class="stat-value">1</div>' in result

    def test_action_items_rendered(self):
        result = visualize_provider_actions_html(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert "act-001" in result
        assert "act-002" in result

    def test_empty_actions_produces_valid_html(self):
        result = visualize_provider_actions_html([], EMPTY_DEPS)
        assert "<html>" in result
        assert "</html>" in result

    def test_graphviz_link_present(self):
        result = visualize_provider_actions_html(SIMPLE_ACTIONS, EMPTY_DEPS)
        assert "GraphvizOnline" in result


# ---------------------------------------------------------------------------
# Tests: _render_action_item
# ---------------------------------------------------------------------------


class TestRenderActionItem:
    def test_returns_html_string(self):
        action = {"action_id": "x1", "action_type": "create", "provider": "gcp"}
        html = _render_action_item(action, {})
        assert isinstance(html, str)
        assert "x1" in html

    def test_action_type_shown(self):
        action = {"action_id": "x2", "action_type": "delete", "provider": "aws"}
        html = _render_action_item(action, {})
        assert "delete" in html

    def test_provider_shown(self):
        action = {"action_id": "x3", "action_type": "query", "provider": "snowflake"}
        html = _render_action_item(action, {})
        assert "snowflake" in html

    def test_dependencies_shown_when_present(self):
        action = {"action_id": "x4", "action_type": "create", "provider": "gcp"}
        deps = {"x4": ["x1", "x3"]}
        html = _render_action_item(action, deps)
        assert "Depends on" in html
        assert "x1" in html
        assert "x3" in html

    def test_no_dependency_section_when_empty(self):
        action = {"action_id": "x5", "action_type": "create", "provider": "gcp"}
        html = _render_action_item(action, {})
        assert "Depends on" not in html

    def test_fallback_id_key(self):
        action = {"id": "fallback", "type": "update", "provider": "azure"}
        html = _render_action_item(action, {})
        assert "fallback" in html

    def test_unknown_keys_use_unknown_label(self):
        action = {}
        html = _render_action_item(action, {})
        assert "unknown" in html


# ---------------------------------------------------------------------------
# Tests: add_provider_actions_to_viz
# ---------------------------------------------------------------------------


class TestAddProviderActionsToViz:
    def _make_logger(self):
        return MagicMock(spec=logging.Logger)

    def test_returns_none_when_import_fails(self):
        logger = self._make_logger()
        with patch.dict("sys.modules", {"fluid_build.forge.core.provider_actions": None}):
            result = add_provider_actions_to_viz({}, logger)
        # ImportError path should return None
        assert result is None

    def test_returns_none_when_actions_list_empty(self):
        logger = self._make_logger()
        mock_parser = MagicMock()
        mock_parser.parse.return_value = []
        mock_parser_cls = MagicMock(return_value=mock_parser)

        fake_module = MagicMock()
        fake_module.ProviderActionParser = mock_parser_cls

        with patch.dict("sys.modules", {"fluid_build.forge.core.provider_actions": fake_module}):
            # Re-import inside the patch scope so the function picks up the mock
            from fluid_build.cli.viz_provider_actions import add_provider_actions_to_viz as fn

            result = fn({"some": "contract"}, logger)
        assert result is None

    def test_returns_actions_and_deps_tuple(self):
        logger = self._make_logger()

        mock_action = MagicMock()
        mock_action.action_id = "a1"
        mock_action.action_type = MagicMock()
        mock_action.action_type.value = "create"
        mock_action.provider = "gcp"
        mock_action.params = {"table": "my_table"}
        mock_action.depends_on = []

        mock_parser = MagicMock()
        mock_parser.parse.return_value = [mock_action]
        mock_parser_cls = MagicMock(return_value=mock_parser)

        fake_module = MagicMock()
        fake_module.ProviderActionParser = mock_parser_cls

        with patch.dict("sys.modules", {"fluid_build.forge.core.provider_actions": fake_module}):
            from fluid_build.cli.viz_provider_actions import add_provider_actions_to_viz as fn

            result = fn({"data": "contract"}, logger)

        assert result is not None
        actions_dicts, dependencies = result
        assert len(actions_dicts) == 1
        assert actions_dicts[0]["action_id"] == "a1"
        assert actions_dicts[0]["provider"] == "gcp"
        assert actions_dicts[0]["resource"] == "my_table"
        assert isinstance(dependencies, dict)

    def test_dependencies_populated_from_depends_on(self):
        logger = self._make_logger()

        action_a = MagicMock()
        action_a.action_id = "a"
        action_a.action_type = MagicMock()
        action_a.action_type.value = "create"
        action_a.provider = "gcp"
        action_a.params = {}
        action_a.depends_on = []

        action_b = MagicMock()
        action_b.action_id = "b"
        action_b.action_type = MagicMock()
        action_b.action_type.value = "update"
        action_b.provider = "gcp"
        action_b.params = {}
        action_b.depends_on = ["a"]

        mock_parser = MagicMock()
        mock_parser.parse.return_value = [action_a, action_b]
        mock_parser_cls = MagicMock(return_value=mock_parser)

        fake_module = MagicMock()
        fake_module.ProviderActionParser = mock_parser_cls

        with patch.dict("sys.modules", {"fluid_build.forge.core.provider_actions": fake_module}):
            from fluid_build.cli.viz_provider_actions import add_provider_actions_to_viz as fn

            result = fn({}, logger)

        assert result is not None
        _, dependencies = result
        assert dependencies["b"] == ["a"]

    def test_returns_none_on_unexpected_exception(self):
        logger = self._make_logger()

        mock_parser = MagicMock()
        mock_parser.parse.side_effect = RuntimeError("boom")
        mock_parser_cls = MagicMock(return_value=mock_parser)

        fake_module = MagicMock()
        fake_module.ProviderActionParser = mock_parser_cls

        with patch.dict("sys.modules", {"fluid_build.forge.core.provider_actions": fake_module}):
            from fluid_build.cli.viz_provider_actions import add_provider_actions_to_viz as fn

            result = fn({}, logger)

        assert result is None
        logger.error.assert_called_once()

    def test_resource_falls_back_to_bucket(self):
        logger = self._make_logger()

        mock_action = MagicMock()
        mock_action.action_id = "b1"
        mock_action.action_type = MagicMock()
        mock_action.action_type.value = "create"
        mock_action.provider = "aws"
        mock_action.params = {"bucket": "my_bucket"}
        mock_action.depends_on = []

        mock_parser = MagicMock()
        mock_parser.parse.return_value = [mock_action]
        mock_parser_cls = MagicMock(return_value=mock_parser)

        fake_module = MagicMock()
        fake_module.ProviderActionParser = mock_parser_cls

        with patch.dict("sys.modules", {"fluid_build.forge.core.provider_actions": fake_module}):
            from fluid_build.cli.viz_provider_actions import add_provider_actions_to_viz as fn

            result = fn({}, logger)

        assert result is not None
        actions_dicts, _ = result
        assert actions_dicts[0]["resource"] == "my_bucket"

    def test_resource_falls_back_to_dataset(self):
        logger = self._make_logger()

        mock_action = MagicMock()
        mock_action.action_id = "d1"
        mock_action.action_type = MagicMock()
        mock_action.action_type.value = "create"
        mock_action.provider = "gcp"
        mock_action.params = {"dataset": "my_dataset"}
        mock_action.depends_on = []

        mock_parser = MagicMock()
        mock_parser.parse.return_value = [mock_action]
        mock_parser_cls = MagicMock(return_value=mock_parser)

        fake_module = MagicMock()
        fake_module.ProviderActionParser = mock_parser_cls

        with patch.dict("sys.modules", {"fluid_build.forge.core.provider_actions": fake_module}):
            from fluid_build.cli.viz_provider_actions import add_provider_actions_to_viz as fn

            result = fn({}, logger)

        assert result is not None
        actions_dicts, _ = result
        assert actions_dicts[0]["resource"] == "my_dataset"

    def test_debug_logged_on_import_error(self):
        logger = self._make_logger()
        with patch.dict("sys.modules", {"fluid_build.forge.core.provider_actions": None}):
            from fluid_build.cli.viz_provider_actions import add_provider_actions_to_viz as fn

            fn({}, logger)
        logger.debug.assert_called_once()


# ---------------------------------------------------------------------------
# Tests: contract values are escaped in the HTML page and in the DOT text
# ---------------------------------------------------------------------------

_MARKUP = "<img src=x onerror=alert(document.domain)>"


def _garden_contract(**overrides):
    """A contract whose second action carries ``_MARKUP`` in the field ``overrides`` names."""
    second = {
        "actionId": "water",
        "action": "provisionDataset",
        "provider": "gcp",
        "dependsOn": ["plant"],
    }
    second.update(overrides)
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "garden.beds",
        "name": "beds",
        "providerActions": [
            {"actionId": "plant", "action": "provisionDataset", "provider": "gcp"},
            second,
        ],
    }


class TestContractValuesAreEscaped:
    @pytest.mark.parametrize(
        "overrides",
        [
            {"actionId": _MARKUP},
            {"provider": _MARKUP},
            {"dependsOn": [_MARKUP]},
        ],
        ids=["action-id", "provider", "depends-on"],
    )
    def test_the_html_page_shows_markup_as_text(self, overrides):
        contract = _garden_contract(**overrides)
        if "dependsOn" in overrides:
            contract["providerActions"].insert(
                0, {"actionId": _MARKUP, "action": "provisionDataset", "provider": "gcp"}
            )
        result = add_provider_actions_to_viz(contract, logging.getLogger(__name__))
        page = visualize_provider_actions_html(*result)
        assert "&lt;img src=x onerror=" in page
        assert "<img src=x" not in page

    def test_an_action_item_escapes_every_value(self):
        action = {"action_id": _MARKUP, "action_type": _MARKUP, "provider": _MARKUP}
        item = _render_action_item(action, {_MARKUP: [_MARKUP]})
        assert "<img" not in item
        assert item.count("&lt;img src=x onerror=") == 4

    def test_a_quote_in_an_action_id_stays_inside_its_dot_string(self):
        actions = [
            {
                "action_id": 'bed" URL="javascript:alert(1)" x="',
                "action_type": "create",
                "provider": "gcp",
                "resource": 'soil\\" color="red',
            }
        ]
        dot = visualize_provider_actions_dot(actions, {})
        assert 'URL="javascript' not in dot
        assert 'color="red' not in dot
        assert '"bed\\" URL=\\"javascript:alert(1)\\" x=\\""' in dot

    def test_a_dependency_edge_quotes_both_ends(self):
        actions = [{"action_id": "b", "action_type": "create", "provider": "gcp"}]
        dot = visualize_provider_actions_dot(actions, {"b": ['a" URL="javascript:alert(1)']})
        assert 'URL="javascript' not in dot
        assert '"a\\" URL=\\"javascript:alert(1)" -> "b"' in dot

    def test_a_provider_cannot_add_graph_statements(self):
        provider = 'gcp { x [URL="javascript:alert(1)"] } subgraph y'
        actions = [{"action_id": "a", "action_type": "create", "provider": provider}]
        dot = visualize_provider_actions_dot(actions, {})
        assert 'URL="javascript' not in dot
        assert 'URL="JAVASCRIPT' not in dot
        assert "subgraph cluster_gcp___x__URL__javascript_alert_1______subgraph_y {" in dot
        assert 'label="GCP { X [URL=\\"JAVASCRIPT:ALERT(1)\\"] } SUBGRAPH Y";' in dot

    def test_providers_that_keep_the_same_characters_get_a_cluster_each(self):
        actions = [
            {"action_id": "a", "action_type": "create", "provider": "seed-bank"},
            {"action_id": "b", "action_type": "create", "provider": "seed bank"},
        ]
        dot = visualize_provider_actions_dot(actions, {})
        assert dot.count("subgraph cluster_seed_bank {") == 1
        assert dot.count("subgraph cluster_seed_bank_2 {") == 1

    @pytest.mark.timeout(10)
    def test_a_numbered_name_already_taken_is_skipped(self):
        providers = ["seed-bank", "seed_bank_3", "seed bank", "seed.bank"]
        actions = [
            {"action_id": f"a{i}", "action_type": "create", "provider": p}
            for i, p in enumerate(providers)
        ]
        dot = visualize_provider_actions_dot(actions, {})
        names = [line.split()[1] for line in dot.splitlines() if "subgraph cluster_" in line]
        assert names == [
            "cluster_seed_bank",
            "cluster_seed_bank_3",
            "cluster_seed_bank_2",
            "cluster_seed_bank_4",
        ]

    def test_ordinary_values_are_unchanged(self):
        dot = visualize_provider_actions_dot(SIMPLE_ACTIONS, {"act-002": ["act-001"]})
        assert "subgraph cluster_gcp {" in dot
        assert 'label="GCP";' in dot
        assert '"act-001" -> "act-002"' in dot


# ── fluid viz-graph --provider-actions ───────────────────────────────────────


def _garden_contract_file(tmp_path, **overrides):
    import yaml

    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_garden_contract(**overrides)))
    return path


def _viz(argv, tmp_path, monkeypatch):
    """Run ``fluid viz-graph`` as the CLI parses it, in ``tmp_path``."""
    from fluid_build.cli import build_parser

    monkeypatch.chdir(tmp_path)
    args = build_parser().parse_args(["viz-graph", *argv])
    return args.func(args, logging.getLogger(__name__))


class TestProviderActionsFlag:
    def test_the_dot_text_goes_to_its_default_place(self, tmp_path, monkeypatch):
        contract = _garden_contract_file(tmp_path, actionId=_MARKUP)
        rc = _viz([str(contract), "--provider-actions", "--format", "dot"], tmp_path, monkeypatch)
        assert rc == 0
        dot = (tmp_path / "runtime" / "graph" / "provider_actions.dot").read_text()
        assert dot.lstrip().startswith("digraph") and '"plant"' in dot

    def test_the_html_page_goes_where_out_names_it(self, tmp_path, monkeypatch):
        contract = _garden_contract_file(tmp_path, actionId=_MARKUP)
        argv = [str(contract), "--provider-actions", "--format", "html", "--out", "beds.html"]
        assert _viz(argv, tmp_path, monkeypatch) == 0
        page = (tmp_path / "beds.html").read_text()
        assert "&lt;img src=x onerror=" in page and "<img src=x" not in page

    def test_an_svg_named_by_output_is_rendered_by_graphviz(self, tmp_path, monkeypatch):
        import shutil

        if not shutil.which("dot"):
            pytest.skip("Graphviz is not installed")
        contract = _garden_contract_file(tmp_path)
        out = "runtime/graph/provider_actions.svg"
        argv = [str(contract), "--provider-actions", "--format", "svg", "--output", out]
        assert _viz(argv, tmp_path, monkeypatch) == 0
        assert "<svg" in (tmp_path / out).read_text()

    def test_without_graphviz_the_dot_text_is_written(self, tmp_path, monkeypatch):
        from fluid_build.cli import viz_graph

        monkeypatch.setattr(viz_graph, "_check_graphviz_installation", lambda: (False, None))
        contract = _garden_contract_file(tmp_path)
        assert _viz([str(contract), "--provider-actions"], tmp_path, monkeypatch) == 0
        assert (tmp_path / "runtime" / "graph" / "provider_actions.dot").is_file()

    def test_without_graphviz_a_dot_file_already_there_takes_force(self, tmp_path, monkeypatch):
        from fluid_build.cli import viz_graph

        monkeypatch.setattr(viz_graph, "_check_graphviz_installation", lambda: (False, None))
        contract = _garden_contract_file(tmp_path)
        graph = tmp_path / "runtime" / "graph"
        graph.mkdir(parents=True)
        (graph / "provider_actions.dot").write_text("planting plan\n")
        argv = [str(contract), "--provider-actions"]
        # The svg falls back to the DOT text: the name written is the one checked.
        assert _viz(argv, tmp_path, monkeypatch) == 1
        assert (graph / "provider_actions.dot").read_text() == "planting plan\n"
        assert _viz([*argv, "--force"], tmp_path, monkeypatch) == 0
        assert (graph / "provider_actions.dot").read_text().lstrip().startswith("digraph")

    def test_a_contract_without_provider_actions_is_an_error(self, tmp_path, monkeypatch):
        import yaml

        contract = tmp_path / "contract.fluid.yaml"
        contract.write_text(yaml.safe_dump({"fluidVersion": "0.7.5", "id": "garden.beds"}))
        argv = [str(contract), "--provider-actions", "--format", "dot"]
        assert _viz(argv, tmp_path, monkeypatch) == 1
        assert not (tmp_path / "runtime").exists()

    def test_a_mesh_only_format_is_an_error(self, tmp_path, monkeypatch):
        contract = _garden_contract_file(tmp_path)
        argv = [str(contract), "--provider-actions", "--format", "mermaid"]
        assert _viz(argv, tmp_path, monkeypatch) == 1

    def test_a_link_at_the_output_name_is_replaced(self, tmp_path, monkeypatch):
        contract = _garden_contract_file(tmp_path)
        shed = tmp_path.parent / f"{tmp_path.name}-shed"
        shed.mkdir()
        (shed / "notes.txt").write_text("seed list\n")
        (tmp_path / "runtime" / "graph").mkdir(parents=True)
        (tmp_path / "runtime" / "graph" / "provider_actions.dot").symlink_to(shed / "notes.txt")
        argv = [str(contract), "--provider-actions", "--format", "dot"]
        # Something is there already: as for the contract graph, that takes --force.
        assert _viz(argv, tmp_path, monkeypatch) == 1
        assert _viz([*argv, "--force"], tmp_path, monkeypatch) == 0
        assert (shed / "notes.txt").read_text() == "seed list\n"
        assert not (tmp_path / "runtime" / "graph" / "provider_actions.dot").is_symlink()

    def test_an_out_that_names_the_contract_graphs_default_is_kept(self, tmp_path, monkeypatch):
        contract = _garden_contract_file(tmp_path)
        out = "runtime/graph/contract.svg"
        argv = [str(contract), "--provider-actions", "--format", "dot", "--out", out]
        assert _viz(argv, tmp_path, monkeypatch) == 0
        assert (tmp_path / "runtime" / "graph" / "contract.dot").is_file()

    def test_an_out_that_climbs_out_of_the_project_is_refused(self, tmp_path, monkeypatch):
        contract = _garden_contract_file(tmp_path)
        argv = [str(contract), "--provider-actions", "--format", "dot", "--out", "../beds.dot"]
        assert _viz(argv, tmp_path, monkeypatch) == 1
        assert not (tmp_path.parent / "beds.dot").exists()
