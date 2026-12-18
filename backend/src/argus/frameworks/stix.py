"""Parse an operator-supplied MITRE STIX 2.x bundle (ATT&CK Enterprise or ATLAS) into catalog entries.

Pure function over bytes: no file, network or clock access. Content is treated as inert data.
"""

import json
from dataclasses import dataclass, field

SOURCE_NAMES = {"attack": "mitre-attack", "atlas": "mitre-atlas"}
_KINDS = {"x-mitre-tactic": "tactic", "attack-pattern": "technique", "course-of-action": "mitigation"}


class ImportRejected(ValueError):
    """A snapshot failed verification or validation. The active catalog is unchanged."""


@dataclass
class Parsed:
    bundle_version: str
    spec_version: str | None
    entries: dict[str, dict]
    retired: dict[str, str]  # external_id -> "revoked" | "deprecated"
    dangling: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _external_id(obj: dict, source: str) -> str | None:
    for ref in obj.get("external_references") or ():
        if isinstance(ref, dict) and ref.get("source_name") == source and isinstance(ref.get("external_id"), str):
            return ref["external_id"]
    return None


def _collection(objects: list[dict]) -> dict:
    cols = [o for o in objects if o.get("type") == "x-mitre-collection"]
    if len(cols) != 1:
        raise ImportRejected(f"bundle must contain exactly one x-mitre-collection (found {len(cols)})")
    col = cols[0]
    if not isinstance(col.get("x_mitre_version"), str):
        raise ImportRejected("x-mitre-collection has no x_mitre_version")
    spec = col.get("spec_version")
    if spec is not None and not str(spec).startswith("2."):
        raise ImportRejected(f"unsupported STIX spec_version {spec!r}")
    return col


def parse_bundle(data: bytes, framework: str) -> Parsed:
    source = SOURCE_NAMES[framework]
    try:
        bundle = json.loads(data)
    except (ValueError, UnicodeDecodeError) as e:
        raise ImportRejected(f"snapshot is not valid JSON: {e.__class__.__name__}") from None
    if not isinstance(bundle, dict) or bundle.get("type") != "bundle" or not isinstance(bundle.get("objects"), list):
        raise ImportRejected("snapshot is not a STIX bundle (type 'bundle' with an 'objects' list)")
    objects = [o for o in bundle["objects"] if isinstance(o, dict)]
    col = _collection(objects)

    by_stix: dict[str, str] = {}  # active STIX id -> external_id
    known: set[str] = set()       # every STIX id in the bundle, incl. retired and foreign objects
    entries: dict[str, dict] = {}
    retired: dict[str, str] = {}
    shortnames: dict[str, str] = {}
    for o in objects:
        known.add(o.get("id"))
        kind = _KINDS.get(o.get("type"))
        eid = _external_id(o, source) if kind else None
        if eid is None:
            continue
        if o.get("revoked") or o.get("x_mitre_deprecated"):
            retired[eid] = "revoked" if o.get("revoked") else "deprecated"
            continue
        if eid in entries:
            raise ImportRejected(f"duplicate external ID {eid}")
        if kind == "technique" and o.get("x_mitre_is_subtechnique"):
            kind = "subtechnique"
        by_stix[o["id"]] = eid
        entries[eid] = {"external_id": eid, "kind": kind, "name": str(o.get("name", "")),
                        "description": str(o.get("description", "")), "tactics": [], "mitigations": [],
                        "mitigates": [], "parent": None, "subtechniques": [],
                        "_phases": [p.get("phase_name") for p in o.get("kill_chain_phases") or ()
                                    if isinstance(p, dict)]}
        if kind == "tactic" and isinstance(o.get("x_mitre_shortname"), str):
            shortnames[o["x_mitre_shortname"]] = eid
    for eid in retired.keys() & entries.keys():
        del retired[eid]  # an active object reuses the ID; it resolves normally
    if not entries:
        raise ImportRejected(f"snapshot is empty: no active objects with {source} external IDs")

    parsed = Parsed(col["x_mitre_version"], col.get("spec_version"), entries, retired)
    for o in objects:
        rtype = o.get("relationship_type")
        if o.get("type") != "relationship" or rtype not in ("mitigates", "subtechnique-of"):
            continue
        if o.get("revoked") or o.get("x_mitre_deprecated"):
            continue
        src, tgt = o.get("source_ref"), o.get("target_ref")
        if src not in known or tgt not in known:
            parsed.dangling.append(str(o.get("id")))
            continue
        if src not in by_stix or tgt not in by_stix:
            continue  # points at a retired or foreign object: nothing to link
        s, t = entries[by_stix[src]], entries[by_stix[tgt]]
        if rtype == "mitigates":
            s["mitigates"].append(t["external_id"])
            t["mitigations"].append(s["external_id"])
        else:
            s["kind"], s["parent"] = "subtechnique", t["external_id"]
            t["subtechniques"].append(s["external_id"])

    for e in entries.values():
        for phase in e.pop("_phases"):
            if phase in shortnames:
                e["tactics"].append(shortnames[phase])
            else:
                parsed.warnings.append(f"{e['external_id']}: unknown tactic phase {phase!r}")
        for k in ("tactics", "mitigations", "mitigates", "subtechniques"):
            e[k] = sorted(set(e[k]))
    parsed.warnings.extend(f"dangling relationship {r}" for r in parsed.dangling)
    return parsed
