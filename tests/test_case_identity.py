import os

import pytest

from hololab.node import case_identity


def test_identity_tracks_same_path_and_directory_content(tmp_path):
    subtree = tmp_path / "tree"
    subtree.mkdir()
    source = subtree / "data"
    source.write_bytes(b"abcd")
    paths = [str(source), str(subtree)]
    baseline = case_identity.observe_paths(paths)
    if baseline is None:
        pytest.skip("temporary directory is outside the trusted local filesystems")
    assert baseline == case_identity.observe_paths(paths)
    original = source.stat()
    source.write_bytes(b"wxyz")
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    current = case_identity.observe_paths(paths)
    assert current is not None
    assert current[paths[0]] != baseline[paths[0]]
    assert current[paths[1]] != baseline[paths[1]]
    (subtree / "linked").symlink_to(source)
    assert case_identity.observe_paths([str(subtree)]) is None


def test_identity_rejects_missing_special_and_oversized_files(tmp_path, monkeypatch):
    original = tmp_path / "sample"
    original.write_bytes(b"1234")
    if case_identity.observe_paths([str(original)]) is None:
        pytest.skip("temporary directory is outside the trusted local filesystems")
    assert case_identity.observe_paths([str(tmp_path / "missing")]) is None
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    assert case_identity.observe_paths([str(fifo)]) is None
    monkeypatch.setattr(case_identity, "MAX_BYTES", 3)
    assert case_identity.observe_paths([str(original)]) is None
