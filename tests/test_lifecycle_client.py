import os
from unittest.mock import patch

from core.lifecycle_client import LifecycleClient, extract_lifecycle_credentials


class FakeConnection:
    def __init__(self, requests):
        self.requests = iter(requests)
        self.sent = []
        self.closed = False

    def send(self, value):
        self.sent.append(value)

    def recv(self):
        value = next(self.requests)
        if isinstance(value, BaseException):
            raise value
        return value

    def close(self):
        self.closed = True



def test_extract_lifecycle_credentials_removes_them_from_process_environment():
    environment = {
        "NEUROVIA_LIFECYCLE_PIPE": r"\\.\pipe\bootstrap-test",
        "NEUROVIA_LIFECYCLE_AUTHKEY": "12" * 32,
    }
    with patch.dict("os.environ", environment, clear=True):
        credentials = extract_lifecycle_credentials()
        assert credentials == (environment["NEUROVIA_LIFECYCLE_PIPE"], environment["NEUROVIA_LIFECYCLE_AUTHKEY"])
        assert "NEUROVIA_LIFECYCLE_PIPE" not in os.environ
        assert "NEUROVIA_LIFECYCLE_AUTHKEY" not in os.environ


def test_lifecycle_client_uses_explicit_credentials_and_scrubs_environment():
    connection = FakeConnection([EOFError()])
    client = LifecycleClient(shutdown_callback=lambda: None)
    credentials = (r"\\.\pipe\explicit-test", "34" * 32)
    leaked_environment = {
        "NEUROVIA_LIFECYCLE_PIPE": r"\\.\pipe\should-not-be-used",
        "NEUROVIA_LIFECYCLE_AUTHKEY": "56" * 32,
    }
    with patch("core.lifecycle_client.Client", return_value=connection) as connect, \
         patch("core.lifecycle_client.platform.system", return_value="Windows"), \
         patch.dict("os.environ", leaked_environment, clear=False):
        assert client.start(credentials=credentials)
        client._thread.join(timeout=1)

    assert connect.call_args.args[0] == credentials[0]
    assert connect.call_args.kwargs["authkey"] == bytes.fromhex(credentials[1])
    assert "NEUROVIA_LIFECYCLE_PIPE" not in __import__("os").environ
    assert "NEUROVIA_LIFECYCLE_AUTHKEY" not in __import__("os").environ


def test_lifecycle_client_receives_shutdown_request():
    connection = FakeConnection([{"action": "shutdown"}])
    callback = []
    client = LifecycleClient(shutdown_callback=lambda: callback.append(True))
    environment = {
        "NEUROVIA_LIFECYCLE_PIPE": r"\\.\pipe\test",
        "NEUROVIA_LIFECYCLE_AUTHKEY": "ab" * 32,
    }

    with patch("core.lifecycle_client.Client", return_value=connection), \
         patch("core.lifecycle_client.platform.system", return_value="Windows"), \
         patch.dict("os.environ", environment, clear=False):
        assert client.start()
        client._thread.join(timeout=1)

    assert callback == [True]
    assert connection.sent[0]["type"] == "ready"
    assert connection.closed


def test_lifecycle_client_stops_application_if_manager_connection_is_lost():
    connection = FakeConnection([EOFError()])
    callback = []
    client = LifecycleClient(shutdown_callback=lambda: callback.append(True))
    environment = {
        "NEUROVIA_LIFECYCLE_PIPE": r"\\.\pipe\test",
        "NEUROVIA_LIFECYCLE_AUTHKEY": "cd" * 32,
    }

    with patch("core.lifecycle_client.Client", return_value=connection), \
         patch("core.lifecycle_client.platform.system", return_value="Windows"), \
         patch.dict("os.environ", environment, clear=False):
        assert client.start()
        client._thread.join(timeout=1)

    assert callback == [True]
    assert connection.closed


def test_lifecycle_client_does_nothing_without_manager_environment():
    client = LifecycleClient(shutdown_callback=lambda: None)
    with patch.dict("os.environ", {}, clear=True):
        assert client.start() is False



def test_lifecycle_client_applies_maintenance_mode_and_acknowledges_it():
    connection = FakeConnection([{
        "action": "maintenance",
        "request_id": "maintenance-request-1",
        "enabled": True,
    }, EOFError()])
    changed = []
    client = LifecycleClient(
        shutdown_callback=lambda: None,
        maintenance_callback=lambda enabled: changed.append(enabled),
    )
    environment = {
        "NEUROVIA_LIFECYCLE_PIPE": r"\\.\pipe\maintenance-test",
        "NEUROVIA_LIFECYCLE_AUTHKEY": "ef" * 32,
    }
    with patch("core.lifecycle_client.Client", return_value=connection), \
         patch("core.lifecycle_client.platform.system", return_value="Windows"), \
         patch.dict("os.environ", environment, clear=False):
        assert client.start()
        client._thread.join(timeout=1)

    assert changed == [True]
    assert connection.sent[0]["type"] == "ready"
    assert connection.sent[1] == {
        "type": "maintenance_ack",
        "request_id": "maintenance-request-1",
        "enabled": True,
        "success": True,
    }



def test_lifecycle_client_stop_closes_connection_and_joins_thread():
    import threading

    class BlockingConnection:
        def __init__(self):
            self.closed = threading.Event()

        def send(self, _value):
            return None

        def recv(self):
            self.closed.wait(timeout=2)
            raise OSError("connection closed")

        def close(self):
            self.closed.set()

    connection = BlockingConnection()
    client = LifecycleClient(shutdown_callback=lambda: None)
    environment = {
        "NEUROVIA_LIFECYCLE_PIPE": r"\\.\pipe\stop-test",
        "NEUROVIA_LIFECYCLE_AUTHKEY": "ef" * 32,
    }
    with patch("core.lifecycle_client.Client", return_value=connection), \
         patch("core.lifecycle_client.platform.system", return_value="Windows"), \
         patch.dict("os.environ", environment, clear=False):
        assert client.start()
        thread = client._thread
        assert thread is not None
        assert client.stop(timeout=1)

    assert not thread.is_alive()
    assert connection.closed.is_set()


def test_lifecycle_client_requests_shutdown_for_invalid_authentication_key():
    callback = []
    client = LifecycleClient(shutdown_callback=lambda: callback.append(True))

    with patch("core.lifecycle_client.platform.system", return_value="Windows"):
        assert client.start(credentials=(r"\\.\pipe\invalid-key", "not-hex"))
        client._thread.join(timeout=1)

    assert callback == [True]
    assert not client._thread.is_alive()


def test_lifecycle_client_requests_shutdown_for_wrong_authentication_key_length():
    callback = []
    client = LifecycleClient(shutdown_callback=lambda: callback.append(True))

    with patch("core.lifecycle_client.platform.system", return_value="Windows"):
        assert client.start(credentials=(r"\\.\pipe\short-key", "12" * 31))
        client._thread.join(timeout=1)

    assert callback == [True]
    assert not client._thread.is_alive()
