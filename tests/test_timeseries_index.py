import io

import fsspec
import h5py
import numpy as np
import pandas as pd
import pytest

from analysis import timeseries_index as ti

CHUNK = 4096
KEY = "MD5E-s{size}--abc123.h5"


def test_parse_size():
    assert ti.parse_size("1GiB") == 1 << 30
    assert ti.parse_size("500MB") == 500_000_000
    assert ti.parse_size("4096") == 4096
    with pytest.raises(ValueError):
        ti.parse_size("lots")


def test_key_size_and_chunk_key():
    assert ti.key_size("MD5E-s17298827973--ab.h5") == 17298827973
    assert ti.chunk_key("MD5E-s10--ab.h5", 4096, 2) == "MD5E-s10-S4096-C2--ab.h5"
    with pytest.raises(ValueError):
        ti.key_size("nokey")


def _make_h5() -> bytes:
    buf = io.BytesIO()
    with h5py.File(buf, "w") as f:
        for ses in ("ses-001", "ses-002"):
            for t in ("a", "b"):
                f.create_dataset(f"{ses}/{ses}_task-{t}_run-1_timeseries", data=np.random.rand(30, 50))
        f.create_dataset("flat_task-x_timeseries", data=np.random.rand(7, 3))
    return buf.getvalue()


@pytest.fixture
def remote():
    data = _make_h5()
    assert len(data) > 3 * CHUNK
    key = KEY.format(size=len(data))
    fs = fsspec.filesystem("memory")
    for n in range(1, -(-len(data) // CHUNK) + 1):
        with fs.open(f"/bkt/{ti.chunk_key(key, CHUNK, n)}", "wb") as fh:
            fh.write(data[(n - 1) * CHUNK : n * CHUNK])
    yield fs, key, data
    fs.rm("/bkt", recursive=True)


def test_chunked_read_seek(remote):
    fs, key, data = remote
    f = ti.ChunkedS3File(fs, "/bkt", key, CHUNK)
    f.seek(CHUNK - 10)
    assert f.read(30) == data[CHUNK - 10 : CHUNK + 20]
    assert f.seek(0, io.SEEK_END) == len(data)
    assert f.read(5) == b""
    f.seek(-8, io.SEEK_END)
    assert f.read() == data[-8:]
    f.seek(0)
    assert f.read() == data


def test_list_runs_through_chunks(remote):
    fs, key, data = remote
    with h5py.File(io.BytesIO(data), "r") as f:
        expected = ti.list_runs(f, "sub-01")
    with ti.ChunkedS3File(fs, "/bkt", key, CHUNK) as fobj, h5py.File(fobj, "r") as f:
        assert ti.list_runs(f, "sub-01") == expected
    assert len(expected) == 5


def test_open_with_prefers_plain_key(remote):
    fs, key, data = remote
    with fs.open(f"/bkt/{key}", "wb") as fh:
        fh.write(data)
    assert not isinstance(ti._open_with(fs, key, {"bucket": "/bkt"}), ti.ChunkedS3File)
    with pytest.raises(FileNotFoundError):
        ti._open_with(fs, "MD5E-s5--zzz.h5", {"bucket": "/bkt", "chunk": "4KiB"})


def test_embargoed_logged_not_failed(tmp_path, monkeypatch, capsys):
    h5 = tmp_path / "ood" / "timeseries" / "timeseries" / "voxel_mni" / "sub-01" / "sub-01_timeseries.h5"
    h5.parent.mkdir(parents=True)
    h5.symlink_to("../../.git/annex/objects/MD5E-s5--abc.h5")

    def deny(*a, **k):
        raise PermissionError("Forbidden")

    monkeypatch.setattr(ti, "index_h5", deny)
    out = ti.build_index(tmp_path, ["voxel_mni"], None, pd.DataFrame(columns=ti.COLUMNS), {"ood"})
    assert out.empty
    assert "embargoed (no read access)" in capsys.readouterr().out
    ti.build_index(tmp_path, ["voxel_mni"], None, pd.DataFrame(columns=ti.COLUMNS), set())
    assert "failed" in capsys.readouterr().out
