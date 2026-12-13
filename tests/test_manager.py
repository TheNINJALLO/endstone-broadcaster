import hashlib
import io
import json
import struct
import subprocess
import threading
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from endstone_broadcaster.manager import BroadcasterManager


@pytest.fixture
def manager(tmp_path):
    return BroadcasterManager(tmp_path, Mock(), "127.0.0.1", 19132)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ('openjdk version "21.0.9" 2025-10-21 LTS', 21),
        ('java version "17.0.17" 2025-10-21 LTS', 17),
        ('java version "1.8.0_452"', 8),
        ("unrecognised output", 0),
    ],
)
def test_java_version_detection(monkeypatch, output, expected):
    monkeypatch.setattr(
        subprocess,
        "run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout=output)),
    )
    assert BroadcasterManager._java_major("java") == expected


def test_old_path_java_uses_cached_21(manager, monkeypatch):
    java = manager.data_folder / "jre-21/bin/java.exe"
    java.parent.mkdir(parents=True)
    java.touch()
    monkeypatch.setattr(
        "endstone_broadcaster.manager.platform.system", lambda: "Windows"
    )
    monkeypatch.setattr(
        "endstone_broadcaster.manager.shutil.which", lambda _: "old-java"
    )
    monkeypatch.setattr(
        manager, "_java_major", lambda candidate: 17 if candidate == "old-java" else 21
    )
    assert manager.get_java() == str(java)


def test_downloads_java_21_instead_of_reusing_old_portable_runtime(
    manager, monkeypatch
):
    old_java = manager.data_folder / "jre/bin/java.exe"
    old_java.parent.mkdir(parents=True)
    old_java.touch()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as runtime:
        runtime.writestr("jdk-21-jre/bin/java.exe", b"runtime-fixture")
    monkeypatch.setattr(
        "endstone_broadcaster.manager.platform.system", lambda: "Windows"
    )
    monkeypatch.setattr(
        "endstone_broadcaster.manager.platform.machine", lambda: "AMD64"
    )
    monkeypatch.setattr("endstone_broadcaster.manager.shutil.which", lambda _: None)
    monkeypatch.setattr(
        manager, "_java_major", lambda candidate: 17 if candidate == old_java else 21
    )
    requests = []

    def download(request, timeout):
        requests.append(request.full_url)
        return io.BytesIO(archive.getvalue())

    monkeypatch.setattr("endstone_broadcaster.manager.urllib.request.urlopen", download)
    java = manager.get_java()
    assert java == str(manager.data_folder / "jre-21/bin/java.exe")
    assert "/latest/21/ga/windows/x64/jre/" in requests[0]
    assert old_java.exists()
    assert not list(manager.data_folder.glob("jre-install-*"))


def fake_release(monkeypatch, jar_bytes, digest=None, tag="160", on_download=None):
    release = {
        "tag_name": tag,
        "assets": [
            {
                "name": "MCXboxBroadcastStandalone.jar",
                "browser_download_url": "https://example.invalid/broadcaster.jar",
                "digest": digest or "sha256:" + hashlib.sha256(jar_bytes).hexdigest(),
            }
        ],
    }

    def urlopen(request, timeout):
        if request.full_url.endswith("releases/latest"):
            return io.BytesIO(json.dumps(release).encode())
        if on_download:
            on_download()
        return io.BytesIO(jar_bytes)

    monkeypatch.setattr("endstone_broadcaster.manager.urllib.request.urlopen", urlopen)


def jar_fixture(schema=9):
    # A Java integer ConstantValue field, as shipped in upstream Constants.class.
    def utf8(value):
        encoded = value.encode()
        return b"\x01" + struct.pack(">H", len(encoded)) + encoded

    constants = (
        bytes.fromhex("cafebabe0000003d0005")
        + utf8("CONFIG_VERSION") + utf8("I") + utf8("ConstantValue")
        + b"\x03" + struct.pack(">i", schema)
        + bytes.fromhex("0000000000000000000100190001000200010003000000020004")
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as jar:
        jar.writestr("META-INF/MANIFEST.MF", "Main-Class: Example\n")
        jar.writestr("com/rtm516/mcxboxbroadcast/core/Constants.class", constants)
    return output.getvalue()


def test_update_migrates_config_before_restarting(manager, monkeypatch):
    manager.jar_path.write_bytes(b"old-jar")
    manager.version_file.write_text("159", encoding="utf-8")
    manager.config_path.write_text(
        "session:\n  session-info:\n    ip: 203.0.113.1\n    port: 19132\n",
        encoding="utf-8",
    )
    manager.proc = Mock()
    steps = []

    def kill():
        steps.append("kill")
        manager.proc = None

    def spawn():
        config = manager.config_path.read_text(encoding="utf-8")
        assert "config-version: 7" in config
        assert "remote-address: 127.0.0.1" in config
        assert manager._local_version() == "160"
        steps.append("spawn")

    monkeypatch.setattr(manager, "_kill_process", kill)
    monkeypatch.setattr(manager, "_spawn_process", spawn)
    monkeypatch.setattr("endstone_broadcaster.manager.read_properties", lambda _: {})
    jar = jar_fixture(schema=7)
    fake_release(monkeypatch, jar)
    manager.check_for_updates()
    assert steps == ["kill", "spawn"]
    assert manager.jar_path.read_bytes() == jar
    assert manager.config_path.with_name("config.yml.pre-v7.bak").exists()
    assert not list(manager.data_folder.glob("*.tmp"))


@pytest.mark.parametrize(
    ("jar", "digest"), [(b"not-a-jar", None), (jar_fixture(), "sha256:bad")]
)
def test_invalid_download_keeps_installed_jar_and_running_process(
    manager, monkeypatch, jar, digest
):
    manager.jar_path.write_bytes(b"installed-jar")
    manager.version_file.write_text("160", encoding="utf-8")
    process = manager.proc = Mock()
    kill = Mock()
    monkeypatch.setattr(manager, "_kill_process", kill)
    fake_release(monkeypatch, jar, digest=digest, tag="161")
    manager.check_for_updates()
    assert manager.proc is process
    assert manager.jar_path.read_bytes() == b"installed-jar"
    assert manager._local_version() == "160"
    kill.assert_not_called()
    assert not list(manager.data_folder.glob("*.tmp"))


def test_stop_during_download_does_not_install_or_spawn(manager, monkeypatch):
    spawn = Mock()
    monkeypatch.setattr(manager, "_spawn_process", spawn)
    fake_release(monkeypatch, jar_fixture(), on_download=manager.stop)
    manager.check_for_updates()
    spawn.assert_not_called()
    assert not manager.jar_path.exists()
    assert not manager.config_path.exists()
    assert not list(manager.data_folder.glob("*.tmp"))


def test_initial_download_runs_off_the_server_thread(manager, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def java():
        entered.set()
        release.wait(timeout=2)
        return "java"

    monkeypatch.setattr(manager, "get_java", java)
    update = Mock()
    spawn = Mock()
    monkeypatch.setattr(manager, "check_for_updates", update)
    monkeypatch.setattr(manager, "_spawn_process", spawn)
    manager.start()
    assert entered.wait(timeout=2)
    assert manager.worker_thread.is_alive()
    manager.stop()
    release.set()
    manager.worker_thread.join(timeout=2)
    assert not manager.worker_thread.is_alive()
    update.assert_not_called()
    spawn.assert_not_called()


def test_monitor_leaves_healthy_jvm_running(manager, monkeypatch):
    process = manager.proc = Mock()
    process.poll.return_value = None
    event = Mock()
    event.wait.side_effect = [False, True]
    event.is_set.return_value = False
    manager._stopped = event
    kill, spawn = Mock(), Mock()
    monkeypatch.setattr(manager, "_kill_process", kill)
    monkeypatch.setattr(manager, "_spawn_process", spawn)
    manager._monitor_loop()
    kill.assert_not_called()
    spawn.assert_not_called()


def test_monitor_restarts_exited_jvm(manager, monkeypatch):
    manager.proc = Mock()
    manager.proc.poll.return_value = 1
    event = Mock()
    event.wait.side_effect = [False, True]
    event.is_set.return_value = False
    manager._stopped = event
    kill, setup, spawn = Mock(), Mock(), Mock()
    monkeypatch.setattr(manager, "_kill_process", kill)
    monkeypatch.setattr(manager, "setup_config", setup)
    monkeypatch.setattr(manager, "_spawn_process", spawn)
    manager._monitor_loop()
    kill.assert_called_once()
    setup.assert_called_once()
    spawn.assert_called_once()


def test_tail_preserves_auth_url_and_captures_its_own_process(manager):
    process = SimpleNamespace(
        stdout=io.StringIO(
            "[12:34:56 INFO] To sign in, use a web browser to open the page https://www.microsoft.com/link and enter the code TEST to authenticate.\n"
        )
    )
    manager.proc = None
    manager.tail(process)
    assert "https://www.microsoft.com/link" in manager.logger.warning.call_args.args[0]


def test_shutdown_waits_for_force_killed_process(manager):
    process = manager.proc = Mock()
    process.poll.return_value = None
    process.wait.side_effect = [
        subprocess.TimeoutExpired("java", 5),
        subprocess.TimeoutExpired("java", 5),
        0,
    ]
    manager.stop()
    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    assert process.wait.call_count == 3
    assert manager.proc is None


def test_invalid_config_during_update_does_not_interrupt_live_helper(
    manager, monkeypatch
):
    manager.jar_path.write_bytes(b"installed-jar")
    manager.version_file.write_text("160", encoding="utf-8")
    manager.config_path.write_text("session: [broken]", encoding="utf-8")
    process = manager.proc = Mock()
    kill = Mock()
    monkeypatch.setattr(manager, "_kill_process", kill)
    fake_release(monkeypatch, jar_fixture(), tag="161")
    manager.check_for_updates()
    kill.assert_not_called()
    assert manager.proc is process
    assert manager.jar_path.read_bytes() == b"installed-jar"
    assert manager.config_path.read_text(encoding="utf-8") == "session: [broken]"


def test_bootstrap_refuses_cached_pre_26_60_jar_when_update_is_unavailable(
    manager, monkeypatch
):
    manager.jar_path.write_bytes(b"old-jar")
    manager.version_file.write_text("159", encoding="utf-8")
    monkeypatch.setattr(manager, "get_java", lambda: "java21")
    monkeypatch.setattr(manager, "check_for_updates", Mock())
    spawn = Mock()
    monkeypatch.setattr(manager, "_spawn_process", spawn)
    manager._bootstrap()
    spawn.assert_not_called()
    assert manager.running is False
    assert "build 160+" in manager.logger.error.call_args.args[0]


def test_empty_existing_config_gets_backed_up_and_initialized(tmp_path):
    from endstone_broadcaster.config import sync_config

    path = tmp_path / "config.yml"
    path.write_text("# empty config\n", encoding="utf-8")
    original = path.read_bytes()
    config = sync_config(path, {}, "127.0.0.1", 19132)
    assert config["config-version"] == 9
    assert path.with_name("config.yml.pre-v9.bak").read_bytes() == original


def test_java_launch_uses_http_adapter_and_shutdown_cleans_it_up(manager, monkeypatch):
    manager.java_bin = "java21"
    proxy = Mock()
    proxy.java_options.return_value = [
        "-Dhttp.proxyHost=127.0.0.1",
        "-Dhttp.proxyPort=12345",
        "-Dhttp.nonProxyHosts=",
    ]
    factory = Mock(return_value=proxy)
    monkeypatch.setattr("endstone_broadcaster.manager.SignalingHTTPProxy", factory)
    process = Mock(stdout=io.StringIO(""))
    process.poll.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(subprocess, "Popen", popen)
    manager._spawn_process()
    manager.stop()
    factory.assert_called_once_with("127.0.0.1", 19132, manager.logger)
    assert popen.call_args.args[0] == [
        "java21",
        *proxy.java_options.return_value,
        "-jar",
        manager.local_jar_name,
    ]
    assert not any("https.proxy" in argument for argument in popen.call_args.args[0])
    proxy.stop.assert_called_once()
    assert manager.signaling_proxy is None


def test_java_launch_failure_stops_adapter(manager, monkeypatch):
    manager.java_bin = "java21"
    proxy = Mock()
    proxy.java_options.return_value = []
    monkeypatch.setattr(
        "endstone_broadcaster.manager.SignalingHTTPProxy", Mock(return_value=proxy)
    )
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=OSError("launch failed")))
    with pytest.raises(OSError, match="launch failed"):
        manager._spawn_process()
    proxy.stop.assert_called_once()
    assert manager.signaling_proxy is None


@pytest.mark.parametrize("build,schema", [(160, 7), (161, 8), (162, 9), (167, 9), (168, 9)])
def test_offline_cached_build_writes_compatible_schema(
    manager, monkeypatch, build, schema
):
    import yaml

    manager.jar_path.write_bytes(jar_fixture(schema=schema))
    manager.version_file.write_text(str(build))
    monkeypatch.setattr("endstone_broadcaster.manager.read_properties", lambda _: {})
    manager.setup_config()
    config = yaml.safe_load(manager.config_path.read_text())
    assert config["config-version"] == schema
    assert ("web-query-fallback" in config["session"]) == (schema < 9)


def test_cached_old_jar_never_downgrades_v9_config(manager, monkeypatch):
    manager.jar_path.write_bytes(b"cached")
    manager.version_file.write_text("160")
    original = "config-version: 9\nsession:\n  remote-address: custom.example\n"
    manager.config_path.write_text(original)
    with pytest.raises(ValueError, match="refusing to downgrade"):
        manager.setup_config()
    assert manager.config_path.read_text() == original


@pytest.mark.parametrize("version", [7, 8, 9])
def test_update_to162_preserves_config_preferences(manager, monkeypatch, version):
    import yaml

    manager.jar_path.write_bytes(b"cached")
    manager.version_file.write_text("160")
    manager.config_path.write_text(
        yaml.safe_dump(
            {
                "config-version": version,
                "session": {
                    "remote-address": "my.backend",
                    "remote-port": "20001",
                    "query-server": False,
                    "config-fallback": False,
                    "allow-ipv6": True,
                },
            }
        )
    )
    fake_release(monkeypatch, jar_fixture(), tag="162")
    manager.check_for_updates()
    assert manager._local_version() == "162"
    config = yaml.safe_load(manager.config_path.read_text())
    assert config["config-version"] == 9
    assert config["session"]["remote-address"] == "my.backend"
    assert config["session"]["remote-port"] == "20001"
    assert config["session"]["query-server"] is False
    assert config["session"]["config-fallback"] is False
    assert config["session"]["allow-ipv6"] is True
    assert "web-query-fallback" not in config["session"]


@pytest.mark.parametrize("tag", ["163", "167", "168"])
def test_current_and_future_releases_download_latest_compatible_schema(manager, monkeypatch, tag):
    jar = jar_fixture()
    calls = []

    def get(request, timeout):
        url = request.full_url
        calls.append(url)
        if url.endswith("releases/latest"):
            return io.BytesIO(
                json.dumps(
                    {
                        "tag_name": tag,
                        "assets": [
                            {
                                "name": manager.github_jar_name,
                                "browser_download_url": "https://example.invalid/latest.jar",
                                "digest": "sha256:" + hashlib.sha256(jar).hexdigest(),
                            }
                        ],
                    }
                ).encode()
            )
        assert url == "https://example.invalid/latest.jar"
        return io.BytesIO(jar)

    monkeypatch.setattr("endstone_broadcaster.manager.urllib.request.urlopen", get)
    manager.check_for_updates()
    assert manager._local_version() == tag
    assert manager.jar_path.read_bytes() == jar
    assert manager._jar_is_supported()
    assert len(calls) == 2


def test_future_schema_does_not_interrupt_installed_helper(manager, monkeypatch):
    manager.jar_path.write_bytes(jar_fixture())
    manager.version_file.write_text("167")
    process = manager.proc = Mock()
    kill = Mock()
    monkeypatch.setattr(manager, "_kill_process", kill)
    fake_release(monkeypatch, jar_fixture(schema=10), tag="168")
    manager.check_for_updates()
    assert manager._local_version() == "167"
    assert manager.proc is process
    kill.assert_not_called()
    assert "requires config schema 10" in manager.logger.error.call_args.args[0]


def test_future_cached_build_is_not_downgraded(manager, monkeypatch):
    manager.jar_path.write_bytes(b"future")
    manager.version_file.write_text("163")
    fake_release(monkeypatch, jar_fixture(), tag="162")
    manager.check_for_updates()
    assert manager.jar_path.read_bytes() == b"future"
    assert manager._local_version() == "163"
    assert not manager._jar_is_supported()


def test_config_install_failure_rolls_back_jar_marker_and_config(manager, monkeypatch):
    manager.jar_path.write_bytes(b"old")
    manager.version_file.write_text("160")
    original = "config-version: 7\n"
    manager.config_path.write_text(original)
    fake_release(monkeypatch, jar_fixture(), tag="162")
    monkeypatch.setattr(manager, "setup_config", Mock(side_effect=OSError("disk full")))
    manager.check_for_updates()
    assert manager.jar_path.read_bytes() == b"old"
    assert manager._local_version() == "160"
    assert manager.config_path.read_text() == original
    assert not list(manager.data_folder.glob("*.tmp"))
    assert not list(manager.data_folder.glob("broadcaster-update-*"))


def test_failed_rollback_retains_recovery_and_does_not_restart(manager, monkeypatch):
    import shutil

    manager.jar_path.write_bytes(b"original-jar")
    manager.version_file.write_text("160")
    manager.config_path.write_text("config-version: 7\n")
    manager.proc = Mock()
    monkeypatch.setattr(
        manager, "_kill_process", lambda: setattr(manager, "proc", None)
    )
    spawn = Mock()
    monkeypatch.setattr(manager, "_spawn_process", spawn)
    monkeypatch.setattr(manager, "setup_config", Mock(side_effect=OSError("disk full")))
    copy = shutil.copy2

    def fail_restore(source, destination, *args, **kwargs):
        if str(destination).endswith(".jar.restore.tmp"):
            raise OSError("restore blocked")
        return copy(source, destination, *args, **kwargs)

    monkeypatch.setattr("endstone_broadcaster.manager.shutil.copy2", fail_restore)
    fake_release(monkeypatch, jar_fixture(), tag="162")
    manager.check_for_updates()
    spawn.assert_not_called()
    folders = list(manager.data_folder.glob("broadcaster-update-*"))
    assert len(folders) == 1
    assert (folders[0] / manager.local_jar_name).read_bytes() == b"original-jar"
    assert (folders[0] / "jar_version.txt").read_text() == "160"
    assert (folders[0] / "config.yml").read_text() == "config-version: 7\n"
    assert "rollback incomplete" in manager.logger.error.call_args.args[0]


    assert not manager._jar_is_supported()
    replacement = BroadcasterManager(manager.data_folder, Mock(), "127.0.0.1", 19132)
    assert not replacement._jar_is_supported()
    replacement.check_for_updates()
    assert "recovery required" in replacement.logger.error.call_args.args[0]
