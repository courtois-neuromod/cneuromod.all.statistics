"""Which runs each timeseries h5 holds.

CNeuroMod timeseries are one `.h5` per subject x atlas, with one dataset per run
(`ses-XXX/ses-XXX_task-..._timeseries`, or flat for session-less datasets). Run
names live in the HDF5 metadata, so they can be listed from the local file when
its content is present, or with ranged reads from the S3 remote (which is
private: credentials come from the AWS_* variables git-annex itself uses) —
without downloading the signals.
"""
from pathlib import Path
import io
import os
import re

import pandas as pd

from analysis.annex import named_remotes, _git

COLUMNS = ["dataset", "subject", "atlas", "key", "session", "run_key", "n_timepoints"]


def h5_files(ts_repo: Path, atlas: str) -> dict[str, Path]:
    """Return {subject: h5 path} for an atlas of a timeseries subdataset (links may be dangling)."""
    out = {}
    for sub_dir in sorted((ts_repo / "timeseries" / atlas).glob("sub-*")):
        files = sorted(sub_dir.glob("*_timeseries.h5"))
        if files:
            out[sub_dir.name] = files[0]
    return out


def annex_key(path: Path) -> str | None:
    """The annex key of a (possibly dangling) annexed symlink, else None."""
    if path.is_symlink():
        return Path(os.readlink(path)).name
    return None


def s3_settings(ts_repo: Path) -> dict | None:
    """Bucket and endpoint of the S3 remote of a timeseries repo, from `remote.log`."""
    names = named_remotes(ts_repo)
    for line in _git(ts_repo, "show", "git-annex:remote.log").splitlines():
        uuid, _, rest = line.partition(" ")
        fields = dict(f.partition("=")[::2] for f in rest.split(" ") if "=" in f)
        if fields.get("type") == "S3" and fields.get("name", "").endswith("timeseries"):
            return {
                "bucket": fields["bucket"],
                "endpoint": f"{fields.get('protocol', 'https')}://{fields['host']}:{fields.get('port', 443)}",
                "chunk": fields.get("chunk"),
            }
    return None


_UNITS = {"b": 1, "kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12,
          "kib": 1 << 10, "mib": 1 << 20, "gib": 1 << 30, "tib": 1 << 40}


def parse_size(spec: str | int) -> int:
    """Bytes of a git-annex size such as `1GiB`, `500MB` or `1048576`."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*", str(spec))
    if not m or (m[2].lower() or "b") not in _UNITS:
        raise ValueError(f"unrecognised size: {spec!r}")
    return int(float(m[1]) * _UNITS[m[2].lower() or "b"])


def key_size(key: str) -> int:
    """Total bytes recorded in the `-s<bytes>` field of an annex key."""
    m = re.search(r"-s(\d+)--", key)
    if not m:
        raise ValueError(f"no size in annex key: {key}")
    return int(m[1])


def chunk_key(key: str, chunk: int, n: int) -> str:
    """Name of the n-th (1-based) chunk object of a chunked annex key."""
    return key.replace("--", f"-S{chunk}-C{n}--", 1)


class ChunkedS3File(io.RawIOBase):
    """Read-only seekable view of an annex key stored as fixed-size chunk objects.

    Chunks are opened lazily, so reading the HDF5 metadata of a multi-GB file only
    touches a few ranges of a few chunks.
    """

    def __init__(self, fs, bucket: str, key: str, chunk: int):
        super().__init__()
        self.fs, self.bucket, self.key, self.chunk = fs, bucket, key, chunk
        self.size = key_size(key)
        self.n_chunks = max(1, -(-self.size // chunk))
        self._pos = 0
        self._open: dict[int, object] = {}

    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self._pos

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self.size}[whence]
        self._pos = max(0, base + offset)
        return self._pos

    def _handle(self, n: int):
        if n not in self._open:
            self._open[n] = self.fs.open(f"{self.bucket}/{chunk_key(self.key, self.chunk, n)}", "rb")
        return self._open[n]

    def read(self, size=-1):
        if size is None or size < 0:
            size = self.size - self._pos
        out = []
        while size > 0 and self._pos < self.size:
            n, off = divmod(self._pos, self.chunk)
            take = min(size, self.chunk - off, self.size - self._pos)
            h = self._handle(n + 1)
            h.seek(off)
            data = h.read(take)
            if not data:
                break
            out.append(data)
            self._pos += len(data)
            size -= len(data)
        return b"".join(out)

    def readinto(self, b):
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)

    def close(self):
        for h in self._open.values():
            h.close()
        self._open.clear()
        super().close()


def _s3_credentials() -> list[tuple[str, str]]:
    """Key pairs to try in order: the standard AWS_* pair, then the embargo-access pair."""
    pairs = []
    for k, s in (("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
                 ("CNEUROMOD_EMBARGO_S3_ACCESS_KEY", "CNEUROMOD_EMBARGO_S3_SECRET_KEY")):
        if os.environ.get(k) and os.environ.get(s):
            pairs.append((os.environ[k], os.environ[s]))
    return pairs


def _fs(key: str, secret: str, endpoint: str):
    import s3fs

    return s3fs.S3FileSystem(
        key=key, secret=secret,
        client_kwargs={"endpoint_url": endpoint},
        config_kwargs={"s3": {"addressing_style": "path"}},
        default_block_size=1 << 20,
    )


def _open_with(fs, key: str, s3: dict):
    """Unchunked objects sit under the plain key; chunked ones under `-S<size>-C<n>` keys."""
    if fs.exists(f"{s3['bucket']}/{key}"):
        return fs.open(f"{s3['bucket']}/{key}", "rb")
    chunk = parse_size(s3.get("chunk") or "1GiB")
    if fs.exists(f"{s3['bucket']}/{chunk_key(key, chunk, 1)}"):
        return ChunkedS3File(fs, s3["bucket"], key, chunk)
    raise FileNotFoundError(f"{key} not in s3://{s3['bucket']}")


def _open_remote(key: str, s3: dict):
    """Open the object of an annex key in the S3 remote as a seekable file (ranged reads only).

    Tries each available credential pair in turn on PermissionError.
    """
    pairs = _s3_credentials()
    if not pairs:
        raise PermissionError("no S3 credentials in the environment")
    for i, (k, sec) in enumerate(pairs):
        try:
            return _open_with(_fs(k, sec, s3["endpoint"]), key, s3)
        except PermissionError:
            if i == len(pairs) - 1:
                raise


def list_runs(f, subject: str) -> list[dict]:
    """Run groups of an open h5: session, run_key and number of timepoints."""
    import h5py

    rows = []

    def add(session: str, name: str, ds) -> None:
        stem = name[: -len("_timeseries")] if name.endswith("_timeseries") else name
        rows.append({
            "session": session,
            "run_key": f"{subject}_{stem}",
            "n_timepoints": int(ds.shape[0]) if ds.shape else None,
        })

    for top, node in f.items():
        if isinstance(node, h5py.Dataset):
            add("", top, node)
        else:
            for name, ds in node.items():
                add(top, name, ds)
    return rows


def index_h5(path: Path, ts_repo: Path, subject: str) -> list[dict] | None:
    """List the runs of one h5 from local content or S3; None when neither is reachable."""
    import h5py

    if path.exists():
        with h5py.File(path, "r") as f:
            return list_runs(f, subject)
    key = annex_key(path)
    s3 = s3_settings(ts_repo)
    if key and s3 and _s3_credentials():
        with _open_remote(key, s3) as fobj, h5py.File(fobj, "r") as f:
            return list_runs(f, subject)
    return None


def build_index(
    cneuromod_all_dir: Path, atlases: list[str], datasets: set[str] | None,
    previous: pd.DataFrame, embargoed: set[str] | None = None,
) -> pd.DataFrame:
    """Refresh the index: files whose annex key is unchanged keep their previous rows."""
    kept = previous.copy()
    new_rows = []
    for ts_repo in sorted(cneuromod_all_dir.glob("*/timeseries")):
        dataset = ts_repo.parent.name
        if datasets is not None and dataset not in datasets:
            continue
        for atlas in atlases:
            for subject, path in h5_files(ts_repo, atlas).items():
                key = annex_key(path) or ""
                same = (kept["dataset"] == dataset) & (kept["subject"] == subject) & (kept["atlas"] == atlas)
                if key and (kept.loc[same, "key"] == key).any():
                    print(f"  {dataset}/{atlas}/{subject}: unchanged")
                    continue
                try:
                    runs = index_h5(path, ts_repo, subject)
                except PermissionError:
                    if dataset in (embargoed or set()):
                        print(f"  {dataset}/{atlas}/{subject}: embargoed (no read access)")
                    else:
                        print(f"  {dataset}/{atlas}/{subject}: failed (PermissionError: access denied)")
                    continue
                except Exception as exc:  # unreachable or unreadable: keep going
                    print(f"  {dataset}/{atlas}/{subject}: failed ({type(exc).__name__}: {exc})")
                    continue
                if runs is None:
                    print(f"  {dataset}/{atlas}/{subject}: content unreachable (no local copy, no S3 credentials)")
                    continue
                kept = kept[~same]
                new_rows += [{"dataset": dataset, "subject": subject, "atlas": atlas, "key": key, **r} for r in runs]
                print(f"  {dataset}/{atlas}/{subject}: {len(runs)} runs")
    out = pd.concat([kept, pd.DataFrame(new_rows, columns=COLUMNS)], ignore_index=True)
    return out.sort_values(["dataset", "atlas", "subject", "session", "run_key"]).reset_index(drop=True)
