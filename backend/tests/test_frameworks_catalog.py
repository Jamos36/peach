"""Framework snapshot import and catalog resolution. Structural STIX-shaped fixtures only (public IDs)."""

import hashlib
import json
import socket

import pytest

from argus.frameworks import FrameworkCatalog, ImportRejected, LocalMapping


def _ref(eid, source="mitre-attack"):
    return [{"source_name": source, "external_id": eid}]


def _bundle(version="17.1", *, extra=(), drop=(), source="mitre-attack", collection=True):
    objs = [
        {"type": "x-mitre-tactic", "id": "x-mitre-tactic--1", "name": "Execution", "description": "tac",
         "x_mitre_shortname": "execution", "external_references": _ref("TA0002", source)},
        {"type": "attack-pattern", "id": "attack-pattern--1", "name": "Command and Scripting Interpreter",
         "description": "tech", "x_mitre_is_subtechnique": False, "external_references": _ref("T1059", source),
         "kill_chain_phases": [{"kill_chain_name": source, "phase_name": "execution"}]},
        {"type": "attack-pattern", "id": "attack-pattern--2", "name": "PowerShell", "description": "sub",
         "x_mitre_is_subtechnique": True, "external_references": _ref("T1059.001", source),
         "kill_chain_phases": [{"kill_chain_name": source, "phase_name": "execution"}]},
        {"type": "attack-pattern", "id": "attack-pattern--3", "name": "Old", "description": "old",
         "revoked": True, "external_references": _ref("T1086", source)},
        {"type": "course-of-action", "id": "course-of-action--1", "name": "Execution Prevention",
         "description": "mit", "external_references": _ref("M1038", source)},
        {"type": "course-of-action", "id": "course-of-action--2", "name": "Gone", "description": "dep",
         "x_mitre_deprecated": True, "external_references": _ref("M1999", source)},
        {"type": "relationship", "id": "relationship--1", "relationship_type": "subtechnique-of",
         "source_ref": "attack-pattern--2", "target_ref": "attack-pattern--1"},
        {"type": "relationship", "id": "relationship--2", "relationship_type": "mitigates",
         "source_ref": "course-of-action--1", "target_ref": "attack-pattern--2"},
    ]
    if collection:
        objs.insert(0, {"type": "x-mitre-collection", "id": "x-mitre-collection--1", "name": "Enterprise ATT&CK",
                        "spec_version": "2.1", "x_mitre_version": version})
    objs = [o for o in objs if o["id"] not in drop] + list(extra)
    return {"type": "bundle", "id": "bundle--1", "objects": objs}


def _write(tmp_path, bundle, name="snap.json"):
    p = tmp_path / name
    p.write_bytes(json.dumps(bundle).encode())
    return p, hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture
def cat(tmp_path):
    return FrameworkCatalog(tmp_path / "frameworks")


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def test_import_and_resolve_offline(cat, tmp_path, no_network):
    p, sha = _write(tmp_path, _bundle())
    res = cat.import_snapshot("attack", p, sha256=sha, version="17.1")
    assert res.snapshot.version == "17.1" and res.snapshot.sha256 == sha
    assert res.counts == {"tactic": 1, "technique": 1, "subtechnique": 1, "mitigation": 1}
    assert res.retired == {"revoked": 1, "deprecated": 1}

    t = cat.resolve("attack", "T1059")
    assert t.kind == "technique" and t.name == "Command and Scripting Interpreter" and t.description == "tech"
    assert t.tactics == ("TA0002",) and t.subtechniques == ("T1059.001",) and t.parent is None
    assert t.snapshot == res.snapshot

    s = cat.resolve("attack", "T1059.001")
    assert s.kind == "subtechnique" and s.parent == "T1059" and s.mitigations == ("M1038",)

    assert cat.resolve("attack", "TA0002").kind == "tactic"
    m = cat.resolve("attack", "M1038")
    assert m.kind == "mitigation" and m.mitigates == ("T1059.001",)

    assert cat.resolve("attack", "T1086") is None  # revoked: counted, not resolvable
    assert cat.retired("attack", "T1086") == "revoked" and cat.retired("attack", "M1999") == "deprecated"
    assert cat.resolve("attack", "T9999") is None


def test_snapshot_reference_recorded(cat, tmp_path):
    p, sha = _write(tmp_path, _bundle())
    cat.import_snapshot("attack", p, sha256="sha256:" + sha.upper(), version="17.1")
    ref = cat.active("attack")
    assert (ref.framework, ref.version, ref.sha256) == ("attack", "17.1", sha)
    assert [v.version for v in cat.versions("attack")] == ["17.1"]
    assert cat.active("atlas") is None


def test_checksum_mismatch_rejected(cat, tmp_path):
    p, _ = _write(tmp_path, _bundle())
    with pytest.raises(ImportRejected, match="checksum"):
        cat.import_snapshot("attack", p, sha256="0" * 64, version="17.1")
    assert cat.active("attack") is None


@pytest.mark.parametrize("declared, bundle_version, collection, match", [
    ("18.0", "17.1", True, "version"),        # declared != bundle metadata
    ("latest", "latest", True, "version"),    # malformed version
    ("17.1", "17.1", False, "collection"),    # no version metadata
])
def test_invalid_version_keeps_previous_active(cat, tmp_path, declared, bundle_version, collection, match):
    p, sha = _write(tmp_path, _bundle("17.0"), "old.json")
    cat.import_snapshot("attack", p, sha256=sha, version="17.0")
    before = sorted((f.name, f.read_bytes()) for f in cat.root.rglob("*") if f.is_file())

    p2, sha2 = _write(tmp_path, _bundle(bundle_version, collection=collection), "new.json")
    with pytest.raises(ImportRejected, match=match):
        cat.import_snapshot("attack", p2, sha256=sha2, version=declared)

    assert cat.active("attack").version == "17.0" and cat.resolve("attack", "T1059") is not None
    assert sorted((f.name, f.read_bytes()) for f in cat.root.rglob("*") if f.is_file()) == before


@pytest.mark.parametrize("bundle, match", [
    (b"{not json", "JSON"),
    (json.dumps({"type": "bundle", "objects": []}).encode(), "collection"),
    (json.dumps(_bundle(drop={"x-mitre-tactic--1", "attack-pattern--1", "attack-pattern--2",
                              "course-of-action--1", "relationship--1", "relationship--2"})).encode(), "empty"),
    (json.dumps(_bundle(extra=[{"type": "attack-pattern", "id": "attack-pattern--9", "name": "Dup",
                                "external_references": _ref("T1059")}])).encode(), "duplicate"),
    (json.dumps(_bundle(extra=[{"type": "relationship", "id": "relationship--9", "relationship_type": "mitigates",
                                "source_ref": "course-of-action--1", "target_ref": "attack-pattern--404"}])).encode(),
     "dangling"),
])
def test_malformed_bundles_rejected(cat, tmp_path, bundle, match):
    p = tmp_path / "bad.json"
    p.write_bytes(bundle)
    with pytest.raises(ImportRejected, match=match):
        cat.import_snapshot("attack", p, sha256=hashlib.sha256(bundle).hexdigest(), version="17.1")
    assert cat.active("attack") is None


def test_dangling_within_tolerance_is_reported(cat, tmp_path):
    rel = {"type": "relationship", "id": "relationship--9", "relationship_type": "mitigates",
           "source_ref": "course-of-action--1", "target_ref": "attack-pattern--404"}
    p, sha = _write(tmp_path, _bundle(extra=[rel]))
    res = cat.import_snapshot("attack", p, sha256=sha, version="17.1", max_dangling=1)
    assert res.dangling == 1 and any("relationship--9" in w for w in res.warnings)


def test_same_version_different_checksum_rejected(cat, tmp_path):
    p, sha = _write(tmp_path, _bundle())
    cat.import_snapshot("attack", p, sha256=sha, version="17.1")
    b = _bundle()
    b["objects"][1]["description"] = "changed"
    p2, sha2 = _write(tmp_path, b, "other.json")
    with pytest.raises(ImportRejected, match="already imported"):
        cat.import_snapshot("attack", p2, sha256=sha2, version="17.1")
    assert cat.active("attack").sha256 == sha


def test_reactivate_earlier_version(cat, tmp_path):
    for v in ("17.0", "17.1"):
        p, sha = _write(tmp_path, _bundle(v), f"{v}.json")
        cat.import_snapshot("attack", p, sha256=sha, version=v)
    assert cat.active("attack").version == "17.1"
    cat.activate("attack", "17.0")
    assert cat.active("attack").version == "17.0" and cat.resolve("attack", "T1059").snapshot.version == "17.0"
    assert cat.resolve("attack", "T1059", version="17.1").snapshot.version == "17.1"


def test_local_mappings_preserved_across_imports_with_dangling_warning(cat, tmp_path):
    p, sha = _write(tmp_path, _bundle("17.0"), "a.json")
    cat.import_snapshot("attack", p, sha256=sha, version="17.0")
    cat.put_local_mapping(LocalMapping(mapping_id="map-1", framework="attack", external_id="T1059.001",
                                       policy="pol-1"))
    cat.put_local_mapping(LocalMapping(mapping_id="map-2", framework="attack", external_id="T1059", policy="pol-2"))
    lm_file = cat.root / "local_mappings.json"
    before = lm_file.read_bytes()
    assert cat.local_mappings().version == 2

    p2, sha2 = _write(tmp_path, _bundle("17.1", drop={"attack-pattern--2", "relationship--1", "relationship--2"}),
                      "b.json")
    res = cat.import_snapshot("attack", p2, sha256=sha2, version="17.1")

    assert lm_file.read_bytes() == before  # never rewritten by an import
    assert [m.mapping_id for m in cat.local_mappings().mappings] == ["map-1", "map-2"]
    assert len(res.local_mapping_warnings) == 1 and "map-1" in res.local_mapping_warnings[0]
    assert "T1059.001" in res.local_mapping_warnings[0]
    assert "T1059.001" not in json.dumps(json.loads((cat.root / "attack" / "17.1.json").read_text())["entries"])


def test_atlas_stix_bundle(cat, tmp_path, no_network):
    b = _bundle("4.9.0", source="mitre-atlas")
    # ATLAS bundles may embed ATT&CK objects; only mitre-atlas references belong to the ATLAS catalog.
    b["objects"].append({"type": "attack-pattern", "id": "attack-pattern--77", "name": "Foreign",
                         "external_references": _ref("T1078")})
    for o in b["objects"]:
        for r in o.get("external_references", []):
            if r["source_name"] == "mitre-atlas":
                r["external_id"] = {"TA0002": "AML.TA0005", "T1059": "AML.T0011", "T1059.001": "AML.T0011.000",
                                    "M1038": "AML.M0000"}.get(r["external_id"], "AML." + r["external_id"])
    p, sha = _write(tmp_path, b)
    res = cat.import_snapshot("atlas", p, sha256=sha, version="4.9.0")
    assert res.counts["technique"] == 1
    sub = cat.resolve("atlas", "AML.T0011.000")
    assert sub.parent == "AML.T0011" and sub.tactics == ("AML.TA0005",) and sub.mitigations == ("AML.M0000",)
    assert cat.resolve("atlas", "T1078") is None


def test_unknown_framework_rejected(cat, tmp_path):
    p, sha = _write(tmp_path, _bundle())
    with pytest.raises(ImportRejected, match="framework"):
        cat.import_snapshot("capec", p, sha256=sha, version="17.1")
