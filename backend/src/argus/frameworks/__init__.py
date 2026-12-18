"""MITRE ATT&CK and ATLAS catalogs imported from operator-supplied snapshots (task 13A). No network access.

Supported input: STIX 2.x bundle JSON (ATT&CK Enterprise `enterprise-attack-<v>.json`; ATLAS STIX export).
ATLAS.yaml is not parsed: it needs PyYAML, which is not a dependency.
"""

from .catalog import (
    Entry,
    FrameworkCatalog,
    ImportResult,
    LocalMapping,
    LocalMappings,
    SnapshotRef,
)
from .stix import ImportRejected

__all__ = ["Entry", "FrameworkCatalog", "ImportRejected", "ImportResult", "LocalMapping", "LocalMappings",
           "SnapshotRef"]
