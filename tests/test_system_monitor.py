from unittest.mock import Mock, patch

from core.system_monitor import _safe_process_metrics, local_timestamp, resolve_process_pid


def test_process_metrics_use_exact_supervisor_pid_not_launcher_child():
    launcher = Mock()
    launcher.pid = 13040
    launcher.cmdline.return_value = ["python.exe", "launcher.py"]
    launcher.cpu_percent.return_value = 2.5
    launcher.memory_info.return_value.rss = 81 * 1024 * 1024
    child = Mock()
    child.cmdline.return_value = ["python.exe", "C:/Neurovia/main.py"]
    child.pid = 14001
    launcher.children.return_value = [child]

    with patch("core.system_monitor.psutil.Process", return_value=launcher) as process_factory:
        assert _safe_process_metrics(13040) == ("2.5%", "81 МБ")
        assert resolve_process_pid(13040) == 13040

    process_factory.assert_called_with(13040)
    launcher.children.assert_not_called()


def test_local_timestamp_uses_moscow_label_without_windows_timezone_suffix():
    value = local_timestamp()
    assert value.endswith("МСК")
    assert "RTZ" not in value


def test_system_ram_warning_starts_at_88_percent():
    from core.system_monitor import _severity

    assert _severity(87, warning=88, critical=90) == ("🟢", None)
    assert _severity(88, warning=88, critical=90) == ("🟡", "WARNING")
    assert _severity(90, warning=88, critical=90) == ("🔴", "CRITICAL")


def test_neurovia_process_memory_warning_starts_at_300_mb(monkeypatch):
    import core.system_monitor as monitor

    monkeypatch.setattr(monitor.psutil, "cpu_percent", lambda interval: 10.0)
    monkeypatch.setattr(
        monitor.psutil,
        "virtual_memory",
        lambda: Mock(used=6 * 1024**3, total=8 * 1024**3, percent=75),
    )
    monkeypatch.setattr(
        monitor.psutil,
        "disk_usage",
        lambda root: Mock(percent=50),
    )
    monkeypatch.setattr(monitor, "resolve_process_pid", lambda pid: pid)
    monkeypatch.setattr(
        monitor,
        "_safe_process_snapshot",
        lambda pid: ("2.0%", 301.0),
    )

    _, process_lines, warnings = monitor.collect_resource_lines([("Neurovia", 1234)])

    assert "🟡 301 МБ" in process_lines[0]
    assert any("порог 300 МБ" in warning for warning in warnings)


def test_neurovia_process_below_memory_warning_threshold_is_healthy(monkeypatch):
    import core.system_monitor as monitor

    monkeypatch.setattr(monitor.psutil, "cpu_percent", lambda interval: 10.0)
    monkeypatch.setattr(
        monitor.psutil,
        "virtual_memory",
        lambda: Mock(used=6 * 1024**3, total=8 * 1024**3, percent=75),
    )
    monkeypatch.setattr(
        monitor.psutil,
        "disk_usage",
        lambda root: Mock(percent=50),
    )
    monkeypatch.setattr(monitor, "resolve_process_pid", lambda pid: pid)
    monkeypatch.setattr(
        monitor,
        "_safe_process_snapshot",
        lambda pid: ("2.0%", 299.0),
    )

    _, process_lines, warnings = monitor.collect_resource_lines([("Neurovia", 1234)])

    assert "RAM 299 МБ" in process_lines[0]
    assert not any("Neurovia использует много памяти" in warning for warning in warnings)
