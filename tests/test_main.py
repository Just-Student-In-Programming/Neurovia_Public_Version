import os
from unittest.mock import Mock

import pytest

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-api-key")

import main


def test_main_propagates_fatal_startup_error(monkeypatch):
    startup_error = RuntimeError("configuration failed")
    setup_logging = Mock()
    create_application = Mock(side_effect=startup_error)
    monkeypatch.setattr(main, "setup_logging", setup_logging)
    monkeypatch.setattr(main, "create_application", create_application)

    with pytest.raises(RuntimeError) as raised:
        main.main()

    assert raised.value is startup_error
    setup_logging.assert_called_once_with()
    create_application.assert_called_once_with()
