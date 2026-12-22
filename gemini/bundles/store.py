"""A bundle in storage, read and written without a copy on local disk:
the API's machine (a cluster's compute node) may have little room, and a
bundle with images can be tens of GB."""

from __future__ import annotations

import io
import os
import threading
from typing import Callable

PART = 64 * 1024 * 1024


class RangeFile(io.RawIOBase):
    """An object in storage as a seekable read-only file (range reads), for
    zipfile: it reads the index at the end, then each member it is asked for."""

    def __init__(self, storage, object_name: str, bucket: str):
        self.storage, self.object_name, self.bucket = storage, object_name, bucket
        self.size = int(storage.client.stat_object(bucket, object_name).size)
        self.pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = 0) -> int:
        base = {0: 0, 1: self.pos, 2: self.size}[whence]
        self.pos = max(0, base + offset)
        return self.pos

    def readinto(self, b) -> int:
        if self.pos >= self.size:
            return 0
        n = min(len(b), self.size - self.pos)
        data = self.storage.download_file_range(self.object_name, self.pos, n, bucket_name=self.bucket)
        b[:len(data)] = data
        self.pos += len(data)
        return len(data)


def open_bundle(storage, object_name: str, bucket: str) -> io.BufferedReader:
    return io.BufferedReader(RangeFile(storage, object_name, bucket), buffer_size=8 * 1024 * 1024)


def write_streaming(storage, object_name: str, bucket: str, write: Callable[[io.RawIOBase], None],
                    content_type: str = "application/zip") -> int:
    """Run ``write(fh)`` (it writes a whole file to ``fh``, never seeking) and
    store what it writes as ``object_name``, in parts, as it comes. Returns
    the size. On failure nothing is left behind."""
    r, w = os.pipe()
    reader = os.fdopen(r, "rb", buffering=PART)
    writer = os.fdopen(w, "wb", buffering=1024 * 1024)
    failed: list[BaseException] = []
    written = [0]

    class Counting(io.RawIOBase):
        def writable(self):
            return True

        def write(self, b):
            n = writer.write(b)
            written[0] += len(b)
            return n

        def flush(self):
            writer.flush()

    def produce():
        try:
            write(Counting())
        except BaseException as e:  # noqa: BLE001 - handed to the caller
            failed.append(e)
        finally:
            try:
                writer.close()
            except OSError:
                pass

    t = threading.Thread(target=produce, name=f"bundle-write {object_name}", daemon=True)
    t.start()
    try:
        storage.client.put_object(bucket, object_name, reader, length=-1, part_size=PART,
                                  content_type=content_type)
    except BaseException:
        # Unblock the writer, then let the error out.
        reader.close()
        t.join(timeout=60)
        raise
    finally:
        t.join()
        if not reader.closed:
            reader.close()
    if failed:
        # The store took what came before the error: remove the stub.
        try:
            storage.client.remove_object(bucket, object_name)
        except Exception:
            pass
        raise failed[0]
    return written[0]
