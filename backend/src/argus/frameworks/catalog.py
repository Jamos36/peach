"""Versioned, checksum-verified MITRE ATT&CK / ATLAS catalogs with separately stored local policy mappings.

Layout under `root` (no network access anywhere):
  <framework>/<version>.json   imported catalog (immutable once written)
  <framework>/active.json      pointer to the active version, replaced atomically
  local_mappings.json          site policy mappings, own version; never written by an import
"""

import hashlib
import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import NonNegativeInt

from argus.contracts import Contract

from .stix import SOURCE_NAMES, ImportRejected, parse_bundle

Framework = Literal["attack", "atlas"]
_VERSION = re.compile(r"^\d+(\.\d+){0,3}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")


class SnapshotRef(Contract):
    """The exact snapshot an assessment used. Record this with every framework mapping."""

    framework: Framework
    version: str
    sha256: str


class Entry(Contract):
    framework: Framework
    external_id: str
    kind: Literal["tactic", "technique", "subtechnique", "mitigation"]
    name: str
    description: str
    tactics: tuple[str, ...] = ()
    mitigations: tuple[str, ...] = ()
    mitigates: tuple[str, ...] = ()
    parent: str | None = None
    subtechniques: tuple[str, ...] = ()
    snapshot: SnapshotRef


class ImportResult(Contract):
    snapshot: SnapshotRef
    counts: dict[str, int]
    retired: dict[str, int]
    dangling: NonNegativeInt
    warnings: tuple[str, ...] = ()
    local_mapping_warnings: tuple[str, ...] = ()


class LocalMapping(Contract):
    """A site policy reference to a framework ID. Kept apart from imported catalogs."""

    mapping_id: str
    framework: Framework
    external_id: str
    policy: str
    note: str | None = None
    # 13B: an approved mapping with a predicate is a deterministic suggestion rule. Patterns match fact ids of
    # argus.frameworks.mapping (`kind=value`, `*` and `?` wildcards). Every `all_of` pattern and, when given, one
    # `any_of` pattern must match; facts matching `contrary` are listed against the suggestion, never hidden.
    approved_by: str | None = None
    all_of: tuple[str, ...] = ()
    any_of: tuple[str, ...] = ()
    contrary: tuple[str, ...] = ()

    @property
    def is_rule(self) -> bool:
        return bool(self.approved_by and (self.all_of or self.any_of))


class LocalMappings(Contract):
    version: NonNegativeInt = 0
    mappings: tuple[LocalMapping, ...] = ()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".staging-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _dump(obj) -> bytes:
    return json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False).encode()


class FrameworkCatalog:
    # shortcut: catalogs are cached per process and never evicted; fine for two frameworks x a few versions.
    def __init__(self, root: Path):
        self.root = Path(root)
        self._cache: dict[Path, dict] = {}

    # --- import -------------------------------------------------------------------------------------------
    def import_snapshot(self, framework: str, path: Path, *, sha256: str, version: str,
                        max_dangling: int = 0) -> ImportResult:
        """Verify checksum, parse and validate fully, then write the catalog and activate it atomically.

        Any failure raises ImportRejected and leaves the active catalog and stored files unchanged.
        """
        if framework not in SOURCE_NAMES:
            raise ImportRejected(f"unknown framework {framework!r}")
        if not _VERSION.match(version):
            raise ImportRejected(f"invalid declared version {version!r}")
        expected = sha256.lower().removeprefix("sha256:")
        if not _SHA.match(expected):
            raise ImportRejected("expected sha256 must be 64 hex characters")
        data = Path(path).read_bytes()  # hash and parse the same bytes
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected:
            raise ImportRejected(f"checksum mismatch: expected {expected}, file has {actual}")

        parsed = parse_bundle(data, framework)
        if parsed.bundle_version != version:
            raise ImportRejected(f"declared version {version} does not match bundle version "
                                 f"{parsed.bundle_version!r}")
        if len(parsed.dangling) > max_dangling:
            raise ImportRejected(f"{len(parsed.dangling)} dangling relationships exceed tolerance {max_dangling}")

        target = self.root / framework / f"{version}.json"
        if target.exists():
            existing = self._load(target)["snapshot"]["sha256"]
            if existing != actual:
                raise ImportRejected(f"{framework} {version} already imported with sha256 {existing}")

        snap = SnapshotRef(framework=framework, version=version, sha256=actual)
        counts = {k: sum(e["kind"] == k for e in parsed.entries.values())
                  for k in ("tactic", "technique", "subtechnique", "mitigation")}
        retired = {k: sum(v == k for v in parsed.retired.values()) for k in ("revoked", "deprecated")}
        doc = {"snapshot": snap.model_dump(), "source_file": Path(path).name,
               "imported_at": datetime.now(UTC).isoformat(), "spec_version": parsed.spec_version,
               "counts": counts, "retired_counts": retired, "warnings": parsed.warnings,
               "entries": parsed.entries, "retired": parsed.retired}
        if not target.exists():
            _atomic_write(target, _dump(doc))
        self._set_active(snap)

        lm_warn = tuple(
            f"local mapping {m.mapping_id} references {m.external_id}, "
            + (f"{parsed.retired[m.external_id]} in" if m.external_id in parsed.retired else "absent from")
            + f" {framework} {version}"
            for m in self.local_mappings().mappings
            if m.framework == framework and m.external_id not in parsed.entries)
        return ImportResult(snapshot=snap, counts=counts, retired=retired, dangling=len(parsed.dangling),
                            warnings=tuple(parsed.warnings), local_mapping_warnings=lm_warn)

    # --- versions -----------------------------------------------------------------------------------------
    def _set_active(self, snap: SnapshotRef) -> None:
        _atomic_write(self.root / snap.framework / "active.json", _dump(snap.model_dump()))

    def active(self, framework: str) -> SnapshotRef | None:
        p = self.root / framework / "active.json"
        return SnapshotRef.model_validate_json(p.read_bytes()) if p.exists() else None

    def versions(self, framework: str) -> list[SnapshotRef]:
        files = [f for f in (self.root / framework).glob("*.json") if _VERSION.match(f.stem)]
        files.sort(key=lambda f: tuple(int(x) for x in f.stem.split(".")))
        return [SnapshotRef(**self._load(f)["snapshot"]) for f in files]

    def activate(self, framework: str, version: str) -> SnapshotRef:
        """Re-activate a previously imported version (rollback)."""
        if not _VERSION.match(version) or not (self.root / framework / f"{version}.json").exists():
            raise ImportRejected(f"{framework} {version} has not been imported")
        snap = SnapshotRef(**self._load(self.root / framework / f"{version}.json")["snapshot"])
        self._set_active(snap)
        return snap

    # --- query --------------------------------------------------------------------------------------------
    def _load(self, path: Path) -> dict:
        if path not in self._cache:
            self._cache[path] = json.loads(path.read_bytes())
        return self._cache[path]

    def _catalog(self, framework: str, version: str | None) -> dict | None:
        if version is None:
            snap = self.active(framework)
            if snap is None:
                return None
            version = snap.version
        p = self.root / framework / f"{version}.json"
        return self._load(p) if _VERSION.match(version) and p.exists() else None

    def resolve(self, framework: str, external_id: str, version: str | None = None) -> Entry | None:
        """Entry from the active (or given) version; None if unknown, revoked or deprecated."""
        cat = self._catalog(framework, version)
        e = cat and cat["entries"].get(external_id)
        return Entry(framework=framework, snapshot=cat["snapshot"], **e) if e else None

    def entries(self, framework: str, version: str | None = None) -> tuple[SnapshotRef, list[Entry]] | None:
        """Every active entry of the active (or given) version with its snapshot; None if not imported."""
        cat = self._catalog(framework, version)
        if cat is None:
            return None
        snap = SnapshotRef(**cat["snapshot"])
        return snap, [Entry(framework=framework, snapshot=snap, **e) for e in cat["entries"].values()]

    def retired(self, framework: str, external_id: str, version: str | None = None) -> str | None:
        """'revoked' or 'deprecated' if the ID exists only as a retired object, else None."""
        cat = self._catalog(framework, version)
        return cat["retired"].get(external_id) if cat else None

    # --- local policy mappings ----------------------------------------------------------------------------
    def local_mappings(self) -> LocalMappings:
        p = self.root / "local_mappings.json"
        return LocalMappings.model_validate_json(p.read_bytes()) if p.exists() else LocalMappings()

    def put_local_mapping(self, mapping: LocalMapping) -> LocalMappings:
        cur = self.local_mappings()
        kept = tuple(m for m in cur.mappings if m.mapping_id != mapping.mapping_id)
        new = LocalMappings(version=cur.version + 1, mappings=(*kept, mapping))
        _atomic_write(self.root / "local_mappings.json", new.model_dump_json(indent=1).encode())
        return new
