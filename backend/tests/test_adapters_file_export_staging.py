"""03A staging, bounds and field preview. Structural fixtures only (opaque tokens, a few inline rows)."""

import hashlib
import os
import stat

import pytest
from pydantic import ValidationError

from argus.adapters.file_export import (
    FieldMapping,
    FileFormat,
    FileRejected,
    ImportBounds,
    preview_fields,
    stage_file,
)
from argus.settings import Settings

# Test-only bounds; production bounds are site configuration (P-007).
BOUNDS = ImportBounds(
    max_file_bytes=10_000,
    max_rows=100,
    max_record_bytes=200,
    max_field_chars=50,
    max_fields=10,
    max_page_size=2,
)
CSV = FileFormat(kind="csv", encoding="utf-8", delimiter=",", quotechar='"')
JSONL = FileFormat(kind="jsonl", encoding="utf-8")


def _original(tmp_path, text, name="export.csv"):
    d = tmp_path / "orig"
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_text(text, encoding="utf-8")
    p.chmod(0o444)
    return p


def _stage(tmp_path, original, bounds=BOUNDS, run_id="run-1"):
    return stage_file(
        original,
        settings=Settings(scratch_dir=tmp_path / "scratch"),
        run_id=run_id,
        source_id="src-1",
        bounds=bounds,
    )


def test_stage_copies_into_run_scratch_and_verifies_hash(tmp_path):
    original = _original(tmp_path, "ts,subj\n2026-01-01T00:00:00Z,subj-a\n")
    staged = _stage(tmp_path, original)
    assert staged.path.is_relative_to(tmp_path / "scratch" / "run-1")
    assert staged.path != original
    assert staged.sha256 == hashlib.sha256(original.read_bytes()).hexdigest()
    assert hashlib.sha256(staged.path.read_bytes()).hexdigest() == staged.sha256
    assert staged.size == original.stat().st_size


def test_cleanup_removes_staged_copy_and_preserves_original(tmp_path):
    original = _original(tmp_path, "ts,subj\n2026-01-01T00:00:00Z,subj-a\n")
    before = (
        hashlib.sha256(original.read_bytes()).hexdigest(),
        stat.S_IMODE(original.stat().st_mode),
        original.stat().st_mtime_ns,
    )
    staged = _stage(tmp_path, original)
    (staged.scratch / "extra.tmp").write_text("x", encoding="utf-8")
    staged.cleanup()
    assert not staged.scratch.exists()
    assert original.exists()
    after = (
        hashlib.sha256(original.read_bytes()).hexdigest(),
        stat.S_IMODE(original.stat().st_mode),
        original.stat().st_mtime_ns,
    )
    assert after == before
    staged.cleanup()  # idempotent


def test_stage_refuses_oversize_file_and_leaves_no_copy(tmp_path):
    original = _original(tmp_path, "ts,subj\n" + "x" * 100 + "\n")
    small = BOUNDS.model_copy(update={"max_file_bytes": 50})
    with pytest.raises(FileRejected) as e:
        _stage(tmp_path, original, bounds=small)
    assert e.value.reason == "file_too_large"
    assert not any((tmp_path / "scratch").rglob("export.csv"))


def test_stage_checks_scratch_quota_during_the_copy(tmp_path):
    original = tmp_path / "big.csv"
    original.write_bytes(b"x" * (5 << 20))
    big = BOUNDS.model_copy(update={"max_file_bytes": 10 << 20})
    seen = []

    class Over(Exception):
        pass

    def quota_check():
        used = sum(p.stat().st_size for p in (tmp_path / "scratch").rglob("*") if p.is_file())
        seen.append(used)
        if used > (2 << 20):
            raise Over

    with pytest.raises(Over):
        stage_file(original, settings=Settings(scratch_dir=tmp_path / "scratch"), run_id="run-1",
                   source_id="src-1", bounds=big, quota_check=quota_check)
    assert seen and max(seen) <= (3 << 20)  # stopped within a chunk of the quota, not after the whole copy
    assert not any((tmp_path / "scratch").rglob("big.csv"))


def test_stage_refuses_missing_or_non_regular_file(tmp_path):
    with pytest.raises(FileRejected):
        _stage(tmp_path, tmp_path / "absent.csv")
    with pytest.raises(FileRejected):
        _stage(tmp_path, tmp_path)


@pytest.mark.parametrize("run_id", ["../x", "a/b", ".", ""])
def test_stage_rejects_path_like_run_ids(tmp_path, run_id):
    original = _original(tmp_path, "ts,subj\n")
    with pytest.raises(ValueError):
        _stage(tmp_path, original, run_id=run_id)


def test_bounds_have_no_defaults():
    with pytest.raises(ValidationError):
        ImportBounds()


@pytest.mark.parametrize(
    "kw",
    [
        {"kind": "csv", "encoding": "utf-8"},  # csv needs explicit delimiter and quote
        {"kind": "csv", "encoding": "utf-8", "delimiter": ",,", "quotechar": '"'},
        {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": ","},
        {"kind": "jsonl", "encoding": "utf-16"},  # not ASCII compatible
        {"kind": "jsonl", "encoding": "no-such-codec"},
        {"kind": "jsonl", "encoding": "utf-8", "delimiter": ","},
    ],
)
def test_format_must_be_explicit_and_supported(kw):
    with pytest.raises(ValidationError):
        FileFormat(**kw)


MAP = {
    "id": "map-1",
    "version": "1",
    "approved": True,
    "approved_by": "reviewer-1",
    "timestamp_field": "ts",
    "subject_field": "subj",
    "timestamp_formats": ("iso8601",),
    "precision": "second",
}


@pytest.mark.parametrize(
    "kw",
    [
        {},  # neither timezone nor offset declaration
        {"timezone": "UTC", "timestamps_carry_offset": True},  # both
        {"timezone": "Not/AZone"},
        {"timezone": "UTC", "approved_by": None},  # approval needs an approver reference
        {"timezone": "UTC", "fields": {"nonsense": "col"}},
    ],
)
def test_mapping_validation(kw):
    with pytest.raises(ValidationError):
        FieldMapping(**(MAP | kw))


def test_mapping_version_label():
    m = FieldMapping(**MAP, timezone="UTC")
    assert m.mapping_version == "map-1:1"


def test_preview_lists_fields_types_and_truncated_examples(tmp_path):
    original = _original(
        tmp_path,
        "ts,subj,res,n\n"
        "2026-01-01T00:00:00Z,subj-a,res-1,1\n"
        "2026-01-01T01:00:00Z,subj-a,res-1234567890,2\n"
        "2026-01-01T02:00:00Z,subj-b,,x\n",
    )
    staged = _stage(tmp_path, original)
    pv = preview_fields(staged, CSV, BOUNDS, sample_rows=10, examples=2, max_value_chars=6)
    assert pv.transient is True
    assert [f.name for f in pv.fields] == ["ts", "subj", "res", "n"]
    by = {f.name: f for f in pv.fields}
    assert by["ts"].kinds == ("timestamp",)
    assert by["n"].kinds == ("integer", "string")
    assert by["res"].examples == ("res-1", "res-12")  # second value cut to 6 chars
    assert by["res"].examples_truncated is True
    assert by["res"].empty == 1
    assert by["subj"].examples == ("subj-a", "subj-b")
    assert pv.rows_sampled == 3


def test_preview_respects_sample_size_for_jsonl(tmp_path):
    lines = "".join(f'{{"ts": "2026-01-01T00:00:0{i}Z", "k{i}": {i}}}\n' for i in range(5))
    staged = _stage(tmp_path, _original(tmp_path, lines, "export.jsonl"))
    pv = preview_fields(staged, JSONL, BOUNDS, sample_rows=2, examples=3, max_value_chars=20)
    assert pv.rows_sampled == 2
    assert [f.name for f in pv.fields] == ["ts", "k0", "k1"]
    assert {f.name: f.kinds for f in pv.fields}["k1"] == ("integer",)


def test_staged_copy_is_not_world_readable(tmp_path):
    staged = _stage(tmp_path, _original(tmp_path, "ts,subj\n"))
    assert stat.S_IMODE(os.stat(staged.path).st_mode) & 0o077 == 0


# --- TOCTOU: open once, no symlink, regular file, inside import_dir (security review) ---------------------------


def test_open_regular_refuses_symlink_fifo_and_outside_root(tmp_path):
    from argus.adapters.file_export import open_regular

    root, outside = tmp_path / "imports", tmp_path / "elsewhere"
    root.mkdir()
    outside.mkdir()
    target = outside / "secret.csv"
    target.write_text("ts,subj\n", encoding="utf-8")
    (root / "link.csv").symlink_to(target)
    with pytest.raises(FileRejected) as e:
        open_regular(root / "link.csv", root)
    assert e.value.reason == "not_a_regular_file"
    (root / "sub").symlink_to(outside, target_is_directory=True)  # a swapped directory on the path
    with pytest.raises(FileRejected) as e:
        open_regular(root / "sub" / "secret.csv", root)
    assert e.value.reason == "path_outside_import_dir"
    os.mkfifo(root / "pipe.csv")
    with pytest.raises(FileRejected) as e:
        open_regular(root / "pipe.csv", root)  # never blocks on a FIFO
    assert e.value.reason == "not_a_regular_file"
    inside = root / "ok.csv"
    inside.write_text("ts,subj\n", encoding="utf-8")
    fd = open_regular(inside, root)
    os.close(fd)


def test_stage_reads_the_file_it_opened_even_if_the_path_is_swapped(tmp_path, monkeypatch):
    """The copy comes from the descriptor opened once: replacing the path after the open is never read."""
    from argus.adapters.file_export import staging

    root = tmp_path / "imports"
    root.mkdir()
    original = root / "export.csv"
    original.write_text("ts,subj\n2026-01-01T00:00:00Z,subj-a\n", encoding="utf-8")
    real_open = staging.open_regular

    def open_then_swap(path, within=None):
        fd = real_open(path, within)
        if path != original:
            return fd
        swapped = root / "swap.tmp"
        swapped.write_text("ts,subj\n2026-01-01T00:00:00Z,subj-OTHER\n", encoding="utf-8")
        os.replace(swapped, path)
        return fd

    monkeypatch.setattr(staging, "open_regular", open_then_swap)
    staged = stage_file(original, settings=Settings(scratch_dir=tmp_path / "scratch", import_dir=root),
                        run_id="run-1", source_id="src-1", bounds=BOUNDS)
    assert b"subj-OTHER" not in staged.path.read_bytes() and b"subj-a" in staged.path.read_bytes()


def test_stage_detects_in_place_change_during_copy(tmp_path):
    original = _original(tmp_path, "ts,subj\n2026-01-01T00:00:00Z,subj-a\n")
    original.chmod(0o644)

    grown = []

    def grow():  # once, after the first chunk was copied
        if not grown:
            grown.append(1)
            with original.open("a", encoding="utf-8") as f:
                f.write("2026-01-02T00:00:00Z,subj-b\n")

    with pytest.raises(FileRejected) as e:
        stage_file(original, settings=Settings(scratch_dir=tmp_path / "scratch"), run_id="run-1",
                   source_id="src-1", bounds=BOUNDS, quota_check=grow)
    assert e.value.reason == "original_changed_during_copy"


def test_stage_refuses_file_outside_import_dir(tmp_path):
    root = tmp_path / "imports"
    root.mkdir()
    original = _original(tmp_path, "ts,subj\n")
    with pytest.raises(FileRejected) as e:
        stage_file(original, settings=Settings(scratch_dir=tmp_path / "scratch", import_dir=root), run_id="run-1",
                   source_id="src-1", bounds=BOUNDS)
    assert e.value.reason == "path_outside_import_dir"
