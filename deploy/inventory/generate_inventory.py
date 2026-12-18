"""Generate the ARGUS supplied-requirements inventory (task 00B).

Reads backend/uv.lock, frontend/package-lock.json (if present) and deploy/inventory/artifacts.toml;
writes deploy/inventory/REQUIREMENTS_INVENTORY.md and deploy/inventory/inventory.json.
Stdlib only, no network. Never invents hashes or licenses: unknown values are listed as missing.

Usage: python deploy/inventory/generate_inventory.py [--root REPO_ROOT]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tomllib
from email.parser import Parser
from pathlib import Path

UNKNOWN_LICENSE = "unknown — operator to verify"
DEV = "dev — not in image"
RUNTIME = "runtime"
OFF_TARGET = "not needed on linux target"


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def sha256_file(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


# --- wheels -----------------------------------------------------------------------------------

def wheel_score(filename: str, py_tag: str, arch: str) -> int:
    """0 = not installable on cp3XY/linux/<arch> glibc; higher = more specific match."""
    py, abi, plat = filename[: -len(".whl")].split("-")[-3:]
    plats = plat.split(".")
    if plat != "any" and not any(p.startswith("manylinux") and p.endswith("_" + arch) for p in plats):
        return 0
    pys, abis = py.split("."), abi.split(".")
    minor = int(py_tag[3:])
    if py_tag in pys and py_tag in abis:
        return 3
    if "abi3" in abis and any(p.startswith("cp3") and int(p[3:]) <= minor for p in pys):
        return 2
    if "none" in abis and any(p in ("py3", f"py3{minor}") for p in pys):
        return 1
    return 0


def pick_wheel(wheels: list[dict], py_tag: str, arch: str) -> dict | None:
    best = max(wheels, key=lambda w: wheel_score(w["url"].rsplit("/", 1)[-1], py_tag, arch), default=None)
    if best and wheel_score(best["url"].rsplit("/", 1)[-1], py_tag, arch):
        return best
    return None


def off_target(marker: str | None) -> bool:
    # shortcut: only sys_platform markers are evaluated (target is Linux); extend if other markers matter.
    if not marker:
        return False
    return any(v != "linux" for v in re.findall(r"sys_platform\s*==\s*'(\w+)'", marker)) or bool(
        re.search(r"sys_platform\s*!=\s*'linux'", marker)
    )


def read_licenses(site_packages: Path | None) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    if not site_packages or not site_packages.is_dir():
        return out
    for meta in site_packages.glob("*.dist-info/METADATA"):
        msg = Parser().parsestr(meta.read_text(encoding="utf-8", errors="replace"), headersonly=True)
        classifiers = [c.split("::")[-1].strip() for c in msg.get_all("Classifier", []) if c.startswith("License ::")]
        raw = (msg.get("License") or "").strip().splitlines()
        first = raw[0].strip() if raw and len(raw[0]) <= 80 else ""
        lic = (
            msg.get("License-Expression")
            or " / ".join(classifiers)
            or (first + (" (full text in METADATA License field)" if first and len(raw) > 1 else ""))
        )
        if lic and msg.get("Name") and msg.get("Version"):
            out[(norm(msg["Name"]), msg["Version"])] = lic.strip()
    return out


def wheel_entries(lock_path: Path, site_packages: Path | None, cfg: dict) -> list[dict]:
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    pkgs = lock.get("package", [])
    by_name: dict[str, list[dict]] = {}
    for p in pkgs:
        by_name.setdefault(norm(p["name"]), []).append(p)
    root = next(p for p in pkgs if "editable" in p.get("source", {}) or "virtual" in p.get("source", {}))

    def walk(dep: dict) -> set[tuple[str, str]]:
        reached: set[tuple[str, str]] = set()
        done_extras: set[tuple[str, str, str]] = set()
        stack = [dep]
        while stack:
            d = stack.pop()
            if off_target(d.get("marker")):
                continue
            for p in by_name.get(norm(d["name"]), []):
                if "version" in d and d["version"] != p["version"]:
                    continue
                key = (norm(p["name"]), p["version"])
                if key not in reached:
                    reached.add(key)
                    stack += p.get("dependencies", [])
                for extra in d.get("extra", []):
                    if (*key, extra) not in done_extras:
                        done_extras.add((*key, extra))
                        stack += p.get("optional-dependencies", {}).get(extra, [])
        return reached

    roots = [(d, RUNTIME) for d in root.get("dependencies", [])]
    roots += [(d, f"optional extra: {x}") for x, ds in root.get("optional-dependencies", {}).items() for d in ds]
    roots += [(d, DEV) for ds in root.get("dev-dependencies", {}).values() for d in ds]
    direct = {norm(d["name"]) for d, _ in roots}
    scopes: dict[tuple[str, str], set[str]] = {}
    pulled_by: dict[tuple[str, str], set[str]] = {}
    for d, scope in roots:
        for key in walk(d):
            scopes.setdefault(key, set()).add(scope)
            pulled_by.setdefault(key, set()).add(norm(d["name"]))

    licenses = read_licenses(site_packages)
    place, tgt, modules = cfg["placement"], cfg["target"], cfg.get("modules", {})
    py_tag = tgt["python_tag"]
    arch, alt_arch = tgt["platform"].split("_", 1)[1], tgt["also_check"].split("_", 1)[1]
    entries = []
    for p in pkgs:
        if p is root:
            continue
        name, version = norm(p["name"]), p["version"]
        s = scopes.get((name, version), set())
        if RUNTIME in s:
            scope, placement = RUNTIME, place["wheels"]
        elif any(x.startswith("optional extra") for x in s):
            scope = ", ".join(sorted(x for x in s if x.startswith("optional extra")))
            placement = place["wheels_optional"]
        elif DEV in s:
            scope, placement = DEV, place["wheels_dev"]
        else:
            scope, placement = OFF_TARGET, "not supplied"
        module = modules.get(name) or ("dev" if scope == DEV else scope if scope.startswith("optional") else "core")
        wheel = pick_wheel(p.get("wheels", []), py_tag, arch)
        alt = pick_wheel(p.get("wheels", []), py_tag, alt_arch)
        artifact = wheel or p.get("sdist") or {}
        filename = artifact.get("url", "").rsplit("/", 1)[-1]
        if wheel:
            target = f"{tgt['platform']} {py_tag}: {filename}"
        elif p.get("sdist"):
            target = f"sdist only (needs build toolchain): {filename}"
        else:
            target = "no artifact in lock"
        entry = {
            "ecosystem": "python",
            "name": name,
            "version": version,
            "module": module,
            "scope": scope,
            "origin": "direct" if name in direct else "transitive",
            "pulled_in_by": sorted(pulled_by.get((name, version), set()) - {name}),
            "license": licenses.get((name, version), UNKNOWN_LICENSE),
            "hash": artifact.get("hash", ""),
            "target": target,
            f"{tgt['also_check']}_wheel": bool(alt),
            "size": artifact.get("size"),
            "placement": placement + filename if placement != "not supplied" else placement,
        }
        if scope != OFF_TARGET:
            entry["missing"] = [
                r
                for r, bad in (
                    (f"no {tgt['platform']} {py_tag} wheel", not wheel),
                    ("no sha256 in lock", not entry["hash"]),
                    ("no size in lock", entry["size"] is None),
                    ("license not found in local metadata", entry["license"] == UNKNOWN_LICENSE),
                )
                if bad
            ]
        entries.append(entry)
    return entries


# --- npm --------------------------------------------------------------------------------------

def npm_entries(lock_path: Path, cfg: dict) -> list[dict]:
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    packages = lock.get("packages", {})
    root = packages.get("", {})
    direct = {*root.get("dependencies", {}), *root.get("devDependencies", {}), *root.get("optionalDependencies", {})}
    entries = []
    for key, p in packages.items():
        if not key:
            continue
        name = p.get("name") or key.rsplit("node_modules/", 1)[-1]
        os_, cpu, libc = p.get("os", []), p.get("cpu", []), p.get("libc", [])
        # The frontend build stage is node:24-slim (Debian, glibc): musl-only packages are never installed.
        on_target = (not os_ or "linux" in os_) and (not cpu or "x64" in cpu) and (not libc or "glibc" in libc)
        tarball = f"{name.lstrip('@').replace('/', '-')}-{p.get('version', '')}.tgz"
        license_ = p.get("license") or UNKNOWN_LICENSE
        entry = {
            "ecosystem": "npm",
            "name": name,
            "version": p.get("version", ""),
            "module": "frontend (build stage, not in runtime image)",
            "scope": ("dev — build only" if p.get("dev") else "build") if on_target else OFF_TARGET,
            "origin": "direct" if key == f"node_modules/{name}" and name in direct else "transitive",
            "pulled_in_by": [],
            "license": license_,
            "hash": p.get("integrity", ""),
            "target": f"os={','.join(os_) or 'any'} cpu={','.join(cpu) or 'any'}"
                      + (f" libc={','.join(libc)}" if libc else ""),
            "size": None,  # not recorded in package-lock; operator records tarball size at supply
            "placement": cfg["placement"]["npm"] + tarball if on_target else "not supplied",
        }
        if on_target:
            entry["missing"] = [
                r
                for r, bad in (("no integrity hash in lock", not entry["hash"]), ("license unknown", license_ == UNKNOWN_LICENSE))
                if bad
            ]
        entries.append(entry)
    return entries


# --- artifacts and output ---------------------------------------------------------------------

def other_artifacts(cfg: dict, root: Path) -> list[dict]:
    out = []
    for a in cfg.get("artifact", []):
        if a.get("skip_if_exists") and (root / a["skip_if_exists"]).exists():
            continue
        a = {k: v for k, v in a.items() if k != "skip_if_exists"}
        a["missing"] = [
            r
            for r, bad in (
                (f"status: {a.get('status')}", a.get("status") != "verified"),
                ("no sha256/digest recorded", not a.get("sha256")),
                ("no size recorded", not a.get("size")),
                ("license not recorded", not a.get("license")),
            )
            if bad
        ]
        out.append(a)
    return out


def build(root: Path) -> dict:
    cfg_path = root / "deploy/inventory/artifacts.toml"
    cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    uv_lock, npm_lock = root / "backend/uv.lock", root / "frontend/package-lock.json"
    site = next(iter(sorted((root / "backend/.venv/lib").glob("python*/site-packages"))), None)
    entries = wheel_entries(uv_lock, site, cfg)
    if npm_lock.exists():
        entries += npm_entries(npm_lock, cfg)
    artifacts = other_artifacts(cfg, root)
    supplied = [e for e in entries if e["scope"] != OFF_TARGET]
    return {
        "sources": {
            "backend/uv.lock": sha256_file(uv_lock),
            "frontend/package-lock.json": sha256_file(npm_lock),
            "deploy/inventory/artifacts.toml": sha256_file(cfg_path),
            "license_metadata": str(site.relative_to(root)) if site else None,
        },
        "target": cfg["target"],
        "counts": {
            "entries": len(entries),
            "supplied": len(supplied),
            "direct": sum(e["origin"] == "direct" for e in entries),
            "transitive": sum(e["origin"] == "transitive" for e in entries),
            "runtime": sum(e["scope"] in (RUNTIME, "build") for e in entries),
            "optional_extra": sum(e["scope"].startswith("optional") for e in entries),
            "dev": sum(e["scope"].startswith("dev") for e in entries),
            "off_target": len(entries) - len(supplied),
            "missing_or_unverified": sum(bool(e["missing"]) for e in supplied + artifacts),
        },
        "runtime_wheel_bytes": sum(e["size"] or 0 for e in entries if e["scope"] == RUNTIME),
        "entries": entries,
        "artifacts": artifacts,
    }


def cell(v: object) -> str:
    return "" if v is None else str(v).replace("|", "\\|")


def render_md(inv: dict) -> str:
    c, t = inv["counts"], inv["target"]
    alt_key = f"{t['also_check']}_wheel"
    lines = [
        "# ARGUS requirements inventory",
        "",
        "Generated by `python deploy/inventory/generate_inventory.py`. Do not edit by hand; edit",
        "`deploy/inventory/artifacts.toml` or the lockfiles (lead-owned) and regenerate.",
        "Placement roots and verification steps: `docs/ops/supply_directory_map.md`.",
        "",
        "Sources (sha256): " + "; ".join(f"`{k}` {v or 'absent'}" for k, v in inv["sources"].items()),
        "",
        f"Target: {t['platform']} {t['python_tag']} (glibc manylinux); {t['also_check']} availability noted.",
        "",
        (f"Counts: {c['entries']} package entries ({c['supplied']} to supply, {c['off_target']} not needed on target); "
        f"{c['direct']} direct, {c['transitive']} transitive; {c['runtime']} runtime, "
        f"{c['optional_extra']} optional extra, {c['dev']} dev; "
        f"{c['missing_or_unverified']} missing or unverified (packages + other artifacts)."),
        f"Runtime wheel bytes for target: {inv['runtime_wheel_bytes']}.",
        "",
    ]
    header = "| Name | Version | Module | Scope | Origin | License | SHA-256 | Target | Size (bytes) | Placement |"
    sep = "|---|---|---|---|---|---|---|---|---|---|"
    for eco, title in (("python", "Python wheels (backend/uv.lock)"), ("npm", "npm packages (frontend/package-lock.json)")):
        rows = [e for e in inv["entries"] if e["ecosystem"] == eco and e["scope"] != OFF_TARGET]
        lines += [f"## {title}", ""]
        if not rows:
            lines += ["No lockfile yet (frontend arrives with task 02A). See the npm entry under other artifacts.", ""]
            continue
        lines += [header, sep]
        for e in rows:
            origin = e["origin"] + (f" (via {', '.join(e['pulled_in_by'])})" if e["pulled_in_by"] else "")
            target = e["target"] + (f"; {t['also_check']}: {'yes' if e[alt_key] else 'NO'}" if alt_key in e else "")
            lines.append(
                "| " + " | ".join(cell(v) for v in (
                    e["name"], e["version"], e["module"], e["scope"], origin, e["license"],
                    e["hash"], target, e["size"] if e["size"] is not None else "not in lock", e["placement"],
                )) + " |"
            )
        lines.append("")
    lines += [
        "## Other supplied artifacts",
        "",
        "| Kind | Name | Module | License | SHA-256 / digest | Target | Size | Placement | Status |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for a in inv["artifacts"]:
        lines.append("| " + " | ".join(cell(a.get(k) or "—") for k in (
            "kind", "name", "module", "license", "sha256", "target", "size", "placement", "status")) + " |")
    lines += ["", "## Missing or unverified artifacts", ""]
    missing = [(f"{e['ecosystem']} {e['name']} {e['version']}", e["missing"])
               for e in inv["entries"] if e.get("missing")]
    missing += [(f"{a['kind']}: {a['name']}", a["missing"]) for a in inv["artifacts"] if a["missing"]]
    lines += [f"- {what}: {'; '.join(why)}" for what, why in missing] or ["None."]
    off = [e for e in inv["entries"] if e["scope"] == OFF_TARGET]
    if off:
        lines += ["", "## Locked but not needed on the linux target", ""]
        lines += [f"- {e['ecosystem']} {e['name']} {e['version']} (platform marker excludes the linux x86_64 glibc target)" for e in off]
    no_alt = [e["name"] for e in inv["entries"] if e.get(alt_key) is False and e["scope"] != OFF_TARGET]
    if no_alt:
        lines += ["", f"## No {t['also_check']} wheel (relevant only if the target host is ARM)", ""]
        lines += [f"- {n}" for n in no_alt]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    root = ap.parse_args(argv).root.resolve()
    inv = build(root)
    out = root / "deploy/inventory"
    (out / "inventory.json").write_text(json.dumps(inv, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (out / "REQUIREMENTS_INVENTORY.md").write_text(render_md(inv), encoding="utf-8")
    print(json.dumps(inv["counts"]))
    return inv


if __name__ == "__main__":
    main()
