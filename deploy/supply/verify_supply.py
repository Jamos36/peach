"""Verify an ARGUS supply directory against the inventory before building (task 20B).

    python3 deploy/supply/verify_supply.py /opt/argus-supply [--inventory deploy/inventory/inventory.json]
        [--optional] [--python-dev] [--allow-unrecorded] [--json]

Stdlib only, no network. Checks every artifact the image build needs, at its inventory placement rebased from
/opt/argus-supply/ onto the given directory:

- Python wheels (scope runtime; optional extras with --optional, pytest/ruff set with --python-dev): sha256 and size
  from backend/uv.lock.
- npm packages the frontend build stage installs (build and build-only dev scope): the package-lock `integrity`
  digest, against `npm/<name>-<version>.tgz` when present, else the npm cache entry
  (`npm/_cacache/content-v2/<algo>/<hex>`) that `npm ci --offline` would use. package-lock records no size.
- Base image tarballs and framework snapshots from deploy/inventory/artifacts.toml: sha256 of the supplied file and
  its size, as recorded there by the operator. A file present without a recorded hash is UNRECORDED: verification
  is impossible, and the observed sha256 and size are printed so the operator can record them after checking them
  against the supplier's published value. Optional models, Debian packages and site files are checked only with
  --optional.

Results: ok, MISSING, MISMATCH, UNRECORDED; files in wheels/runtime that the inventory does not list are reported as
extra (pip ignores them). Exit 0 only when every checked artifact is ok (UNRECORDED counts as a failure unless
--allow-unrecorded); otherwise 1.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
from pathlib import Path

PLACEMENT_ROOT = "/opt/argus-supply/"
REPO = Path(__file__).resolve().parents[2]
REQUIRED_ARTIFACT_KINDS = {"base image", "framework snapshot"}
NPM_SCOPES = {"build", "dev — build only"}


def digest(path: Path, algo: str) -> bytes:
    h = hashlib.new(algo)
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.digest()


def rebase(placement: str, supply: Path) -> Path:
    placement = placement.split(" (", 1)[0].strip()  # "…/x.tar (docker load -i)"
    if not placement.startswith(PLACEMENT_ROOT):
        raise ValueError(f"placement outside {PLACEMENT_ROOT}: {placement}")
    return supply / placement[len(PLACEMENT_ROOT):]


def result(status: str, kind: str, name: str, path: Path | None, detail: str = "") -> dict:
    return {"status": status, "kind": kind, "name": name, "path": str(path) if path else None, "detail": detail}


def check_wheel(e: dict, supply: Path) -> dict:
    path = rebase(e["placement"], supply)
    name = f"{e['name']} {e['version']}"
    if not path.is_file():
        return result("MISSING", "wheel", name, path)
    algo, _, want = e["hash"].partition(":")
    got = digest(path, algo).hex()
    if got != want:
        return result("MISMATCH", "wheel", name, path, f"{algo} {got}, expected {want}")
    if e.get("size") is not None and path.stat().st_size != e["size"]:
        return result("MISMATCH", "wheel", name, path, f"size {path.stat().st_size}, expected {e['size']}")
    return result("ok", "wheel", name, path)


def _sri(integrity: str) -> tuple[str, bytes]:
    """Strongest digest of a Subresource Integrity string ("sha512-<base64> sha1-<base64>")."""
    order = {"sha512": 3, "sha384": 2, "sha256": 1, "sha1": 0}
    parts = [p.split("-", 1) for p in integrity.split() if "-" in p]
    algo, b64 = max(parts, key=lambda p: order.get(p[0], -1))
    return algo, base64.b64decode(b64.split("?", 1)[0])


def check_npm(e: dict, supply: Path) -> dict:
    name = f"{e['name']} {e['version']}"
    if not e.get("hash"):
        return result("UNRECORDED", "npm", name, None, "no integrity in package-lock.json")
    algo, want = _sri(e["hash"])
    tarball = rebase(e["placement"], supply)
    cached = supply / "npm" / "_cacache" / "content-v2" / algo / want.hex()[:2] / want.hex()[2:4] / want.hex()[4:]
    path = tarball if tarball.is_file() else cached if cached.is_file() else None
    if path is None:
        return result("MISSING", "npm", name, tarball, "no tarball and no npm cache entry")
    if digest(path, algo) != want:
        return result("MISMATCH", "npm", name, path, f"{algo} does not match package-lock integrity")
    return result("ok", "npm", name, path, f"size {path.stat().st_size}")


def check_artifact(a: dict, supply: Path) -> dict:
    kind, name = a["kind"], a["name"]
    try:
        target = rebase(a.get("placement", ""), supply)
    except ValueError as exc:
        return result("SKIPPED", kind, name, None, str(exc))
    files = sorted(p for p in target.iterdir() if p.is_file()) if target.is_dir() else [target] if target.is_file() else []
    if not files:
        return result("MISSING", kind, name, target)
    want = (a.get("sha256") or "").removeprefix("sha256:").lower()
    size = str(a.get("size") or "")
    observed = {p: digest(p, "sha256").hex() for p in files}
    if not want:
        seen = "; ".join(f"{p.name} sha256 {h} size {p.stat().st_size}" for p, h in observed.items())
        return result("UNRECORDED", kind, name, target, f"record in artifacts.toml after checking: {seen}")
    match = [p for p, h in observed.items() if h == want]
    if not match:
        return result("MISMATCH", kind, name, target, f"no file with sha256 {want}")
    if size and str(match[0].stat().st_size) != size:
        return result("MISMATCH", kind, name, match[0], f"size {match[0].stat().st_size}, expected {size}")
    return result("ok", kind, name, match[0])


def verify(supply: Path, inventory: dict, optional: bool = False, python_dev: bool = False) -> list[dict]:
    py_scopes = {"runtime"} | ({"dev — not in image"} if python_dev else set())
    out = []
    listed = set()
    for e in inventory["entries"]:
        if e["ecosystem"] == "python" and (e["scope"] in py_scopes or (optional and e["scope"].startswith("optional"))):
            out.append(check_wheel(e, supply))
            listed.add(Path(out[-1]["path"]).name)
        elif e["ecosystem"] == "npm" and e["scope"] in NPM_SCOPES:
            out.append(check_npm(e, supply))
    for a in inventory.get("artifacts", []):
        if a["kind"] in REQUIRED_ARTIFACT_KINDS or optional:
            out.append(check_artifact(a, supply))
    runtime_dir = supply / "wheels" / "runtime"
    if runtime_dir.is_dir():
        for p in sorted(runtime_dir.iterdir()):
            if p.is_file() and p.name not in listed:
                out.append(result("extra", "wheel", p.name, p, "not in the inventory; pip ignores it"))
    return out


def failed(results: list[dict], allow_unrecorded: bool = False) -> list[dict]:
    bad = {"MISSING", "MISMATCH"} | (set() if allow_unrecorded else {"UNRECORDED"})
    return [r for r in results if r["status"] in bad]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("supply", type=Path, nargs="?", default=Path(PLACEMENT_ROOT))
    ap.add_argument("--inventory", type=Path, default=REPO / "deploy" / "inventory" / "inventory.json")
    ap.add_argument("--optional", action="store_true", help="also optional extras, models, debs, site files")
    ap.add_argument("--python-dev", action="store_true", help="also the Python dev set (pytest, ruff)")
    ap.add_argument("--allow-unrecorded", action="store_true", help="do not fail on artifacts with no recorded hash")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
    results = verify(args.supply, inventory, args.optional, args.python_dev)
    bad = failed(results, args.allow_unrecorded)
    if args.json:
        print(json.dumps({"results": results, "failed": len(bad)}, indent=2, ensure_ascii=False))
    else:
        for r in results:
            if r["status"] != "ok":
                print(f"{r['status']:<10} {r['kind']}: {r['name']}  {r['path'] or ''}  {r['detail']}".rstrip())
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print("summary: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f"; failed {len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
