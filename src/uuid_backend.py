# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
# UUID 后端的 Python 实现。
# Python implementation of the UUID backend.

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import tempfile
import uuid

from PySide6.QtCore import Property, QObject, Signal, Slot

from .pack_scanner import (
    _absolute,
    _collect_pack_dirs,
    _json_document,
    _manifest_type,
)
from .project_structure import is_map_project


LOGGER = logging.getLogger(__name__)
WORLD_BINDING_FILES = {
    "behavior": "world_behavior_packs.json",
    "resource": "world_resource_packs.json",
}


@dataclass(frozen=True)
class _Pack:
    directory: str
    manifest_path: str
    name: str
    pack_type: str


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _packs(root: str) -> list[_Pack]:
    result: list[_Pack] = []
    for directory in _collect_pack_dirs(root):
        manifest = os.path.join(directory, "manifest.json")
        module_type = _manifest_type(manifest)
        if module_type in {"data", "client_data", "javascript"}:
            pack_type = "behavior"
        elif module_type == "resources":
            pack_type = "resource"
        elif module_type == "skin_pack":
            pack_type = "skin"
        else:
            pack_type = module_type or "other"
        result.append(_Pack(directory, manifest, os.path.basename(directory), pack_type))
    return result


def _structure_type(root: str) -> str:
    if is_map_project(root):
        return "标准存档(地图)"
    if os.path.isdir(os.path.join(root, "behavior_packs")) or os.path.isdir(os.path.join(root, "resource_packs")):
        return "MCStudio 工程"
    return "扁平 Add-on"


def _read_manifest(path: str) -> dict[str, object] | None:
    document = _json_document(path)
    return document if isinstance(document, dict) else None


def _discard_temp(path: str) -> None:
    """删除临时文件，失败仅记录日志。"""
    try:
        os.unlink(path)
    except OSError as cleanup_error:
        LOGGER.warning("清理 UUID 临时文件失败 %s: %s", path, cleanup_error)


def _write_temp(path: str, payload: str | bytes) -> str:
    """把内容写入目标同目录的临时文件并落盘，返回临时路径。"""
    directory = os.path.dirname(path)
    fd, temporary = tempfile.mkstemp(prefix=".mcn_manifest_", suffix=".tmp", dir=directory)
    try:
        if isinstance(payload, bytes):
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        else:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
    except Exception:
        _discard_temp(temporary)
        raise
    return temporary


def _write_bytes_atomic(path: str, raw: bytes) -> None:
    """用原始字节恢复目标文件。"""
    temporary = _write_temp(path, raw)
    try:
        os.replace(temporary, path)
    except Exception:
        _discard_temp(temporary)
        raise


def _document_text(document: object) -> str:
    """按现有格式把文档序列化为 UTF-8 文本。"""
    return json.dumps(document, ensure_ascii=False, indent=4) + "\n"


def _stage_document(path: str, document: object) -> str:
    """把文档写入同目录临时文件，返回临时路径。"""
    return _write_temp(path, _document_text(document))


def _manifest_version(document: dict[str, object], pack_name: str) -> list[int]:
    header = document.get("header")
    version = header.get("version") if isinstance(header, dict) else None
    if not (
        isinstance(version, list)
        and len(version) == 3
        and all(isinstance(value, int) and not isinstance(value, bool) and value >= 0 for value in version)
    ):
        raise ValueError(f"地图组件包 {pack_name} 的 manifest header.version 必须是三个非负整数")
    return list(version)


def _validate_binding_file(path: str) -> None:
    if not os.path.isfile(path):
        return
    document = _json_document(path)
    if not isinstance(document, list):
        raise ValueError(f"{os.path.basename(path)} 必须是 JSON 数组")


def _world_binding_updates(
    root: str,
    pending: list[tuple[_Pack, dict[str, object]]],
) -> list[tuple[str, list[dict[str, object]]]]:
    updates: list[tuple[str, list[dict[str, object]]]] = []
    for pack_type, filename in WORLD_BINDING_FILES.items():
        selected = [(pack, document) for pack, document in pending if pack.pack_type == pack_type]
        if not selected:
            continue
        path = os.path.join(root, filename)
        _validate_binding_file(path)
        payload: list[dict[str, object]] = []
        for pack, document in selected:
            header = document["header"]
            item: dict[str, object] = {
                "pack_id": header["uuid"],
                "version": _manifest_version(document, pack.name),
                "type": "Addon",
            }
            payload.append(item)
        updates.append((path, payload))
    return updates


def _analyze(root_dir: str) -> tuple[str, list[str], list[tuple[str, str]]]:
    root = _absolute(root_dir)
    if not os.path.isdir(root):
        return "", [], [("error", f"目录无效:{root_dir}")]
    packs = _packs(root)
    if not packs:
        if is_map_project(root):
            return "标准存档(地图)", [], [("success", "地图未包含组件包,无需重写 UUID")]
        return "", [], [("error", "未找到任何 manifest.json,无法识别 MC 工程结构")]
    summaries = [f"[{pack.pack_type}] {pack.name}" for pack in packs]
    return _structure_type(root), summaries, [("success", f"识别到 {len(packs)} 个包(结构:{_structure_type(root)})")]


def _replace_module_uuids(document: dict[str, object]) -> None:
    modules = document.get("modules")
    if not isinstance(modules, list):
        return
    rewritten: list[object] = []
    for module in modules:
        if isinstance(module, dict):
            module = dict(module)
            module["uuid"] = _new_uuid()
        rewritten.append(module)
    document["modules"] = rewritten


def _prepare_manifests(
    packs: list[_Pack],
    logs: list[tuple[str, str]],
) -> tuple[list[tuple[_Pack, dict[str, object]]], dict[str, str]]:
    pending: list[tuple[_Pack, dict[str, object]]] = []
    uuid_map: dict[str, str] = {}
    for pack in packs:
        document = _read_manifest(pack.manifest_path)
        if document is None:
            logs.append(("warn", f"跳过(json 解析失败):{pack.name}"))
            continue
        header = document.get("header")
        if not isinstance(header, dict):
            header = {}
        old_uuid = str(header.get("uuid", ""))
        fresh_uuid = _new_uuid()
        if old_uuid:
            uuid_map[old_uuid] = fresh_uuid
        header["uuid"] = fresh_uuid
        document["header"] = header
        _replace_module_uuids(document)
        pending.append((pack, document))
    return pending, uuid_map


def _rewrite_dependencies(document: dict[str, object], uuid_map: dict[str, str]) -> None:
    dependencies = document.get("dependencies")
    if not isinstance(dependencies, list):
        return
    rewritten: list[object] = []
    for dependency in dependencies:
        if isinstance(dependency, dict):
            dependency = dict(dependency)
            dependency_uuid = dependency.get("uuid")
            if dependency_uuid in uuid_map:
                dependency["uuid"] = uuid_map[dependency_uuid]
        rewritten.append(dependency)
    document["dependencies"] = rewritten


def _discard_staged(staged: list[tuple[str, str, str]]) -> None:
    """删除尚未替换的临时文件。"""
    for _path, temporary, _message in staged:
        _discard_temp(temporary)


def _stage_targets(
    targets: list[tuple[str, object, str]],
    logs: list[tuple[str, str]],
) -> tuple[list[tuple[str, str, str]], str]:
    """为全部目标写入同目录临时文件；失败时清理并返回失败路径。"""
    staged: list[tuple[str, str, str]] = []
    for path, document, message in targets:
        try:
            staged.append((path, _stage_document(path, document), message))
        except Exception as error:
            logs.append(("error", f"写入失败:{path} ({error})"))
            _discard_staged(staged)
            return [], path
    return staged, ""


def _read_original(path: str) -> bytes | None:
    """读取目标文件原始字节；文件不存在时返回 None。"""
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _read_originals(
    staged: list[tuple[str, str, str]],
    logs: list[tuple[str, str]],
) -> tuple[dict[str, bytes | None], str]:
    """在任何替换前读取原始内容，供失败回滚使用。"""
    originals: dict[str, bytes | None] = {}
    for path, _temporary, _message in staged:
        try:
            originals[path] = _read_original(path)
        except OSError as error:
            logs.append(("error", f"读取原始文件失败:{path} ({error})"))
            _discard_staged(staged)
            return {}, path
    return originals, ""


def _restore_replaced(
    paths: list[str],
    originals: dict[str, bytes | None],
    logs: list[tuple[str, str]],
) -> None:
    """逆序恢复已替换文件，并逐个记录回滚结果。"""
    for path in reversed(paths):
        try:
            original = originals[path]
            if original is None:
                os.unlink(path)
            else:
                _write_bytes_atomic(path, original)
        except Exception as error:
            logs.append(("error", f"回滚失败:{path} ({error})"))
            continue
        logs.append(("warn", f"已回滚:{path}"))


def _commit_staged(
    staged: list[tuple[str, str, str]],
    originals: dict[str, bytes | None],
    logs: list[tuple[str, str]],
) -> tuple[bool, str, int]:
    """逐个替换暂存文件；任一失败则回滚已替换文件。"""
    replaced: list[str] = []
    for index, (path, temporary, message) in enumerate(staged):
        try:
            os.replace(temporary, path)
        except Exception as error:
            logs.append(("error", f"写入失败:{path} ({error})"))
            _restore_replaced(replaced, originals, logs)
            _discard_staged(staged[index:])
            return False, path, len(replaced)
        replaced.append(path)
        logs.append(("info", message))
    return True, "", len(replaced)


def _write_documents_atomic(
    targets: list[tuple[str, object, str]],
    logs: list[tuple[str, str]],
) -> tuple[bool, str, int]:
    """先暂存全部文档再逐个替换；任一失败回滚全部已替换文件。"""
    staged, failure = _stage_targets(targets, logs)
    if failure:
        return False, failure, 0
    originals, failure = _read_originals(staged, logs)
    if failure:
        return False, failure, 0
    return _commit_staged(staged, originals, logs)


def _write_targets(
    root: str,
    pending: list[tuple[_Pack, dict[str, object]]],
    map_project: bool,
) -> list[tuple[str, object, str]]:
    """收集 manifest 与世界绑定文件的写入目标及成功日志。"""
    targets: list[tuple[str, object, str]] = [
        (pack.manifest_path, document, f"已更新:{pack.manifest_path}")
        for pack, document in pending
    ]
    if map_project:
        for path, payload in _world_binding_updates(root, pending):
            targets.append((path, payload, f"已同步地图绑定:{path}"))
    return targets


def _generate(root_dir: str) -> tuple[bool, int, str, list[tuple[str, str]]]:
    root = _absolute(root_dir)
    if not os.path.isdir(root):
        return False, 0, "目录无效", []
    packs = _packs(root)
    if not packs:
        if is_map_project(root):
            message = "地图未包含组件包,无需重写 UUID"
            return True, 0, message, [("success", message)]
        return False, 0, "未找到 manifest.json", []

    logs: list[tuple[str, str]] = []
    pending, uuid_map = _prepare_manifests(packs, logs)
    for _pack, document in pending:
        _rewrite_dependencies(document, uuid_map)

    map_project = is_map_project(root)
    if map_project and len(pending) != len(packs):
        return False, 0, "地图组件包 manifest 解析失败,未执行 UUID 重写", logs

    targets = _write_targets(root, pending, map_project)
    success, failed_path, rolled_back = _write_documents_atomic(targets, logs)
    if not success:
        detail = f"已回滚 {rolled_back} 个已替换文件" if rolled_back else "未修改任何文件"
        return False, 0, f"写入失败:{failed_path},{detail}", logs
    changed = len(pending)
    return changed > 0, changed, f"完成,共重写 {changed} 个 manifest 的 UUID", logs


class UuidBackend(QObject):
    """UUID 重写后端。"""

    logMessage = Signal(str, str)
    analyzed = Signal(str, list)
    finished = Signal(bool, int, str)
    busyChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._task_handle = None
        self._busy = False

    def _is_busy(self) -> bool:
        return self._busy

    busy = Property(bool, _is_busy, notify=busyChanged)

    def _set_busy(self, value: bool) -> None:
        if self._busy == value:
            return
        self._busy = value
        self.busyChanged.emit()

    @Slot(str)
    def analyze(self, project_dir: str) -> None:
        if self._busy:
            self.logMessage.emit("UUID 操作正在执行，请稍候", "warn")
            return
        from prismqml import run_in_pool

        self._set_busy(True)
        try:
            handle = run_in_pool(_analyze, project_dir)
        except Exception as error:  # noqa: BLE001 - 调度失败必须恢复界面状态
            LOGGER.exception("UUID 预览后台任务启动失败")
            self._set_busy(False)
            self.logMessage.emit(f"UUID 预览启动失败:{error}", "error")
            return
        self._task_handle = handle
        handle.succeeded.connect(self._on_analyzed)
        handle.failed.connect(self._on_task_failed)

    @Slot(str)
    def generate(self, project_dir: str) -> None:
        if self._busy:
            self.logMessage.emit("UUID 操作正在执行，请稍候", "warn")
            return
        from prismqml import run_in_pool

        self._set_busy(True)
        try:
            handle = run_in_pool(_generate, project_dir)
        except Exception as error:  # noqa: BLE001 - 调度失败必须恢复界面状态
            LOGGER.exception("UUID 重写后台任务启动失败")
            self._set_busy(False)
            self.finished.emit(False, 0, f"UUID 重写启动失败:{error}")
            return
        self._task_handle = handle
        handle.succeeded.connect(self._on_generated)
        handle.failed.connect(self._on_task_failed)

    @Slot(object)
    def _on_analyzed(self, result: tuple[str, list[str], list[tuple[str, str]]]) -> None:
        structure, summaries, logs = result
        for level, message in logs:
            self.logMessage.emit(message, level)
        self._set_busy(False)
        self.analyzed.emit(structure, summaries)

    @Slot(object)
    def _on_generated(self, result: tuple[bool, int, str, list[tuple[str, str]]]) -> None:
        success, changed, message, logs = result
        for level, text in logs:
            self.logMessage.emit(text, level)
        self._set_busy(False)
        self.finished.emit(success, changed, message)

    @Slot(object)
    def _on_task_failed(self, failure: object) -> None:
        exception = getattr(failure, "exception", failure)
        LOGGER.error("UUID 后台任务失败: %s", exception, exc_info=True)
        self._set_busy(False)
        self.finished.emit(False, 0, f"UUID 操作失败:{exception}")


__all__ = ["UuidBackend"]
