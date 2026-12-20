"""The taxonomy operator documentation and its chart wiring stay in step.

The doc is the contract a self-hoster follows. If a command, table or value in
it drifts from the code, this test names the drift instead of letting the
upgrade note rot.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _taxonomy_doc() -> str:
    return (REPO_ROOT / "docs" / "taxonomy.md").read_text(encoding="utf-8")


def test_taxonomy_doc_exists_and_names_the_operator_surface() -> None:
    doc = _taxonomy_doc()

    for needle in (
        "## The three layers",
        "scripts/backfill_taxonomy.py",
        "scripts/palace_eval.py",
        "tenant_taxonomy_settings",
        "tag_terms",
        "tag_aliases",
        "general:inbox",
        "shadow_mode",
        "tag-scheme:v2",
        "--write",
        "never deleted",
        "helm rollback",
    ):
        assert needle in doc, needle


def test_readme_links_the_taxonomy_doc() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/taxonomy.md" in readme


def test_chart_values_carry_the_taxonomy_defaults_and_configmap_maps_them() -> None:
    values = yaml.safe_load((REPO_ROOT / "chart" / "values.yaml").read_text(encoding="utf-8"))
    config = values["config"]
    assert config["taxonomyPlacementConfidenceThreshold"] == "0.6"
    assert config["taxonomyRoomReuseSimilarityThreshold"] == "0.82"

    configmap = (REPO_ROOT / "chart" / "templates" / "configmap.yaml").read_text(encoding="utf-8")
    assert "TAXONOMY_PLACEMENT_CONFIDENCE_THRESHOLD" in configmap
    assert "TAXONOMY_ROOM_REUSE_SIMILARITY_THRESHOLD" in configmap


def test_settings_defaults_match_the_taxonomy_doc() -> None:
    from app.config import Settings

    fields = Settings.model_fields
    assert fields["taxonomy_placement_confidence_threshold"].default == 0.6
    assert fields["taxonomy_room_reuse_similarity_threshold"].default == 0.82


def test_placement_settings_fall_back_to_the_deployment_defaults() -> None:
    from app.services.palace import _placement_settings

    class _NoRowDb:
        async def get(self, *args, **kwargs):
            return None

    result = asyncio.run(_placement_settings(_NoRowDb(), "tenant-a"))
    assert result.confidence == 0.6
    assert result.reuse == 0.82
    assert result.shadow is False


def test_import_term_accepts_the_catalog_wing_and_room_pair() -> None:
    from app.schemas.taxonomy import ImportTermIn

    dumped = ImportTermIn(
        term_key="pricing", wing="Products & Growth", room="Marketing"
    ).model_dump()
    assert dumped["wing"] == "Products & Growth"
    assert dumped["room"] == "Marketing"


def test_taxonomy_doc_commands_point_at_real_files() -> None:
    doc = _taxonomy_doc()
    for relative in ("scripts/backfill_taxonomy.py", "backend/scripts/palace_eval.py"):
        assert (REPO_ROOT / relative).is_file(), relative
        assert relative.split("/")[-1] in doc
