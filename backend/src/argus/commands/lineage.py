"""Parent -> child chains within the scoped launch records only. A parent is matched by process GUID, or by
(host, parent pid) with the most recent start at or before the child's start and within max_parent_age (pids are
reused). Gaps are marked, never filled."""

from collections import defaultdict
from collections.abc import Sequence

from .model import CommandConfig, Incomplete, LaunchRecord, Lineage


def base_name(path: str | None) -> str | None:
    if not path:
        return None
    name = path.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    return name.removesuffix(".exe") or None


class _Index:
    def __init__(self, records: Sequence[LaunchRecord], cfg: CommandConfig):
        self.cfg = cfg
        self.by_id: dict[str, LaunchRecord] = {}
        self.by_guid: dict[str, list[LaunchRecord]] = defaultdict(list)
        self.by_pid: dict[tuple[str, int], list[LaunchRecord]] = defaultdict(list)
        for r in records:
            if r.record_id in self.by_id:
                raise ValueError(f"duplicate record_id {r.record_id!r}")
            self.by_id[r.record_id] = r
            if r.process_guid:
                self.by_guid[r.process_guid].append(r)
            if r.host is not None and r.pid is not None and r.start is not None:
                self.by_pid[(r.host, r.pid)].append(r)

    def process(self, guid, host, pid, at) -> tuple[LaunchRecord | None, str, Incomplete | None]:
        """The launch record of a process, by GUID or by (host, pid) started at or before `at`."""
        if guid:
            found = self.by_guid.get(guid, [])
            if len(found) > 1:
                return None, "guid", Incomplete.ambiguous_parent
            return (found[0], "guid", None) if found else (None, "guid", Incomplete.missing_parent)
        if pid is None:
            return None, "", Incomplete.no_parent_reference
        if host is None or at is None:
            return None, "", Incomplete.parent_unresolvable
        cands = [r for r in self.by_pid.get((host, pid), ()) if at - self.cfg.max_parent_age <= r.start <= at]
        if not cands:
            return None, "pid_time", Incomplete.missing_parent
        latest = max(r.start for r in cands)
        best = [r for r in cands if r.start == latest]
        return (best[0], "pid_time", None) if len(best) == 1 else (None, "pid_time", Incomplete.ambiguous_parent)

    def lineage(self, r: LaunchRecord) -> Lineage:
        ancestors: list[str] = []
        links: list[str] = []
        reasons: list[Incomplete] = []
        seen, cur = {r.record_id}, r
        while True:
            if len(ancestors) >= self.cfg.max_lineage_depth:
                if cur.parent_guid or cur.ppid is not None:
                    reasons.append(Incomplete.depth_bound)
                break
            parent, link, why = self.process(cur.parent_guid, cur.host, cur.ppid, cur.start)
            if parent is None:
                reasons.append(why)
                break
            if parent.record_id in seen:
                reasons.append(Incomplete.cycle)
                break
            want, got = base_name(cur.parent_image), base_name(parent.image)
            if want and got and want != got and Incomplete.parent_name_mismatch not in reasons:
                reasons.append(Incomplete.parent_name_mismatch)
            ancestors.append(parent.record_id)
            links.append(link)
            seen.add(parent.record_id)
            cur = parent
        return Lineage(ancestors=tuple(ancestors), links=tuple(links), incomplete=tuple(reasons))


def build_lineage(records: Sequence[LaunchRecord], cfg: CommandConfig) -> dict[str, Lineage]:
    """record_id -> lineage for every record. Raises ValueError on duplicate record ids."""
    index = _Index(records, cfg)
    return {r.record_id: index.lineage(r) for r in records}
