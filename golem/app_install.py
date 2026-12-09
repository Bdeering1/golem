import hashlib
import http
import importlib.metadata
import io
import os
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

APP_NAME = "Golem.app"
ARCHIVE_NAME = f"{APP_NAME}.tar.gz"
CHECKSUM_NAME = f"{ARCHIVE_NAME}.sha256"
APP_PROCESS_NAME = "golem-app"
LOGIN_ITEM_MARKER_NAME = "app-login-item"
SYSTEM_APPLICATIONS = Path("/Applications")
QUIT_TIMEOUT_SECONDS = 10
QUIT_POLL_SECONDS = 0.1
DOWNLOAD_TIMEOUT_SECONDS = 60


def fetch(release_path: str) -> bytes | None:
    socket.setdefaulttimeout(DOWNLOAD_TIMEOUT_SECONDS)
    with tempfile.TemporaryDirectory() as directory:
        download = Path(directory) / "download"
        try:
            urllib.request.urlretrieve(
                f"https://github.com/Bdeering1/golem/releases/download/{release_path}", download
            )
        except OSError as error:
            if (
                isinstance(error, urllib.error.HTTPError)
                and error.code == http.HTTPStatus.NOT_FOUND
            ):
                return None
            raise SystemExit(f"golem: download failed: {error}") from None
        return download.read_bytes()


def is_app_running() -> bool:
    return (
        subprocess.run(
            ["pgrep", "-x", APP_PROCESS_NAME], capture_output=True, check=False
        ).returncode
        == 0
    )


def quit_app() -> None:
    if not is_app_running():
        return
    subprocess.run(["pkill", "-x", APP_PROCESS_NAME], capture_output=True, check=False)
    deadline = time.monotonic() + QUIT_TIMEOUT_SECONDS
    while is_app_running():
        if time.monotonic() > deadline:
            raise SystemExit("golem: the app did not quit")
        time.sleep(QUIT_POLL_SECONDS)


def application_directories() -> tuple[Path, Path]:
    return (SYSTEM_APPLICATIONS, Path.home() / "Applications")


def is_removable(app: Path) -> bool:
    return all(os.access(directory, os.W_OK) for directory, _, _ in os.walk(app))


def install_directory() -> Path:
    if os.access(SYSTEM_APPLICATIONS, os.W_OK):
        return SYSTEM_APPLICATIONS
    directory = application_directories()[1]
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def install_app() -> int:
    version = importlib.metadata.version("golem")
    release = f"v{version}"
    archive = fetch(f"{release}/{ARCHIVE_NAME}")
    checksum = fetch(f"{release}/{CHECKSUM_NAME}")
    if archive is None or checksum is None:
        raise SystemExit(f"golem: release {release} has no app")
    if checksum.decode().split()[:1] != [hashlib.sha256(archive).hexdigest()]:
        raise SystemExit("golem: the downloaded app does not match the release checksum")
    with tempfile.TemporaryDirectory() as extract_directory:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            tar.extractall(extract_directory, filter="data")
        app = install_directory() / APP_NAME
        if not is_removable(app):
            raise SystemExit(f"golem: can't replace {app}; delete it with sudo and try again")
        quit_app()
        if app.exists():
            shutil.rmtree(app)
        shutil.move(Path(extract_directory) / APP_NAME, app)
    subprocess.run(["open", str(app)], check=True)
    print(f"golem: installed the app at {app}")
    return 0
