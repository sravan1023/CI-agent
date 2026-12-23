"""Local Docker transport with a fixed command and bounded output."""

import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

MAX_STREAM_BYTES = 256 * 1024


class DockerError(ValueError):
    """The local Docker runner is unavailable or could not start."""


@dataclass
class DockerOutput:
    code: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    truncated: bool = False


def _executable() -> Path:
    name = "docker.exe" if os.name == "nt" else "docker"
    for part in os.get_exec_path():
        directory = Path(part.strip('"'))
        path = directory / name
        if directory.is_absolute() and path.is_file() and os.access(path, os.X_OK):
            return path
    raise DockerError("Docker CLI was not found on PATH.")


class DockerBackend:
    def __init__(self, config_dir: Path, cancel: threading.Event | None = None):
        self.executable = _executable()
        host = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
        self.prefix = [self.executable, "--config", config_dir.resolve(), "--host", host]
        self.env = {
            key: value for key, value in os.environ.items()
            if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        }
        self.checked: set[str] = set()
        self.cancel = cancel

    def _command(
        self, arguments: list[str], timeout: float, data: bytes | None = None, *, cancellable: bool = False,
    ) -> DockerOutput:
        try:
            process = subprocess.Popen(
                [*self.prefix, *arguments], stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env,
            )
        except OSError:
            raise DockerError("Could not start the local Docker CLI.") from None
        overflow = threading.Event()
        out, err = bytearray(), bytearray()

        def read(stream, buffer):
            with stream:
                try:
                    while chunk := stream.read1(8192):
                        remaining = MAX_STREAM_BYTES - len(buffer)
                        buffer.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            overflow.set()
                except OSError:
                    pass

        def send():
            try:
                with process.stdin as stream:
                    stream.write(data)
            except OSError:
                pass

        threads = [threading.Thread(target=read, args=pair, daemon=True) for pair in (
            (process.stdout, out), (process.stderr, err),
        )]
        if data is not None:
            threads.append(threading.Thread(target=send, daemon=True))
        deadline = time.monotonic() + timeout
        timed_out = False
        try:
            for thread in threads:
                thread.start()
            while process.poll() is None:
                if cancellable and self.cancel is not None and self.cancel.is_set():
                    raise KeyboardInterrupt
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                if overflow.wait(min(0.025, remaining)):
                    break
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for thread in threads:
                if thread.ident is not None:
                    thread.join(timeout=1)
        return DockerOutput(process.returncode, bytes(out), bytes(err), timed_out, overflow.is_set())

    def check_image(self, image: str) -> None:
        if image in self.checked:
            return
        version = self._command(["version", "--format", "{{.Server.Os}}"], timeout=8)
        if version.code or version.timed_out or version.truncated or version.stdout.strip() != b"linux":
            raise DockerError("The local Linux Docker engine is unavailable.")
        result = self._command(["image", "inspect", "--format", "{{json .}}", image], timeout=8)
        if result.code or result.timed_out or result.truncated:
            raise DockerError("The approved runner image is unavailable locally.")
        try:
            metadata = json.loads(result.stdout)
        except (ValueError, RecursionError):
            raise DockerError("Docker returned invalid metadata for the approved image.") from None
        # Docker can create mounts declared by an image, even without CLI mounts.
        if (
            not isinstance(metadata, dict) or metadata.get("Id") != image or metadata.get("Os") != "linux"
            or not isinstance(metadata.get("Config"), dict) or metadata["Config"].get("Volumes")
        ):
            raise DockerError("The approved image is not a Linux image without image-declared volumes.")
        self.checked.add(image)

    def execute(
        self, name: str, image: str, marker: str, selected: list[str], archive: bytes, timeout: int, settings: str,
    ) -> DockerOutput:
        flags = [
            "run", "--rm", "--interactive", "--name", name, "--label", "ci-agent.runner=phase6",
            "--pull=never", "--network=none", "--ipc=private", "--read-only", "--user=65532:65532",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--no-healthcheck", "--log-driver=none",
            "--cpus=1", "--memory=512m", "--memory-swap=512m", "--pids-limit=64",
            "--tmpfs", "/work:rw,nosuid,nodev,noexec,size=64m,uid=65532,gid=65532,mode=0700",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m,uid=65532,gid=65532,mode=0700",
            "--env", "HOME=/tmp", "--env", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "--env", "PYTEST_ADDOPTS=", "--env", "PYTEST_PLUGINS=",
            "--entrypoint", "/usr/local/bin/python",
        ]
        feature = {"default": "0", "feature-enabled": "1"}.get(settings)
        if feature is None:
            raise DockerError("The runner settings preset is unavailable.")
        flags.extend(["--env", "CI_AGENT_FEATURE_FLAG=" + feature])
        return self._command(
            [*flags, image, "-IB", "/opt/ci-runner/runner.py", marker, *selected], timeout, archive, cancellable=True,
        )

    def cleanup(self, name: str) -> bool:
        try:
            result = self._command(["container", "rm", "--force", name], timeout=8)
        except (DockerError, subprocess.TimeoutExpired):
            return False
        return not (result.timed_out or result.truncated) and (
            result.code == 0 or f"No such container: {name}".encode() in result.stderr
        )
