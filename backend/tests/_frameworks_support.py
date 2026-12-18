"""Shared helpers for test_frameworks_mapping*.py: tiny STIX-shaped ATT&CK / ATLAS snapshots (public IDs only)."""

import hashlib
import json
from pathlib import Path

from argus.frameworks import FrameworkCatalog, LocalMapping

SOURCES = {"attack": "mitre-attack", "atlas": "mitre-atlas"}
VERSIONS = {"attack": "17.1", "atlas": "4.9.0"}
# framework -> (external id, stix type, extra fields)
ENTRIES = {
    "attack": [("TA0002", "x-mitre-tactic", {"x_mitre_shortname": "execution"}),
               ("T1059", "attack-pattern", {"x_mitre_is_subtechnique": False}),
               ("T1059.001", "attack-pattern", {"x_mitre_is_subtechnique": True}),
               ("T1105", "attack-pattern", {"x_mitre_is_subtechnique": False}),
               ("T1086", "attack-pattern", {"revoked": True}),
               ("M1038", "course-of-action", {})],
    "atlas": [("AML.T0010", "attack-pattern", {"x_mitre_is_subtechnique": False}),
              ("AML.T0011", "attack-pattern", {"x_mitre_is_subtechnique": False})],
}


def bundle(framework: str) -> dict:
    source = SOURCES[framework]
    objs = [{"type": "x-mitre-collection", "id": "x-mitre-collection--1", "name": "collection-1",
             "spec_version": "2.1", "x_mitre_version": VERSIONS[framework]}]
    for i, (eid, typ, extra) in enumerate(ENTRIES[framework]):
        o = {"type": typ, "id": f"{typ}--{i}", "name": f"name-{eid}", "description": "desc",
             "external_references": [{"source_name": source, "external_id": eid}], **extra}
        if typ == "attack-pattern":
            o["kill_chain_phases"] = [{"kill_chain_name": source, "phase_name": "execution"}]
        objs.append(o)
    if framework == "attack":
        objs.append({"type": "relationship", "id": "relationship--1", "relationship_type": "subtechnique-of",
                     "source_ref": "attack-pattern--2", "target_ref": "attack-pattern--1"})
    return {"type": "bundle", "id": "bundle--1", "objects": objs}


def catalog(root: Path, frameworks=("attack", "atlas")) -> FrameworkCatalog:
    root.mkdir(parents=True, exist_ok=True)
    cat = FrameworkCatalog(root / "frameworks")
    for fw in frameworks:
        p = root / f"{fw}.json"
        p.write_bytes(json.dumps(bundle(fw)).encode())
        cat.import_snapshot(fw, p, sha256=hashlib.sha256(p.read_bytes()).hexdigest(), version=VERSIONS[fw])
    return cat


def rule(mapping_id: str, framework: str, external_id: str, *, all_of=(), any_of=(), contrary=(),
         approved_by: str | None = "reviewer-1") -> LocalMapping:
    return LocalMapping(mapping_id=mapping_id, framework=framework, external_id=external_id, policy=f"pol-{mapping_id}",
                        approved_by=approved_by, all_of=tuple(all_of), any_of=tuple(any_of), contrary=tuple(contrary))
