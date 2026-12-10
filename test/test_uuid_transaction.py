# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""UUID 重写事务化写入的纯逻辑回归测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable

import pytest

from src import uuid_backend
from src.uuid_backend import _generate


BEHAVIOR_UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
RESOURCE_UUID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _manifest(module_type: str, pack_uuid: str) -> dict[str, object]:
    """构造最小 manifest 文档。"""
    return {
        "header": {
            "uuid": pack_uuid,
            "version": [1, 0, 0],
            "min_engine_version": [1, 20, 0],
        },
        "modules": [{"type": module_type, "uuid": f"{pack_uuid[:8]}-1111-1111-1111-111111111111"}],
    }


def _write_pack(
    directory: Path,
    module_type: str,
    pack_uuid: str,
    dependencies: list[dict[str, str]] | None = None,
) -> Path:
    """创建组件包目录并写入 manifest。"""
    directory.mkdir(parents=True)
    document = _manifest(module_type, pack_uuid)
    if dependencies is not None:
        document["dependencies"] = dependencies
    path = directory / "manifest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _patch_replace(monkeypatch: pytest.MonkeyPatch, predicate: Callable[[Path], bool]) -> None:
    """让满足条件的 os.replace 目标失败，其余调用走真实实现。"""
    real_replace = os.replace

    def fake_replace(source: str, destination: str) -> None:
        if predicate(Path(destination)):
            raise OSError("模拟替换失败")
        real_replace(source, destination)

    monkeypatch.setattr(uuid_backend.os, "replace", fake_replace)


def _patch_second_manifest_replace(monkeypatch: pytest.MonkeyPatch) -> None:
    """让第二次 manifest 替换失败，确保已有文件被替换过。"""
    real_replace = os.replace
    state = {"manifests": 0, "failed": False}

    def fake_replace(source: str, destination: str) -> None:
        target = Path(destination)
        if target.name == "manifest.json" and not state["failed"]:
            state["manifests"] += 1
            if state["manifests"] == 2:
                state["failed"] = True
                raise OSError("模拟第二次替换失败")
        real_replace(source, destination)

    monkeypatch.setattr(uuid_backend.os, "replace", fake_replace)


def _temp_files(root: Path) -> list[Path]:
    """列出工程内残留的 UUID 临时文件。"""
    return [path for path in root.rglob("*.tmp") if path.name.startswith(".mcn_manifest_")]


def test_map_partial_replace_failure_restores_replaced_manifests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    behavior = _write_pack(tmp_path / "behavior_pack", "data", BEHAVIOR_UUID)
    resource = _write_pack(tmp_path / "resource_pack", "resources", RESOURCE_UUID)
    (tmp_path / "level.dat").write_bytes(b"bedrock-level")
    before = {behavior: behavior.read_bytes(), resource: resource.read_bytes()}
    _patch_second_manifest_replace(monkeypatch)

    success, changed, message, logs = _generate(str(tmp_path))

    assert success is False
    assert changed == 0
    assert "写入失败" in message
    assert "已回滚 1 个已替换文件" in message
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert any(level == "warn" and text.startswith("已回滚:") for level, text in logs)
    assert not (tmp_path / "world_behavior_packs.json").exists()
    assert not (tmp_path / "world_resource_packs.json").exists()
    assert _temp_files(tmp_path) == []


def test_addon_partial_manifest_failure_returns_failure_and_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    behavior = _write_pack(tmp_path / "behavior_pack", "data", BEHAVIOR_UUID)
    resource = _write_pack(tmp_path / "resource_pack", "resources", RESOURCE_UUID)
    before = {behavior: behavior.read_bytes(), resource: resource.read_bytes()}
    _patch_second_manifest_replace(monkeypatch)

    success, changed, message, logs = _generate(str(tmp_path))

    assert success is False
    assert changed == 0
    assert "写入失败" in message
    assert "manifest.json" in message
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert any(level == "warn" and text.startswith("已回滚:") for level, text in logs)
    assert _temp_files(tmp_path) == []


def test_success_path_keeps_existing_return_contract(tmp_path: Path) -> None:
    behavior = _write_pack(
        tmp_path / "behavior_pack",
        "data",
        BEHAVIOR_UUID,
        dependencies=[{"uuid": RESOURCE_UUID}],
    )
    resource = _write_pack(tmp_path / "resource_pack", "resources", RESOURCE_UUID)

    success, changed, message, logs = _generate(str(tmp_path))

    assert success is True
    assert changed == 2
    assert message == "完成,共重写 2 个 manifest 的 UUID"
    updated = [text for level, text in logs if level == "info"]
    assert sorted(updated) == sorted([f"已更新:{behavior}", f"已更新:{resource}"])
    behavior_after = json.loads(behavior.read_text(encoding="utf-8"))
    resource_after = json.loads(resource.read_text(encoding="utf-8"))
    assert behavior_after["header"]["uuid"] != BEHAVIOR_UUID
    assert resource_after["header"]["uuid"] != RESOURCE_UUID
    assert behavior_after["modules"][0]["uuid"] != f"{BEHAVIOR_UUID[:8]}-1111-1111-1111-111111111111"
    assert behavior_after["dependencies"][0]["uuid"] == resource_after["header"]["uuid"]
    assert _temp_files(tmp_path) == []


def test_world_binding_failure_restores_manifests_and_writes_no_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    behavior = _write_pack(tmp_path / "behavior_pack", "data", BEHAVIOR_UUID)
    (tmp_path / "level.dat").write_bytes(b"bedrock-level")
    before = behavior.read_bytes()
    _patch_replace(monkeypatch, lambda path: path.name == "world_behavior_packs.json")

    success, changed, message, logs = _generate(str(tmp_path))

    assert success is False
    assert changed == 0
    assert "world_behavior_packs.json" in message
    assert behavior.read_bytes() == before
    assert not (tmp_path / "world_behavior_packs.json").exists()
    assert any(level == "warn" and text.startswith("已回滚:") for level, text in logs)
    assert _temp_files(tmp_path) == []
