"""09A context expansion: anchors (event, candidate window), before/after windows, bounded depth and fan-out with
truncation flags, chains in temporal order. Structural fixtures only."""

from datetime import timedelta

from test_correlation_links import HASH, T0, WINDOW, anchor_on, cfg, ev, frame

from argus.contracts import Interval
from argus.correlation import Anchor, KeyRule, correlate


def run(f, anchor, config=None, window=WINDOW):
    return correlate(f, anchor, window, config or cfg(), {}, salt="run-1")


def chain_ids(r):
    return [[o.obs_id for o in c.observations] for c in r.chains]


def test_expansion_reaches_before_and_after_the_anchor_in_temporal_order():
    f = frame(ev(1, "src-1", -300, "path-a"), ev(2, "src-3", 0, "path-a"), ev(3, "src-1", 200, "path-a"),
              ev(4, "src-2", 250, "path-z"))
    r = run(f, anchor_on(("src-3", "eid-2")))
    assert chain_ids(r) == [["obs-1", "obs-2", "obs-3"]]
    c = r.chains[0]
    assert c.anchored == ("obs-2",) and [(lk.earlier, lk.later) for lk in c.links] == [("obs-1", "obs-2"),
                                                                                         ("obs-2", "obs-3")]
    assert c.span.start == T0 - timedelta(seconds=300) and r.counts.observations == 4  # obs-4 shares no key
    assert not any(r.truncation.model_dump().values())


def test_depth_is_bounded_and_reported():
    f = frame(*(ev(i, "src-1", 100 * i, "path-a") for i in range(1, 6)))
    r = run(f, anchor_on(("src-1", "eid-1")), cfg(max_depth=2))
    assert chain_ids(r) == [["obs-1", "obs-2", "obs-3"]] and r.truncation.depth
    r = run(f, anchor_on(("src-1", "eid-1")), cfg(max_depth=4))
    assert len(r.chains[0].observations) == 5 and not r.truncation.depth


def test_fan_out_is_bounded_strongest_key_first():
    device = KeyRule(name="device", label="device", column="device_ref", strength="shared_resource",
                     case_insensitive=False)
    f = frame(ev(1, "src-1", 0, "hash-0000abcd", device_ref="dev-1"), ev(2, "src-3", 5, None, device_ref="dev-1"),
              ev(3, "src-2", 200, "hash-0000abcd"))
    r = run(f, anchor_on(("src-1", "eid-1")), cfg(keys=(HASH, device), max_fan_out=1, max_depth=1))
    assert r.counts.links == 2 and r.truncation.fan_out
    assert chain_ids(r) == [["obs-1", "obs-3"]]  # the strong hash link wins over the nearer device link
    r = run(f, anchor_on(("src-1", "eid-1")), cfg(keys=(HASH, device), max_fan_out=2, max_depth=1))
    assert chain_ids(r) == [["obs-1", "obs-2", "obs-3"]] and not r.truncation.fan_out


def test_candidate_anchor_seeds_the_subjects_observations_in_its_period():
    f = frame(ev(1, "src-1", 0, "path-a"), ev(2, "src-3", 60, "path-a"), ev(3, "src-1", 30, "path-q", subject="subj-b"))
    anchor = Anchor(kind="candidate", id="cand-1", subject_id="subj-a",
                    period=Interval(start=T0, end=T0 + timedelta(seconds=1)))
    r = run(f, anchor)
    assert chain_ids(r) == [["obs-1", "obs-3"]]  # obs-2 (another subject, no shared key) is not drawn in
    assert r.chains[0].anchored == ("obs-1",)


def test_event_anchor_not_in_window_gives_no_chains():
    f = frame(ev(1, "src-1", 0, "path-a"), ev(2, "src-3", 60, "path-a"))
    r = run(f, anchor_on(("src-1", "eid-9")))
    assert r.chains == () and r.counts.links == 1 and r.counts.links_followed == 0
