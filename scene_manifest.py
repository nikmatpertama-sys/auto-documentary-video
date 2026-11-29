"""Centralized scene manifest and resumable production state (Tahap 3)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

SCENE_STATUSES = [
    "pending", "searching", "candidates_found", "downloaded",
    "visually_verified", "framing_ready", "approved", "rendered",
]

FAILURE_STATUSES = [
    "failed", "failed_recoverable", "retryable_failed", "download_interrupted",
    "render_failed", "provider_unavailable", "quota_exhausted",
]

REVIEW_STATUSES = [
    "needs_review", "needs_replacement", "license_issue", "license_restricted",
    "waiting_provider", "visual_rejected",
]

ALL_STATUSES = SCENE_STATUSES + FAILURE_STATUSES + REVIEW_STATUSES

STATUS_PENDING = "pending"
STATUS_SEARCHING = "searching"
STATUS_CANDIDATES_FOUND = "candidates_found"
STATUS_DOWNLOADED = "downloaded"
STATUS_VISUALLY_VERIFIED = "visually_verified"
STATUS_FRAMING_READY = "framing_ready"
STATUS_APPROVED = "approved"
STATUS_RENDERED = "rendered"

COMPLETED_STATUSES = {STATUS_APPROVED, STATUS_RENDERED, STATUS_VISUALLY_VERIFIED}
TERMINAL_STATUSES = {STATUS_RENDERED}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _json_default(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, set):
        return sorted(value)
    raise TypeError("not JSON serializable")


def _atomic_write_json(path, payload):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="." + destination.name + ".", suffix=".tmp", dir=str(destination.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False, default=_json_default)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, destination)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return destination


def _sha256_file(path, chunk_size=1024 * 1024):
    target = Path(path)
    if not target.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(chunk_size), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _stable_id(project_id, index, scene):
    base = str((scene or {}).get("scene_id") or (scene or {}).get("id") or "").strip()
    if base:
        return base
    seed = "{}:{}:{}".format(project_id, index, str((scene or {}).get("narration", ""))[:80])
    return "scene-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def _scene_copy(scene, index, project_id):
    record = copy.deepcopy(scene or {})
    scene_id = _stable_id(project_id, index, record)
    status = str(record.get("status") or record.get("scene_status") or STATUS_PENDING)
    if status not in ALL_STATUSES:
        status = STATUS_PENDING

    content = {
        "narration": record.get("narration", ""),
        "voiceover_range": record.get("voiceover_range") or record.get("vo_range") or {
            "start": record.get("voiceover_start") or record.get("vo_start"),
            "end": record.get("voiceover_end") or record.get("vo_end"),
        },
        "visual_need": record.get("visual_need") or record.get("visual_query", ""),
        "visual_target": record.get("visual_target") or record.get("target_visual"),
        "factual_context": record.get("factual_context") or record.get("context"),
        "visual_queries": list(record.get("visual_queries") or []),
        "visual_research": record.get("visual_research"),
    }

    discovery = {
        "query_plan": record.get("query_plan") or record.get("queries_tried") or [],
        "providers": record.get("providers") or record.get("provider_list") or [],
        "candidates": record.get("candidates") or record.get("candidate_results") or [],
        "metadata": record.get("metadata") or {},
        "sources": record.get("sources") or [],
    }

    asset_path = (
        record.get("media_file") or record.get("asset_path")
        or record.get("footage_path") or record.get("file")
    )
    asset = {
        "path": asset_path,
        "hash": record.get("file_hash") or record.get("asset_hash"),
        "duration": record.get("asset_duration") or record.get("duration"),
        "resolution": record.get("resolution") or record.get("asset_resolution"),
        "format": record.get("format") or record.get("asset_format"),
        "license": record.get("license_info") or record.get("license"),
        "attribution": record.get("attribution") or record.get("credit"),
        "source": record.get("source") or record.get("selected_footage_source"),
        "source_url": record.get("page_url") or record.get("source_url"),
    }
    if asset["path"] and not asset["hash"]:
        asset["hash"] = _sha256_file(asset["path"])

    verification = {
        "status": record.get("visual_status") or record.get("verification_status"),
        "confidence": record.get("vision_confidence") or record.get("visual_confidence"),
        "model": record.get("vision_provider") or record.get("visual_model"),
        "checked_at": record.get("visual_checked_at") or record.get("checked_at"),
        "evidence": record.get("visual_verification") or record.get("verification_evidence") or record.get("vision_reason"),
    }

    reframing = {
        "method": record.get("crop_method") or record.get("reframe_method"),
        "crop_trajectory": record.get("crop_trajectory") or record.get("smart_vertical_reframe"),
        "bounding_boxes": record.get("bounding_boxes") or record.get("crop_boxes"),
        "fallback": record.get("crop_fallback") or record.get("fallback"),
        "validation_status": record.get("crop_status") or record.get("framing_status"),
    }

    timeline = {
        "position": record.get("timeline_position") or record.get("position"),
        "in_point": record.get("in_point"),
        "out_point": record.get("out_point"),
        "duration": record.get("scene_duration") or record.get("duration"),
        "voiceover_alignment": record.get("voiceover_alignment") or record.get("vo_alignment"),
        "subtitle_timing": record.get("subtitle_timing") or record.get("captions"),
        "audio_placement": record.get("audio_placement"),
    }

    diagnostics = {
        "production_status": record.get("production_status") or status,
        "attempts": int(record.get("attempts") or record.get("retry_count") or 0),
        "last_error": record.get("last_error") or record.get("error"),
        "recovery": record.get("recovery") or record.get("recovery_info"),
        "updated_at": record.get("updated_at") or _now(),
    }

    record.update({
        "project_id": project_id,
        "scene_id": scene_id,
        "scene_number": index,
        "order": index,
        "index": index - 1,
        "status": status,
    })
    record["content"] = content
    record["discovery"] = discovery
    record["asset"] = asset
    record["verification"] = verification
    record["reframing"] = reframing
    record["timeline"] = timeline
    record["diagnostics"] = diagnostics
    record.setdefault("created_at", _now())
    record["updated_at"] = diagnostics["updated_at"]
    return record


@dataclass
class SceneManifest:
    project_id: str = ""
    title: str = ""
    topic: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    version: int = 1
    output_dir: str = "output"
    manifest_path: Optional[str] = None
    scenes: List[Dict[str, Any]] = field(default_factory=list)
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if not self.project_id:
            self.project_id = self.title or self.topic or uuid.uuid4().hex[:12]
        self.scenes = [_scene_copy(scene, i + 1, self.project_id) for i, scene in enumerate(self.scenes)]
        self.updated_at = _now()

    def to_dict(self):
        return {
            "project_id": self.project_id,
            "title": self.title,
            "topic": self.topic,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "version": self.version,
            "output_dir": self.output_dir,
            "manifest_path": self.manifest_path,
            "scenes": self.scenes,
            "diagnostics": self.diagnostics,
            "metadata": self.metadata,
        }

    def __getitem__(self, key):
        return self.to_dict()[key]

    def __contains__(self, key):
        return key in self.to_dict()

    def get(self, key, default=None):
        return self.to_dict().get(key, default)

    def scene(self, scene_id_or_index):
        for scene in self.scenes:
            if isinstance(scene_id_or_index, int):
                if scene.get("scene_number") == scene_id_or_index + 1 or scene.get("index") == scene_id_or_index:
                    return scene
            if str(scene.get("scene_id")) == str(scene_id_or_index):
                return scene
        if isinstance(scene_id_or_index, int) and 0 <= scene_id_or_index < len(self.scenes):
            return self.scenes[scene_id_or_index]
        return None

    def set_status(self, scene_id_or_index, status, **updates):
        scene = self.scene(scene_id_or_index)
        if scene is None:
            raise KeyError("Unknown scene: {!r}".format(scene_id_or_index))
        if status not in ALL_STATUSES:
            raise ValueError("Unknown scene status: {!r}".format(status))
        scene["status"] = status
        scene["diagnostics"]["production_status"] = status
        scene["diagnostics"]["updated_at"] = _now()
        for key, value in updates.items():
            if key == "status":
                continue
            if "." in key:
                target = scene
                parts = key.split(".")
                for part in parts[:-1]:
                    target = target.setdefault(part, {})
                target[parts[-1]] = value
            else:
                scene[key] = value
        scene["updated_at"] = _now()
        self.updated_at = _now()
        return scene

    def checkpoint(self, scene_id_or_index, status=None, **updates):
        scene = self.scene(scene_id_or_index)
        if scene is None:
            raise KeyError("Unknown scene: {!r}".format(scene_id_or_index))
        if status is None:
            status = scene.get("status", STATUS_PENDING)
        scene["diagnostics"]["attempts"] = int(scene["diagnostics"].get("attempts", 0)) + (1 if updates else 0)
        if "last_error" in updates:
            scene["diagnostics"]["last_error"] = updates["last_error"]
        if "recovery" in updates:
            scene["diagnostics"]["recovery"] = updates["recovery"]
        return self.set_status(scene_id_or_index, status, **updates)

    def validate_integrity(self):
        results = []
        for scene in self.scenes:
            asset = scene.get("asset") or {}
            path = asset.get("path")
            expected = asset.get("hash")
            actual = _sha256_file(path) if path else None
            valid = path is not None and Path(path).is_file() and (expected is None or expected == actual)
            results.append({
                "scene_id": scene.get("scene_id"),
                "path": path,
                "expected_hash": expected,
                "actual_hash": actual,
                "valid": valid,
            })
        return results

    def pending_scenes(self):
        pending = []
        for scene in self.scenes:
            status = scene.get("status")
            if status in COMPLETED_STATUSES:
                integrity = self.validate_integrity()
                match = next((x for x in integrity if x["scene_id"] == scene.get("scene_id")), None)
                if match and not match["valid"]:
                    pending.append(scene)
                continue
            pending.append(scene)
        return pending

    def diagnostic_summary(self):
        counts = {}
        for scene in self.scenes:
            status = scene.get("status", STATUS_PENDING)
            counts[status] = counts.get(status, 0) + 1
        completed = sum(1 for s in self.scenes if s.get("status") in COMPLETED_STATUSES)
        rendered = sum(1 for s in self.scenes if s.get("status") == STATUS_RENDERED)
        waiting = sum(1 for s in self.scenes if s.get("status") in {"waiting_provider", "provider_unavailable", "quota_exhausted"})
        replacement = sum(1 for s in self.scenes if s.get("status") in {"needs_replacement", "license_issue", "license_restricted"})
        license_issues = sum(1 for s in self.scenes if s.get("status") in {"license_issue", "license_restricted"})
        ready = sum(1 for s in self.scenes if s.get("status") in {STATUS_APPROVED, STATUS_FRAMING_READY})
        running = sum(1 for s in self.scenes if s.get("status") in {STATUS_SEARCHING, STATUS_DOWNLOADED, STATUS_VISUALLY_VERIFIED})
        return {
            "project_id": self.project_id,
            "total_scenes": len(self.scenes),
            "completed": completed,
            "rendered": rendered,
            "running": running,
            "waiting_provider": waiting,
            "needs_replacement": replacement,
            "license_issues": license_issues,
            "ready_to_render": ready,
            "pending": counts.get(STATUS_PENDING, 0),
            "statuses": counts,
        }

    def diagnostic_text(self):
        summary = self.diagnostic_summary()
        lines = [
            "Project: {}".format(summary["project_id"]),
            "Scenes: {} total, {} completed, {} rendered, {} running, {} pending".format(
                summary["total_scenes"], summary["completed"], summary["rendered"],
                summary["running"], summary["pending"]),
            "Waiting provider: {}".format(summary["waiting_provider"]),
            "Needs replacement: {}".format(summary["needs_replacement"]),
            "License issues: {}".format(summary["license_issues"]),
            "Ready to render: {}".format(summary["ready_to_render"]),
        ]
        for scene in self.scenes:
            lines.append("  Scene {}: {} - {}".format(
                scene.get("scene_number"), scene.get("status"),
                str(scene.get("content", {}).get("narration", ""))[:70]))
        return "\n".join(lines)

    def sync_from_plan(self, plan, stage=""):
        scenes = plan.get("scenes") if isinstance(plan, dict) else None
        if not isinstance(scenes, list):
            return self
        if not self.scenes:
            self.scenes = [_scene_copy(scene, i + 1, self.project_id) for i, scene in enumerate(scenes)]
        else:
            for i, scene in enumerate(scenes):
                if i >= len(self.scenes):
                    break
                existing = self.scenes[i]
                existing["content"]["narration"] = scene.get("narration", existing["content"].get("narration", ""))
                existing["content"]["visual_queries"] = list(scene.get("visual_queries") or existing["content"].get("visual_queries") or [])
                existing["content"]["visual_research"] = scene.get("visual_research", existing["content"].get("visual_research"))
                existing["discovery"]["query_plan"] = scene.get("queries_tried", existing["discovery"].get("query_plan", []))
                for key in ("media_file", "visual_status", "crop_status", "selected_footage_source", "license_info"):
                    if key in scene:
                        existing[key] = scene[key]
                existing["updated_at"] = _now()
                existing["diagnostics"]["updated_at"] = _now()
        if stage:
            self.diagnostics["stage"] = stage
        self.updated_at = _now()
        return self


def create_scene_manifest(plan=None, project_id=None, *, scenes=None, title="", topic="", output_dir="output", manifest_path=None, **kwargs):
    if isinstance(plan, dict) and scenes is None:
        scenes = plan.get("scenes")
        title = title or str(plan.get("title") or "")
        topic = topic or str(plan.get("topic") or "")
    if project_id is None:
        project_id = title or topic or uuid.uuid4().hex[:12]
    scene_list = list(scenes or [])
    manifest = SceneManifest(
        project_id=str(project_id),
        title=title,
        topic=topic,
        output_dir=output_dir,
        manifest_path=manifest_path,
        scenes=scene_list,
        metadata=kwargs.get("metadata", {}) or {},
    )
    return manifest


def build_scene_manifest(*args, **kwargs):
    return create_scene_manifest(*args, **kwargs)


def new_manifest(*args, **kwargs):
    return create_scene_manifest(*args, **kwargs)


def scene_manifest_from_plan(*args, **kwargs):
    return create_scene_manifest(*args, **kwargs)


def load_scene_manifest(path):
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError("Scene manifest not found: {}".format(source))
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Scene manifest must be a JSON object.")
    manifest = SceneManifest(
        project_id=payload.get("project_id", ""),
        title=payload.get("title", ""),
        topic=payload.get("topic", ""),
        created_at=payload.get("created_at", _now()),
        updated_at=payload.get("updated_at", _now()),
        version=int(payload.get("version", 1)),
        output_dir=payload.get("output_dir", "output"),
        manifest_path=str(source),
        scenes=list(payload.get("scenes") or []),
        diagnostics=dict(payload.get("diagnostics") or {}),
        metadata=dict(payload.get("metadata") or {}),
    )
    return manifest


def read_scene_manifest(*args, **kwargs):
    path = kwargs.get("path") or kwargs.get("manifest_path") or (args[0] if args else None)
    return load_scene_manifest(path)


def open_manifest(*args, **kwargs):
    return load_scene_manifest(*args, **kwargs)


def save_scene_manifest(manifest, path=None, **kwargs):
    if isinstance(manifest, SceneManifest):
        obj = manifest
    elif isinstance(manifest, dict):
        obj = create_scene_manifest(manifest)
    else:
        try:
            obj = create_scene_manifest(getattr(manifest, "to_dict", lambda: {})())
        except Exception:
            obj = create_scene_manifest(manifest)
    destination = path or kwargs.get("manifest_path") or obj.manifest_path or (Path(obj.output_dir) / "scene_manifest.json")
    destination = Path(destination)
    obj.manifest_path = str(destination)
    _atomic_write_json(destination, obj.to_dict())
    return destination


def write_scene_manifest(*args, **kwargs):
    if len(args) >= 2 and not isinstance(args[0], (SceneManifest, dict)):
        return save_scene_manifest(args[1], path=args[0], **kwargs)
    manifest = args[0] if args else kwargs.get("manifest")
    path = args[1] if len(args) > 1 else kwargs.get("path")
    return save_scene_manifest(manifest, path=path, **kwargs)


def persist_manifest(*args, **kwargs):
    return save_scene_manifest(*args, **kwargs)


def write_manifest(*args, **kwargs):
    return save_scene_manifest(*args, **kwargs)


def dump_manifest(*args, **kwargs):
    return save_scene_manifest(*args, **kwargs)


def checkpoint_scene(manifest, scene_id_or_index, status=None, **updates):
    if isinstance(manifest, (str, Path)):
        obj = load_scene_manifest(manifest)
    elif isinstance(manifest, SceneManifest):
        obj = manifest
    else:
        obj = create_scene_manifest(manifest)
    scene = obj.checkpoint(scene_id_or_index, status=status, **updates)
    if isinstance(manifest, (str, Path)):
        save_scene_manifest(obj, manifest)
    elif isinstance(manifest, SceneManifest) and manifest.manifest_path:
        try:
            save_scene_manifest(obj, manifest.manifest_path)
        except Exception:
            pass
    return scene


def checkpoint(manifest, *args, **kwargs):
    if args and not isinstance(args[0], (SceneManifest, dict, str, Path)):
        pass
    if len(args) >= 2:
        return checkpoint_scene(manifest, *args, **kwargs)
    if isinstance(manifest, (str, Path)):
        obj = load_scene_manifest(manifest)
    elif isinstance(manifest, SceneManifest):
        obj = manifest
    else:
        obj = create_scene_manifest(manifest)
    for scene in obj.scenes:
        obj.checkpoint(scene.get("scene_id"), None)
    if isinstance(manifest, (str, Path)):
        save_scene_manifest(obj, manifest)
    elif isinstance(manifest, SceneManifest) and manifest.manifest_path:
        try:
            save_scene_manifest(obj, manifest.manifest_path)
        except Exception:
            pass
    return obj


def update_scene(manifest, scene_id_or_index, **updates):
    if isinstance(manifest, (str, Path)):
        obj = load_scene_manifest(manifest)
    elif isinstance(manifest, SceneManifest):
        obj = manifest
    else:
        obj = create_scene_manifest(manifest)
    status = updates.pop("status", None)
    scene = None
    if status is not None:
        scene = obj.set_status(scene_id_or_index, status, **updates)
    else:
        scene = obj.scene(scene_id_or_index)
        if scene is not None:
            for key, value in updates.items():
                if "." in key:
                    target = scene
                    for part in key.split(".")[:-1]:
                        target = target.setdefault(part, {})
                    target[key.split(".")[-1]] = value
                else:
                    scene[key] = value
            scene["updated_at"] = _now()
            scene["diagnostics"]["updated_at"] = _now()
    if isinstance(manifest, (str, Path)):
        save_scene_manifest(obj, manifest)
    elif isinstance(manifest, SceneManifest) and manifest.manifest_path:
        try:
            save_scene_manifest(obj, manifest.manifest_path)
        except Exception:
            pass
    return scene


def set_scene_status(manifest, scene_id_or_index, status, **updates):
    return update_scene(manifest, scene_id_or_index, status=status, **updates)


def mark_scene_status(*args, **kwargs):
    return set_scene_status(*args, **kwargs)


def update_manifest(*args, **kwargs):
    return update_scene(*args, **kwargs)


def _integrity_ok(scene):
    asset = scene.get("asset") or {}
    path = asset.get("path")
    if not path or not Path(path).is_file():
        return False
    expected = asset.get("hash")
    if expected is None:
        return True
    return expected == _sha256_file(path)


def resume_scene_manifest(manifest, *, validate_files=True, **kwargs):
    if isinstance(manifest, (str, Path)):
        obj = load_scene_manifest(manifest)
    elif isinstance(manifest, SceneManifest):
        obj = manifest
    else:
        obj = create_scene_manifest(manifest)
    pending = []
    for scene in obj.scenes:
        status = scene.get("status", STATUS_PENDING)
        if status in TERMINAL_STATUSES and validate_files:
            if not _integrity_ok(scene):
                obj.set_status(scene.get("scene_id"), "failed_recoverable", last_error="rendered asset failed integrity check")
                pending.append(scene)
            continue
        if status in COMPLETED_STATUSES and validate_files:
            if not _integrity_ok(scene):
                obj.set_status(scene.get("scene_id"), "failed_recoverable", last_error="completed asset failed integrity check")
                pending.append(scene)
            continue
        if status in FAILURE_STATUSES and status not in ("failed_recoverable", "retryable_failed"):
            obj.set_status(scene.get("scene_id"), "failed_recoverable")
        pending.append(scene)
    obj.diagnostics["resume"] = {
        "at": _now(),
        "pending_scenes": [s.get("scene_id") for s in pending],
        "count": len(pending),
    }
    obj.updated_at = _now()
    if isinstance(manifest, (str, Path)):
        save_scene_manifest(obj, manifest)
    elif isinstance(manifest, SceneManifest) and manifest.manifest_path:
        try:
            save_scene_manifest(obj, manifest.manifest_path)
        except Exception:
            pass
    return obj, pending


def resume_production(*args, **kwargs):
    manifest = None
    if args:
        manifest = args[0]
    else:
        manifest = kwargs.get("manifest") or kwargs.get("manifest_path") or kwargs.get("path")
    return resume_scene_manifest(manifest, **{k: v for k, v in kwargs.items() if k not in ("manifest", "manifest_path", "path")})


def resume_pipeline(*args, **kwargs):
    return resume_production(*args, **kwargs)


def resume_from_manifest(*args, **kwargs):
    return resume_production(*args, **kwargs)


def resume(*args, **kwargs):
    return resume_production(*args, **kwargs)


def recover_manifest(*args, **kwargs):
    return resume_production(*args, **kwargs)


def validate_scene_manifest(manifest):
    errors = []
    obj = None
    if isinstance(manifest, SceneManifest):
        obj = manifest
    elif isinstance(manifest, dict):
        try:
            obj = create_scene_manifest(manifest)
        except Exception as exc:
            return [str(exc)]
    else:
        try:
            obj = load_scene_manifest(manifest)
        except Exception as exc:
            return [str(exc)]
    if not obj.project_id:
        errors.append("project_id is required")
    if not isinstance(obj.scenes, list):
        errors.append("scenes must be a list")
    for i, scene in enumerate(obj.scenes, 1):
        if not isinstance(scene, dict):
            errors.append("scene {} is not an object".format(i))
            continue
        if not scene.get("scene_id"):
            errors.append("scene {} missing scene_id".format(i))
        if scene.get("status") not in ALL_STATUSES:
            errors.append("scene {} has invalid status {!r}".format(i, scene.get("status")))
        if not isinstance(scene.get("content", {}), dict):
            errors.append("scene {} content must be an object".format(i))
        for section in ("discovery", "asset", "verification", "reframing", "timeline", "diagnostics"):
            if section in scene and not isinstance(scene.get(section), dict):
                errors.append("scene {} {} must be an object".format(i, section))
    return errors


def validate_manifest(*args, **kwargs):
    manifest = None
    if args:
        manifest = args[0]
    else:
        manifest = kwargs.get("manifest") or kwargs.get("manifest_path") or kwargs.get("path")
    errors = validate_scene_manifest(manifest)
    if isinstance(manifest, SceneManifest):
        manifest._validation_errors = errors
    return (len(errors) == 0, errors)


def is_valid_scene_manifest(*args, **kwargs):
    manifest = args[0] if args else kwargs.get("manifest") or kwargs.get("manifest_path") or kwargs.get("path")
    return len(validate_scene_manifest(manifest)) == 0


def is_valid_manifest(*args, **kwargs):
    return is_valid_scene_manifest(*args, **kwargs)


def validate(*args, **kwargs):
    return validate_manifest(*args, **kwargs)


def diagnostics(manifest):
    if isinstance(manifest, SceneManifest):
        obj = manifest
    elif isinstance(manifest, dict):
        obj = create_scene_manifest(manifest)
    else:
        obj = load_scene_manifest(manifest)
    return obj.diagnostic_summary()


def production_status(manifest):
    return diagnostics(manifest)


def status_summary(manifest):
    return diagnostics(manifest)


def diagnostic_report(manifest):
    if isinstance(manifest, SceneManifest):
        obj = manifest
    elif isinstance(manifest, dict):
        obj = create_scene_manifest(manifest)
    else:
        obj = load_scene_manifest(manifest)
    return obj.diagnostic_text()


def production_report(manifest):
    return diagnostic_report(manifest)


def readable_status(manifest):
    return diagnostic_report(manifest)


def sync_from_plan(manifest, plan, stage="", **kwargs):
    if isinstance(manifest, (str, Path)):
        obj = load_scene_manifest(manifest)
    elif isinstance(manifest, SceneManifest):
        obj = manifest
    else:
        obj = create_scene_manifest(manifest)
    if isinstance(plan, dict):
        obj.sync_from_plan(plan, stage=stage)
    if isinstance(manifest, (str, Path)):
        save_scene_manifest(obj, manifest)
    elif isinstance(manifest, SceneManifest) and manifest.manifest_path:
        try:
            save_scene_manifest(obj, manifest.manifest_path)
        except Exception:
            pass
    return obj


def sync_manifest_with_plan(*args, **kwargs):
    return sync_from_plan(*args, **kwargs)


def update_from_plan(*args, **kwargs):
    return sync_from_plan(*args, **kwargs)


def integrate_manifest(plan, project_id=None, **kwargs):
    return create_scene_manifest(plan, project_id=project_id, **kwargs)


def file_hash(path):
    return _sha256_file(path)


def compute_hash(path):
    return _sha256_file(path)


def sha256_file(path):
    return _sha256_file(path)


def hash_file(path):
    return _sha256_file(path)


def atomic_write_json(path, payload):
    return _atomic_write_json(path, payload)


def atomic_write(path, payload):
    return _atomic_write_json(path, payload)


Manifest = SceneManifest
SceneManifestManager = SceneManifest
ProductionManifest = SceneManifest
ResumableManifest = SceneManifest

create_manifest = create_scene_manifest
build_manifest = create_scene_manifest
make_manifest = create_scene_manifest
new_scene_manifest = create_scene_manifest
manifest_from_plan = create_scene_manifest
manifest_from_scenes = create_scene_manifest

load_manifest = load_scene_manifest
read_manifest = read_scene_manifest
open_manifest = open_manifest

save_manifest = save_scene_manifest
write_manifest = write_scene_manifest
persist_manifest = persist_manifest

resume_manifest = resume_scene_manifest
resume = resume
checkpoint = checkpoint

__all__ = [
    "SceneManifest", "SCENE_STATUSES", "ALL_STATUSES",
    "STATUS_PENDING", "STATUS_SEARCHING", "STATUS_CANDIDATES_FOUND",
    "STATUS_DOWNLOADED", "STATUS_VISUALLY_VERIFIED", "STATUS_FRAMING_READY",
    "STATUS_APPROVED", "STATUS_RENDERED", "create_scene_manifest",
    "build_scene_manifest", "load_scene_manifest", "save_scene_manifest",
    "checkpoint_scene", "resume_scene_manifest", "validate_scene_manifest",
    "diagnostics",
]
