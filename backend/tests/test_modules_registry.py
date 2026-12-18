import pytest

from argus.contracts import ModuleManifest
from argus.registry import MANIFESTS, ModuleRegistry, ModuleStatus, Probe, package_installed, run_probe
from argus.settings import Settings


def _m(id, kind="optional", provides=(), requires=(), contracts=None, **kw):
    return ModuleManifest(
        id=id, version="0.1.0", kind=kind, package=f"pkg.{id}", provides=frozenset(provides),
        requires=frozenset(requires), contracts=contracts if contracts is not None else {"source_adapter": (1,)},
        ui_routes=kw.get("ui_routes", (f"/{id}",)), analyses=kw.get("analyses", (f"analysis-{id}",)),
    )


CORE = _m("core", kind="mandatory", provides={"cap.core"})


def _resolve(manifests, enabled=(), installed=None):
    installed = {m.id for m in manifests} if installed is None else installed
    settings = Settings(enabled_modules=frozenset(enabled))
    return ModuleRegistry.resolve(manifests, settings, is_installed=lambda m: m.id in installed)


def test_absent_optional_module_is_hidden_with_affected_analyses():
    reg = _resolve([CORE, _m("mod-a", provides={"cap.a"})], enabled={"mod-a"}, installed={"core"})
    st = reg.status("mod-a")
    assert st.status is ModuleStatus.absent and not st.ui_visible
    assert st.ui_routes == ("/mod-a",) and st.analyses == ("analysis-mod-a",)
    assert "cap.a" not in reg.capabilities


def test_installed_but_not_enabled_is_disabled():
    reg = _resolve([CORE, _m("mod-a", provides={"cap.a"})])
    assert reg.status("mod-a").status is ModuleStatus.disabled
    assert reg.status("core").status is ModuleStatus.available and reg.status("core").ui_visible


def test_enabled_installed_module_is_available():
    reg = _resolve([CORE, _m("mod-a", provides={"cap.a"})], enabled={"mod-a"})
    assert reg.status("mod-a").status is ModuleStatus.available
    assert {"cap.a", "cap.core"} <= reg.capabilities


def test_missing_dependency_cascades():
    mods = [CORE, _m("mod-a", provides={"cap.a"}), _m("mod-b", provides={"cap.b"}, requires={"cap.a"}),
            _m("mod-c", requires={"cap.b"})]
    reg = _resolve(mods, enabled={"mod-b", "mod-c"})
    b, c = reg.status("mod-b"), reg.status("mod-c")
    assert b.status is ModuleStatus.dependency_missing and b.missing_capabilities == ("cap.a",)
    assert c.status is ModuleStatus.dependency_missing and c.missing_capabilities == ("cap.b",)


def test_contract_version_negotiation():
    ok = _m("mod-a", contracts={"source_adapter": (1, 99)})
    bad = _m("mod-b", contracts={"source_adapter": (99,)})
    unknown = _m("mod-c", contracts={"no_such_contract": (1,)})
    reg = _resolve([CORE, ok, bad, unknown], enabled={"mod-a", "mod-b", "mod-c"})
    assert reg.status("mod-a").negotiated == {"source_adapter": 1}
    assert reg.status("mod-b").status is ModuleStatus.incompatible
    assert reg.status("mod-c").status is ModuleStatus.incompatible


def test_mandatory_module_cannot_be_absent_silently():
    reg = _resolve([CORE], installed=set())
    assert reg.status("core").status is ModuleStatus.absent


def test_duplicate_manifest_ids_rejected():
    with pytest.raises(ValueError):
        _resolve([CORE, CORE])


def test_unknown_enabled_module_rejected():
    with pytest.raises(ValueError):
        _resolve([CORE], enabled={"nope"})


def test_builtin_manifests_are_consistent():
    ids = [m.id for m in MANIFESTS]
    assert len(ids) == len(set(ids))
    assert [m.id for m in MANIFESTS if m.kind == "mandatory"] == ["core"]
    provided = set().union(*(m.provides for m in MANIFESTS))
    for m in MANIFESTS:
        assert m.requires <= provided, m.id
        assert m.kind == "mandatory" or m.analyses, m.id


def test_builtin_registry_reports_status_from_installed_packages():
    enabled = frozenset(m.id for m in MANIFESTS)
    reg = ModuleRegistry.resolve(MANIFESTS, Settings(enabled_modules=enabled))
    assert reg.status("core").status is ModuleStatus.available
    # Implementations land over time; a manifest without an importable package must report absent.
    for m in MANIFESTS:
        if not package_installed(m):
            assert reg.status(m.id).status is ModuleStatus.absent, m.id


def _probed(result, provides=("cap.a",)):
    m = _m("mod-a", provides=provides).model_copy(update={"probe": "pkg.mod_a:probe"})
    return ModuleRegistry.resolve([CORE, m], Settings(enabled_modules=frozenset({"mod-a"})),
                                  is_installed=lambda m: True, probe=lambda m: Probe(*result) if m.probe else Probe(True))


def test_importable_but_unusable_package_reports_absent_with_probe_reason():
    reg = _probed((False, "driver unavailable: OSError"))
    st = reg.status("mod-a")
    assert st.status is ModuleStatus.absent and not st.ui_visible and st.reason == "driver unavailable: OSError"
    assert "cap.a" not in reg.capabilities


def test_probe_can_withdraw_single_capabilities_and_cascade():
    m_b = _m("mod-b", requires={"cap.a2"})
    m_a = _m("mod-a", provides={"cap.a1", "cap.a2"}).model_copy(update={"probe": "pkg.mod_a:probe"})
    reg = ModuleRegistry.resolve(
        [CORE, m_a, m_b], Settings(enabled_modules=frozenset({"mod-a", "mod-b"})), is_installed=lambda m: True,
        probe=lambda m: Probe(True, "one part degraded", frozenset({"cap.a2"})) if m.probe else Probe(True))
    a = reg.status("mod-a")
    assert a.status is ModuleStatus.available and a.provides == ("cap.a1",) and a.reason == "one part degraded"
    assert reg.status("mod-b").status is ModuleStatus.dependency_missing
    assert "cap.a1" in reg.capabilities and "cap.a2" not in reg.capabilities


def test_run_probe_failures_mean_unusable():
    assert run_probe(_m("mod-a")) == Probe(True)
    gone = _m("mod-a").model_copy(update={"probe": "argus_no_such_module:probe"})
    assert run_probe(gone).ok is False


def test_sql_probe_drops_only_broken_dialects(monkeypatch):
    from argus.adapters.sql import dialects

    monkeypatch.setattr(dialects, "dialect_availability", lambda: {"postgres": None, "mysql": None,
                                                                    "mssql": "mssql driver pyodbc unavailable"})
    sql = next(m for m in MANIFESTS if m.id == "sql")
    p = run_probe(sql)
    assert p.ok and p.unavailable == {"source.sql.mssql"} and "pyodbc" in p.reason
    monkeypatch.setattr(dialects, "dialect_availability", lambda: dict.fromkeys(dialects.DIALECTS, "x"))
    reg = ModuleRegistry.resolve(MANIFESTS, Settings(enabled_modules=frozenset({"sql"})))
    assert reg.status("sql").status is ModuleStatus.absent and "source.sql" not in reg.capabilities
