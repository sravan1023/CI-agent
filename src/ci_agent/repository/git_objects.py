"""Read local Git objects without running project commands."""

import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass
from pathlib import Path

OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.I | re.ASCII)
TREE_LIMIT = 4 * 1024 * 1024
BLOB_LIMIT = 64 * 1024


class GitError(ValueError):
    """A required Git operation was unavailable."""


class OutputLimit(GitError):
    """A Git read exceeded its output budget."""


@dataclass(frozen=True)
class Entry:
    oid: str
    mode: str

    @property
    def is_file(self) -> bool:
        return self.mode in {"100644", "100755"}


class GitObjects:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        self.env.update(
            GIT_NO_LAZY_FETCH="1",
            GIT_ALLOW_PROTOCOL="",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_OPTIONAL_LOCKS="0",
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
        )
        executable = "git.exe" if os.name == "nt" else "git"
        search = (Path(directory) for directory in os.get_exec_path(self.env))
        self.executable = next(
            (directory / executable for directory in search
             if directory.is_absolute() and os.access(directory / executable, os.X_OK)
             and (directory / executable).is_file()),
            None,
        )
        if self.executable is None:
            raise GitError("Git was not found on PATH.")
        try:
            self._read("rev-parse", "--git-dir", limit=16384)
        except GitError as error:
            raise GitError("Could not open the local Git repository.") from error

    def _read(self, *arguments: str, limit: int) -> bytes:
        command = [
            self.executable, "--no-pager", "-c", "core.fsmonitor=false", "-C", self.directory,
            *arguments,
        ]
        try:
            with subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=self.env,
            ) as process, ThreadPoolExecutor(max_workers=1) as executor:
                output = executor.submit(process.stdout.read, limit + 1)
                try:
                    data = output.result(timeout=10)
                    if len(data) > limit:
                        raise OutputLimit("Git output exceeded its read limit.")
                    if process.wait(timeout=1) != 0:
                        raise GitError("Git could not read a local object or revision.")
                except (TimeoutError, subprocess.TimeoutExpired) as error:
                    raise GitError("Git read timed out.") from error
                finally:
                    if process.poll() is None:
                        process.kill()
                return data
        except OSError as error:
            raise GitError("Could not start Git.") from error

    def resolve(self, revision: str) -> str:
        data = self._read("rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}", limit=256)
        oid = data.decode("ascii", errors="replace").strip()
        if not OID.fullmatch(oid):
            raise GitError("Git returned an invalid commit ID.")
        return oid

    def parents(self, commit: str) -> list[str]:
        # Raw commit headers still identify parents in a shallow clone.
        data = self._read("cat-file", "commit", commit, limit=256 * 1024)
        header = data.split(b"\n\n", 1)[0]
        return [
            value for line in header.split(b"\n") if line.startswith(b"parent ")
            if OID.fullmatch(value := line[7:].decode("ascii", errors="replace"))
        ]

    def tree(self, commit: str) -> dict[str, Entry]:
        data = self._read("ls-tree", "-r", "-z", "--full-tree", commit, limit=TREE_LIMIT)
        entries = {}
        for line in data.split(b"\0"):
            if not line:
                continue
            header, _, path = line.partition(b"\t")
            mode, _, oid = header.decode("ascii").split()
            entries[path.decode("utf-8", errors="surrogateescape")] = Entry(oid=oid, mode=mode)
        return entries

    def blob(self, entry: Entry, *, limit: int = BLOB_LIMIT) -> bytes:
        return self._read("cat-file", "blob", entry.oid, limit=limit)
