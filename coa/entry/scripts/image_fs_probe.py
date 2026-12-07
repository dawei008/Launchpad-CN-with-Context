"""Run INSIDE the entry image by check_image_filesystem.sh: can the process write what it has to write?

Exercises the real code paths with nothing but the file system: the site mirror (directories, files, gzip
siblings, replacing a generation) below ENTRY_SITE_DIR, and the temporary file the TLS loader needs. Prints one
JSON line and exits 0 when everything worked, 1 otherwise. No network, no AWS.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from coa_entry.config import load_config
from coa_entry.static import SiteMirror, SiteObject


class _Store:
    """A site bucket held in memory."""

    def __init__(self) -> None:
        self.files = {"index.html": b"<!doctype html>" + b"x" * 4096, "assets/app-1.js": b"console.log(1);" * 400}

    def list(self) -> list[SiteObject]:
        return [SiteObject(key=key, etag=str(hash(body)), size=len(body)) for key, body in self.files.items()]

    def download(self, key: str, destination: Path) -> None:
        destination.write_bytes(self.files[key])


async def main() -> int:
    config = load_config(os.environ)
    result: dict[str, object] = {"uid": os.getuid(), "site_dir": config.site_dir}
    try:
        Path("/app/probe").write_text("x")
        result["root_read_only"] = False
    except OSError:
        result["root_read_only"] = True

    store = _Store()
    mirror = SiteMirror(store=store, directory=Path(config.site_dir))
    await mirror.refresh()
    first = mirror.root
    result["mirrored"] = first is not None and (first / "assets/app-1.js").is_file()
    result["gzip_sibling"] = first is not None and (first / "index.html.gz").is_file()
    store.files["index.html"] += b"<!-- v2 -->"
    await mirror.refresh()
    result["replaced"] = mirror.root is not None and mirror.root != first and first is not None and not first.exists()

    # What tls.context_from_pem needs: a private temporary file, memory-backed if possible.
    writable = []
    for directory in ("/dev/shm", None):
        try:
            descriptor, name = tempfile.mkstemp(dir=directory)
        except OSError:
            continue
        os.close(descriptor)
        os.unlink(name)
        writable.append(directory or tempfile.gettempdir())
    result["temporary_file_in"] = writable

    ok = (
        result["uid"] != 0
        and result["root_read_only"] is True
        and result["mirrored"] is True
        and result["gzip_sibling"] is True
        and result["replaced"] is True
        and bool(writable)
    )
    result["ok"] = ok
    print(json.dumps(result, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
