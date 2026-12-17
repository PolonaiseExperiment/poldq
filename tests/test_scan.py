import os
import time
from datetime import timezone

import pytest

from poldq import scan
from poldq.config import Archive, ConfigError

OLD = time.time() - 3600  # one hour ago: not "recent"


def touch(path, size=10, mtime=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def archive(tmp_path):
    root = tmp_path / "archive"
    touch(root / "Run01_2026_April" / "TDMS_20260401_100000.tdms", size=11)
    touch(root / "Run01_2026_April" / "TDMS_20260401_100000.tdms_index")
    touch(root / "Run01_2026_April" / "sub" / "deep" / "TDMS_20260402_000000.tdms")
    touch(root / "Run01_2026_April" / "notes.txt")
    touch(root / "Run02_2026_May" / "TDMS_20260501_000000.tdms")
    touch(root / "Run00_2020_August" / "TDMS_20200801_000000.tdms")
    touch(root / "loose.tdms")  # loose file in the archive root
    return root


def paths(candidates):
    return [c.path for c in candidates]


def test_finds_tdms_files_in_run_folders_only(archive):
    found = scan.scan(Archive(root=str(archive)))
    assert paths(found) == [
        "Run00_2020_August/TDMS_20200801_000000.tdms",
        "Run01_2026_April/TDMS_20260401_100000.tdms",
        "Run01_2026_April/sub/deep/TDMS_20260402_000000.tdms",
        "Run02_2026_May/TDMS_20260501_000000.tdms",
    ]


def test_candidate_fields(archive):
    c = scan.scan(Archive(root=str(archive)))[1]
    assert c.run == "Run01_2026_April"
    assert c.size_bytes == 11
    assert c.mtime.tzinfo is timezone.utc
    assert abs(c.mtime.timestamp() - OLD) < 1e-3
    assert "\\" not in c.path


def test_runs_filter(archive):
    found = scan.scan(Archive(root=str(archive), runs=("Run02_2026_May",)))
    assert paths(found) == ["Run02_2026_May/TDMS_20260501_000000.tdms"]


def test_a_name_in_runs_that_can_never_match_is_reported_once(archive, tmp_path, caplog):
    ignore = tmp_path / "archive_ignore.txt"
    ignore.write_text("Run00_2020_August\n")
    cfg = Archive(root=str(archive), ignore_file=str(ignore),
                  runs=("Run02_2026_May", "Run02_2026_Mai", "Run00_2020_August"))
    with caplog.at_level("WARNING", logger="poldq.scan"):
        first = scan.scan(cfg)
        scan.scan(cfg)                                   # the second scan says nothing new
    assert paths(first) == ["Run02_2026_May/TDMS_20260501_000000.tdms"]
    assert [r.getMessage() for r in caplog.records] == [
        "archive.runs: Run02_2026_Mai is not a folder in archive.root",
        "archive.runs: Run00_2020_August is also named in archive.ignore_file, so it is skipped",
    ]


@pytest.mark.parametrize("turn", ["first", "second"])
def test_what_one_test_was_warned_about_is_said_again_in_the_next(archive, caplog, turn):
    # "Once" is once per process, kept in scan._warned. conftest.py gives
    # every test an empty set; without that the second turn hears nothing.
    with caplog.at_level("WARNING", logger="poldq.scan"):
        scan.scan(Archive(root=str(archive), runs=("Run02_2026_Mai",)))
    assert [r.getMessage() for r in caplog.records] == [
        "archive.runs: Run02_2026_Mai is not a folder in archive.root"]


def test_ignore_file_in_upstream_format(archive, tmp_path):
    ignore = tmp_path / "archive_ignore.txt"
    ignore.write_text("# comment\n\nRun00_2020_August\n  Run02_2026_May  \n")
    found = scan.scan(Archive(root=str(archive), ignore_file=str(ignore)))
    assert {c.run for c in found} == {"Run01_2026_April"}
    # the ignore file also wins over an explicit `runs` entry
    found = scan.scan(Archive(root=str(archive), ignore_file=str(ignore),
                              runs=("Run00_2020_August", "Run01_2026_April")))
    assert {c.run for c in found} == {"Run01_2026_April"}


def test_the_real_upstream_ignore_file_is_understood(pipeline_repo):
    names = scan.read_ignore_file(os.path.join(pipeline_repo, "archive_ignore.txt"))
    assert names
    assert all(name == name.strip() and not name.startswith("#") and "/" not in name for name in names)
    assert any(" " in name for name in names)                   # spaces inside a name are kept


def test_missing_ignore_file_is_a_config_error(archive, tmp_path):
    with pytest.raises(ConfigError, match="ignore_file"):
        scan.scan(Archive(root=str(archive), ignore_file=str(tmp_path / "absent.txt")))


def test_patterns(archive):
    found = scan.scan(Archive(root=str(archive), patterns=("*.tdms",)))
    assert "Run01_2026_April/sub/deep/TDMS_20260402_000000.tdms" not in paths(found)
    found = scan.scan(Archive(root=str(archive), patterns=("*.txt", "sub/**/*.tdms")))
    assert paths(found) == ["Run01_2026_April/notes.txt",
                            "Run01_2026_April/sub/deep/TDMS_20260402_000000.tdms"]
    # overlapping patterns do not list a file twice
    found = scan.scan(Archive(root=str(archive), patterns=("**/*.tdms", "*.tdms")))
    assert len(paths(found)) == len(set(paths(found))) == 4


def test_recent_files_are_skipped(archive):
    fresh = touch(archive / "Run02_2026_May" / "TDMS_now.tdms", mtime=time.time())
    assert "Run02_2026_May/TDMS_now.tdms" not in paths(scan.scan(Archive(root=str(archive))))
    assert "Run02_2026_May/TDMS_now.tdms" in paths(
        scan.scan(Archive(root=str(archive), skip_recent_minutes=0)))
    # `now` moves the clock: 20 minutes later the file is old enough
    later = fresh.stat().st_mtime + 20 * 60
    assert "Run02_2026_May/TDMS_now.tdms" in paths(scan.scan(Archive(root=str(archive)), now=later))


def test_missing_root_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError, match="archive.root"):
        scan.scan(Archive(root=str(tmp_path / "not-mounted")))


def test_root_without_any_folder_is_a_config_error(tmp_path):
    # What an unmounted share looks like: the mount point is there and empty.
    # It must not pass for an archive in which nothing happened.
    root = tmp_path / "mount-point"
    root.mkdir()
    with pytest.raises(ConfigError, match="contains no folder.*mounted"):
        scan.scan(Archive(root=str(root)))
    touch(root / "loose.tdms")                     # loose files do not make it an archive
    with pytest.raises(ConfigError, match="contains no folder"):
        scan.scan(Archive(root=str(root)))
    (root / "Run1").mkdir()                        # an empty run folder does: nothing to do
    assert scan.scan(Archive(root=str(root))) == []


def test_scan_works_on_a_read_only_archive_and_changes_nothing(archive):
    from conftest import snapshot

    dirs = [archive, *[p for p in archive.rglob("*") if p.is_dir()]]
    before = snapshot(archive)
    for d in dirs:
        d.chmod(0o555)
    try:
        assert len(scan.scan(Archive(root=str(archive)))) == 4
    finally:
        for d in dirs:
            d.chmod(0o755)
    assert snapshot(archive) == before


def test_unchanged(archive):
    c = scan.scan(Archive(root=str(archive)))[0]
    assert scan.unchanged(archive, c)
    touch(archive / c.path, size=99)
    assert not scan.unchanged(archive, c)
    (archive / c.path).unlink()
    assert not scan.unchanged(archive, c)


def test_single_file_inside_and_outside_the_archive(archive, tmp_path):
    inside = archive / "Run01_2026_April" / "sub" / "deep" / "TDMS_20260402_000000.tdms"
    c, root = scan.single_file(inside, str(archive))
    assert root == archive.resolve()
    assert (c.path, c.run) == ("Run01_2026_April/sub/deep/TDMS_20260402_000000.tdms", "Run01_2026_April")

    outside = touch(tmp_path / "elsewhere" / "RunX" / "a.tdms")
    c, root = scan.single_file(outside, str(archive))
    assert root == (tmp_path / "elsewhere").resolve()
    assert (c.path, c.run) == ("RunX/a.tdms", "RunX")
    assert scan.unchanged(root, c)

    # a loose file in the archive root has no run folder inside the archive
    c, root = scan.single_file(archive / "loose.tdms", str(archive))
    assert (root / c.path).resolve() == (archive / "loose.tdms").resolve()


def test_a_name_that_is_not_utf8_is_skipped_with_one_warning(archive, caplog):
    odd = os.fsencode(archive / "Run02_2026_May") + b"/TDMS_\xfc.tdms"
    try:
        with open(odd, "wb"):
            pass
    except OSError:
        pytest.skip("this file system takes only UTF-8 names")
    os.utime(odd, (OLD, OLD))
    for _ in range(2):
        found = scan.scan(Archive(root=str(archive)))
    assert len(found) == 4 and all(c.path.encode() for c in found)
    (record,) = caplog.records
    assert "is skipped: its name is not valid UTF-8" in record.getMessage()
    record.getMessage().encode()                         # the warning itself can be logged


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read every folder")
def test_a_run_folder_that_cannot_be_read_is_named(archive, caplog):
    closed = archive / "Run02_2026_May"
    closed.chmod(0)
    try:
        for _ in range(2):
            found = scan.scan(Archive(root=str(archive)))
    finally:
        closed.chmod(0o755)
    assert {c.run for c in found} == {"Run01_2026_April", "Run00_2020_August"}
    (record,) = caplog.records
    assert record.getMessage().startswith("run folder Run02_2026_May cannot be read: ")


def test_a_file_from_the_future_waits_and_is_named(archive, caplog):
    late = touch(archive / "Run02_2026_May" / "TDMS_20260502_000000.tdms", mtime=time.time() + 86400)
    assert len(scan.scan(Archive(root=str(archive)))) == 4
    assert f"{late.name} waits until its modification time" in caplog.text
