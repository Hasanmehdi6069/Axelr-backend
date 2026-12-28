# axelr_packmanager.py
"""axelr_packmanager.py — Model pack download, hash verify, install, delete.

Single source of truth: aether_registry.json (22 locked Aether models).
Download only production-gated pinned files, direct publisher-to-device.

Safety rules (non-negotiable):
  * pack_id is validated; path traversal is rejected everywhere.
    (Old delete_pack("../../x") would rmtree outside packs_dir.)
  * Only https URLs by default. Placeholder url/sha256 = refused.
  * "Already installed" is claimed only after re-hashing the file.
  * Install is temp-file + fsync + atomic rename, hash first.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from .axelr_utils import get_logger  # type: ignore
except Exception:
    def get_logger(name: str) -> logging.Logger:  # type: ignore
        return logging.getLogger(name)

logger = get_logger(__name__)

__all__ = ["PackInfo", "DownloadResult", "PackManager"]

_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CHUNK = 262144  # 256 KiB; 8 KiB made large packs needlessly slow


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


@dataclass(frozen=True)
class PackInfo:
    pack_id: str
    name: str
    description: str
    size_mb: int
    sha256: str
    url: str
    installed: bool
    installed_path: Optional[str] = None
    fallback: Optional[str] = None
    # appended (registry v2)
    tier: str = ""
    adapter: str = ""
    languages: Tuple[str, ...] = ()
    resident_mb: Optional[int] = None
    enabled: bool = False
    lane: str = ""
    role: str = ""
    status: str = ""
    production_enabled: bool = False
    gate_reasons: Tuple[str, ...] = ()
    files: Tuple[Dict[str, Any], ...] = ()


@dataclass(frozen=True)
class DownloadResult:
    success: bool
    pack_id: str
    bytes_downloaded: int
    hash_verified: bool
    error: Optional[str] = None


class PackManager:
    def __init__(self, packs_dir: Optional[str] = None,
                 manifest_path: Optional[str] = None,
                 allow_http: bool = False, allow_file_urls: bool = False):
        base = Path(__file__).parent
        self.packs_dir = Path(packs_dir) if packs_dir else base / "models"
        self.packs_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_path = Path(manifest_path) if manifest_path \
            else base / "aether_registry.json"
        self.allow_http = allow_http
        self.allow_file_urls = allow_file_urls  # tests/dev only
        self._manifest: Optional[Dict[str, Any]] = None
        self._lock = threading.Lock()

    # -- registry ---------------------------------------------------
    def _load_manifest(self) -> Dict[str, Any]:
        if self._manifest is None:
            self._manifest = json.loads(
                self.manifest_path.read_text(encoding="utf-8"))
        return self._manifest

    def _entries(self) -> List[Dict[str, Any]]:
        data = self._load_manifest()
        if "aether" not in str(data.get("owner") or "").lower():
            raise ValueError("pack registry owner must be aether")
        return [dict(m) for m in data.get("models", [])]

    def _entry(self, pack_id: str) -> Optional[Dict[str, Any]]:
        for m in self._entries():
            if m.get("model_id") == pack_id:
                return m
        return None

    @staticmethod
    def _gate_reasons(m: Dict[str, Any]) -> Tuple[str, ...]:
        from .axelr_aether_pipeline import production_gate_reasons
        return production_gate_reasons(m)

    def _pack_dir(self, pack_id: str) -> Path:
        if not _PACK_ID_RE.match(pack_id) or pack_id in (".", ".."):
            raise ValueError(f"invalid pack_id: {pack_id!r}")
        target = (self.packs_dir / pack_id).resolve()
        if target.parent != self.packs_dir.resolve():
            raise ValueError(f"pack_id escapes packs_dir: {pack_id!r}")
        return self.packs_dir / pack_id

    # -- listing ----------------------------------------------------
    def list_available_packs(self) -> List[PackInfo]:
        packs = []
        for m in self._entries():
            pack_id = str(m.get("model_id") or "")
            files = tuple(dict(f) for f in (m.get("files") or []) if isinstance(f, dict))
            first = files[0] if files else {}
            reasons = self._gate_reasons(m)
            installed = self.is_pack_installed(pack_id)
            packs.append(PackInfo(
                pack_id=pack_id, name=m.get("name", pack_id),
                description=m.get("role", ""),
                size_mb=int(m.get("download_mb") or 0),
                sha256=str(first.get("sha256") or ""), url=str(first.get("url") or ""),
                installed=installed,
                installed_path=str(self.packs_dir / pack_id) if installed else None,
                fallback=None, tier=m.get("tier", ""), adapter=m.get("lane", ""),
                languages=tuple(m.get("languages") or ()),
                resident_mb=m.get("resident_peak_mb"), enabled=not reasons,
                lane=m.get("lane", ""), role=m.get("role", ""),
                status=m.get("status", ""),
                production_enabled=bool(m.get("production_enabled")),
                gate_reasons=reasons, files=files))
        return packs

    def list_installed_packs(self) -> List[str]:
        return sorted(p.name for p in self.packs_dir.iterdir()
                      if p.is_dir() and not p.is_symlink())

    def is_pack_installed(self, pack_id: str) -> bool:
        try:
            pack_dir = self._pack_dir(pack_id)
        except ValueError:
            return False
        entry = self._entry(pack_id)
        if not entry or self._gate_reasons(entry):
            return False
        files = entry.get("files") or []
        if pack_id == "os-native":
            return True
        if not files or not pack_dir.is_dir() or pack_dir.is_symlink():
            return False
        for f in files:
            target = (pack_dir / str(f.get("path") or "")).resolve()
            if pack_dir.resolve() not in target.parents and target.parent != pack_dir.resolve():
                return False
            if not target.is_file() or target.stat().st_size != f.get("bytes"):
                return False
            if self._hash_file(target) != str(f.get("sha256")).lower():
                return False
        return True

    # -- download ---------------------------------------------------
    @staticmethod
    def _hash_file(path: Path) -> str:
        hasher = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(_CHUNK):
                hasher.update(chunk)
        return hasher.hexdigest()

    def _check_url(self, url: str) -> Optional[str]:
        if url.startswith("https://"):
            return None
        if self.allow_http and url.startswith("http://"):
            return None
        if self.allow_file_urls and url.startswith("file://"):
            return None
        return "url_not_https"

    def download_pack(self, pack_id: str, url: Optional[str] = None,
                      sha256: Optional[str] = None, size_mb: int = 0,
                      progress: Optional[Callable[[int], None]] = None
                      ) -> DownloadResult:
        """Direct publisher-to-device download of every pinned file.
        url/sha256 overrides are refused for locked packs: the registry pin
        is the only trust root. Axelr backend never carries model bytes."""
        if url is not None or sha256 is not None:
            return DownloadResult(False, pack_id, 0, False,
                                  "override_refused: locked registry pin only")
        try:
            pack_dir = self._pack_dir(pack_id)
        except ValueError as e:
            return DownloadResult(False, pack_id, 0, False, str(e))
        entry = self._entry(pack_id)
        if entry is None:
            return DownloadResult(False, pack_id, 0, False, "unknown_model_id")
        reasons = self._gate_reasons(entry)
        if reasons:
            return DownloadResult(False, pack_id, 0, False,
                                  "model_not_production_ready:" + ",".join(reasons))
        if pack_id == "os-native":
            return DownloadResult(True, pack_id, 0, True)
        files = entry.get("files") or []
        total = 0
        with self._lock:
            if self.is_pack_installed(pack_id):
                return DownloadResult(True, pack_id, 0, True)
            pack_dir.mkdir(parents=True, exist_ok=True)
            for f in files:
                rel = str(f["path"]); file_url = str(f["url"])
                want_sha = str(f["sha256"]).lower(); want_bytes = int(f["bytes"])
                if err := self._check_url(file_url):
                    return DownloadResult(False, pack_id, total, False, err)
                target = (pack_dir / rel).resolve()
                if pack_dir.resolve() not in target.parents and target.parent != pack_dir.resolve():
                    return DownloadResult(False, pack_id, total, False, "file_path_escapes_pack")
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_file() and target.stat().st_size == want_bytes \
                        and self._hash_file(target) == want_sha:
                    continue
                tmp = target.with_name(target.name + ".downloading")
                hasher, downloaded = hashlib.sha256(), 0
                try:
                    req = urllib.request.Request(file_url, headers={"User-Agent": "Axelr-Aether/2.2"})
                    with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
                        if err := self._check_url(resp.geturl()):
                            return DownloadResult(False, pack_id, total, False, err)
                        while chunk := resp.read(_CHUNK):
                            downloaded += len(chunk)
                            if downloaded > want_bytes:
                                raise ValueError("download_exceeds_pinned_bytes")
                            out.write(chunk); hasher.update(chunk)
                            if progress:
                                progress(total + downloaded)
                        out.flush(); os.fsync(out.fileno())
                    if downloaded != want_bytes or hasher.hexdigest() != want_sha:
                        tmp.unlink(missing_ok=True)
                        return DownloadResult(False, pack_id, total + downloaded, False, "hash_or_size_mismatch")
                    os.replace(tmp, target)
                    total += downloaded
                except Exception as e:
                    tmp.unlink(missing_ok=True)
                    logger.error("download failed pack=%s file=%s: %s", pack_id, rel, e)
                    return DownloadResult(False, pack_id, total + downloaded, False, str(e))
            (pack_dir / "pack.json").write_text(json.dumps({
                "pack_id": pack_id, "tier": entry.get("tier", ""),
                "lane": entry.get("lane", ""), "repo": entry.get("repo"),
                "revision": entry.get("revision"),
                "files": [{"path": f["path"], "sha256": f["sha256"], "bytes": f["bytes"]} for f in files],
            }, indent=2), encoding="utf-8")
            logger.info("installed pack=%s bytes=%d", pack_id, total)
            return DownloadResult(True, pack_id, total, True)

    def delete_pack(self, pack_id: str) -> bool:
        try:
            pack_dir = self._pack_dir(pack_id)
        except ValueError:
            logger.warning("refusing delete of invalid pack_id %r", pack_id)
            return False
        if not pack_dir.is_dir() or pack_dir.is_symlink():
            return False
        with self._lock:
            shutil.rmtree(pack_dir)
        logger.info("deleted pack=%s", pack_id)
        return True

    def get_fallback_chain(self, pack_id: str) -> List[str]:
        """Locked fallback order: same primary language, lower tier first
        step-down, emergency Whisper last. Gate-closed models are listed for
        visibility but download_pack still refuses them."""
        entry = self._entry(pack_id)
        if entry is None:
            return []
        order = {"Layer0": 0, "Nano": 1, "Feather": 2, "Spark": 3,
                 "Prime": 4, "Apex": 5, "Master": 6}
        primary = set(entry.get("primary_languages") or [])
        chain = [pack_id]
        rest = [m for m in self._entries() if m.get("model_id") != pack_id]
        rest.sort(key=lambda m: (
            0 if primary & set(m.get("primary_languages") or []) else 1,
            1 if "emergency" in str(m.get("role", "")).lower() else 0,
            abs(order.get(m.get("tier", ""), 99) - order.get(entry.get("tier", ""), 99)),
            -int(m.get("quality_rank") or 0)))
        chain.extend(str(m["model_id"]) for m in rest)
        return chain
