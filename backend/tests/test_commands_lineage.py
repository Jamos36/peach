"""11A process lineage within scoped launch records: GUID links, bounded (host, pid, start) links, gaps."""

from datetime import UTC, datetime, timedelta

import pytest

from argus.commands import CommandConfig, Incomplete, LaunchRecord, build_lineage, parse_records

T0 = datetime(2026, 1, 5, 9, tzinfo=UTC)
M = timedelta(minutes=1)
CFG = CommandConfig(max_chars=4096, max_tokens=64, max_nesting=2, max_lineage_depth=4,
                    max_parent_age=timedelta(hours=1), long_command_chars=1000, min_base64_chars=40,
                    min_obfuscation_hits=2)


def rec(rid: str, **kw) -> LaunchRecord:
    return LaunchRecord(record_id=rid, command_line=kw.pop("cmd", "tool.exe"), **kw)


def test_guid_chain():
    recs = [rec("res-1", process_guid="g1", parent_guid="g0"), rec("res-2", process_guid="g2", parent_guid="g1"),
            rec("res-3", process_guid="g3", parent_guid="g2")]
    lin = build_lineage(recs, CFG)
    assert lin["res-3"].ancestors == ("res-2", "res-1")
    assert lin["res-3"].links == ("guid", "guid")
    assert lin["res-3"].incomplete == (Incomplete.missing_parent,)  # res-1's parent is out of scope
    assert lin["res-1"].ancestors == () and lin["res-1"].incomplete == (Incomplete.missing_parent,)


def test_no_parent_reference():
    assert build_lineage([rec("res-1")], CFG)["res-1"].incomplete == (Incomplete.no_parent_reference,)


def test_pid_time_link_picks_latest_earlier_instance():
    recs = [rec("res-old", host="dev-1", pid=10, start=T0 - 30 * M),
            rec("res-new", host="dev-1", pid=10, start=T0 - 2 * M),
            rec("res-later", host="dev-1", pid=10, start=T0 + M),  # started after the child: not its parent
            rec("res-other-host", host="dev-2", pid=10, start=T0 - M),
            rec("res-c", host="dev-1", pid=20, ppid=10, start=T0)]
    lin = build_lineage(recs, CFG)["res-c"]
    assert lin.ancestors[0] == "res-new" and lin.links[0] == "pid_time"


def test_pid_time_link_respects_max_parent_age():
    recs = [rec("res-p", host="dev-1", pid=10, start=T0 - timedelta(hours=2)),
            rec("res-c", host="dev-1", pid=20, ppid=10, start=T0)]
    lin = build_lineage(recs, CFG)["res-c"]
    assert lin.ancestors == () and lin.incomplete == (Incomplete.missing_parent,)


def test_ambiguous_parent():
    recs = [rec("res-a", host="dev-1", pid=10, start=T0 - M), rec("res-b", host="dev-1", pid=10, start=T0 - M),
            rec("res-c", host="dev-1", pid=20, ppid=10, start=T0)]
    lin = build_lineage(recs, CFG)["res-c"]
    assert lin.ancestors == () and lin.incomplete == (Incomplete.ambiguous_parent,)


def test_parent_unresolvable_without_host_or_start():
    lin = build_lineage([rec("res-p", pid=10), rec("res-c", pid=20, ppid=10)], CFG)["res-c"]
    assert lin.incomplete == (Incomplete.parent_unresolvable,)


def test_depth_bound():
    recs = [rec(f"res-{i}", process_guid=f"g{i}", parent_guid=f"g{i - 1}") for i in range(8)]
    lin = build_lineage(recs, CFG)["res-7"]
    assert lin.ancestors == ("res-6", "res-5", "res-4", "res-3")
    assert Incomplete.depth_bound in lin.incomplete


def test_parent_name_mismatch_is_marked():
    recs = [rec("res-p", image="C:\\Windows\\explorer.exe", process_guid="g1"),
            rec("res-c", process_guid="g2", parent_guid="g1", parent_image="C:\\Windows\\System32\\cmd.exe")]
    lin = build_lineage(recs, CFG)["res-c"]
    assert lin.ancestors == ("res-p",)
    assert Incomplete.parent_name_mismatch in lin.incomplete


def test_cycle_is_stopped():
    recs = [rec("res-1", process_guid="g1", parent_guid="g2"), rec("res-2", process_guid="g2", parent_guid="g1")]
    lin = build_lineage(recs, CFG)["res-1"]
    assert lin.ancestors == ("res-2",) and Incomplete.cycle in lin.incomplete


def test_duplicate_record_ids_rejected():
    with pytest.raises(ValueError):
        build_lineage([rec("res-1"), rec("res-1")], CFG)


def test_parsed_commands_carry_lineage():
    (p, c), _ = parse_records([rec("res-p", process_guid="g1"), rec("res-c", process_guid="g2", parent_guid="g1")],
                              [], CFG)
    assert c.lineage.ancestors == ("res-p",)
    assert p.lineage.incomplete == (Incomplete.no_parent_reference,)
