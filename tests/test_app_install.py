import email.message
import hashlib
import importlib.metadata
import os
import tarfile
import urllib.error
import urllib.request
from typing import Never

import pytest

from golem import app_install, cli

BINARY = "Contents/MacOS/golem-app"
RELEASE = f"v{importlib.metadata.version('golem')}"
NO_APP_ERROR = f"release {RELEASE} has no app"


@pytest.fixture
def applications(monkeypatch, tmp_path):
    directory = tmp_path / "Applications"
    directory.mkdir()
    monkeypatch.setattr(app_install, "SYSTEM_APPLICATIONS", directory)
    yield directory
    directory.chmod(0o755)


@pytest.fixture
def running_app(monkeypatch, tmp_path, fake_commands):
    marker = tmp_path / "app-running"
    command_path = tmp_path / "process-bin"
    command_path.mkdir()
    for name, script in {
        "pgrep": '#!/bin/sh\n[ -e "$GOLEM_APP_RUNNING" ]\n',
        "pkill": '#!/bin/sh\nrm -f "$GOLEM_APP_RUNNING"\n',
    }.items():
        (command_path / name).write_text(script, encoding="utf-8")
        (command_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{command_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GOLEM_APP_RUNNING", str(marker))
    return marker


@pytest.fixture
def release(monkeypatch, tmp_path):
    bundle = tmp_path / "release" / app_install.APP_NAME
    (bundle / BINARY).parent.mkdir(parents=True)
    (bundle / BINARY).write_text("new", encoding="utf-8")
    archive_path = tmp_path / app_install.ARCHIVE_NAME
    with tarfile.open(archive_path, "w:gz") as tar:
        tar.add(bundle, arcname=app_install.APP_NAME)
    archive = archive_path.read_bytes()
    checksum = f"{hashlib.sha256(archive).hexdigest()}  {app_install.ARCHIVE_NAME}\n".encode()
    files = {
        f"{RELEASE}/{app_install.ARCHIVE_NAME}": archive,
        f"{RELEASE}/{app_install.CHECKSUM_NAME}": checksum,
    }
    monkeypatch.setattr(app_install, "fetch", files.get)
    return files


def installed_app(directory):
    bundle = directory / app_install.APP_NAME
    (bundle / BINARY).parent.mkdir(parents=True)
    (bundle / BINARY).write_text("old", encoding="utf-8")
    return bundle


@pytest.mark.parametrize("is_running", [False, True])
def test_install_replaces_the_app_and_opens_it(
    applications, running_app, release, fake_commands, is_running
):
    bundle = installed_app(applications)
    if is_running:
        running_app.touch()

    assert cli.main(["app", "install"]) == 0

    assert (bundle / BINARY).read_text(encoding="utf-8") == "new"
    assert not running_app.exists()
    assert fake_commands["open-args"].read_text(encoding="utf-8") == f"{bundle}\n"


def corrupt_checksum(release, _bundle):
    release[f"{RELEASE}/{app_install.CHECKSUM_NAME}"] = b"0" * 64


def lock_app_folder(_release, bundle):
    (bundle / BINARY).parent.chmod(0o555)


@pytest.mark.parametrize(
    ("break_install", "message"),
    [(corrupt_checksum, "checksum"), (lock_app_folder, "can't replace")],
)
def test_failed_install_changes_nothing(
    applications, running_app, release, fake_commands, break_install, message
):
    bundle = installed_app(applications)
    running_app.touch()
    break_install(release, bundle)

    with pytest.raises(SystemExit, match=message):
        cli.main(["app", "install"])

    assert (bundle / BINARY).read_text(encoding="utf-8") == "old"
    assert running_app.exists()
    assert fake_commands["open-args"].read_text(encoding="utf-8") == ""


def test_unwritable_applications_installs_in_the_home_applications(
    applications, running_app, release, fake_commands, tmp_path
):
    applications.chmod(0o555)

    assert cli.main(["app", "install"]) == 0

    bundle = tmp_path / "home" / "Applications" / app_install.APP_NAME
    assert (bundle / BINARY).read_text(encoding="utf-8") == "new"
    assert not any(applications.iterdir())
    assert fake_commands["open-args"].read_text(encoding="utf-8") == f"{bundle}\n"


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            urllib.error.HTTPError("url", 404, "Not Found", email.message.Message(), None),
            NO_APP_ERROR,
        ),
        (urllib.error.URLError("offline"), "download failed"),
    ],
)
def test_download_errors_exit_with_a_message(monkeypatch, error, message):
    def urlretrieve(*_: object) -> Never:
        raise error

    monkeypatch.setattr(urllib.request, "urlretrieve", urlretrieve)

    with pytest.raises(SystemExit, match=message):
        cli.main(["app", "install"])
