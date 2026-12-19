from core.privacy import sanitize_sensitive_text


def test_redacts_public_ips_but_preserves_private_and_loopback_addresses():
    rendered = sanitize_sensitive_text(
        "local=192.168.1.10 remote=8.8.8.8 mapped=::ffff:203.0.113.7"
    )

    assert "192.168.1.10" in rendered
    assert "[PUBLIC_IPV4_MASKED]" in rendered
    assert "[PUBLIC_IPV6_MASKED]" in rendered
    assert "8.8.8.8" not in rendered
    assert "203.0.113.7" not in rendered


def test_redacts_credentials_and_bearer_tokens():
    rendered = sanitize_sensitive_text(
        "api_key=secret-value Authorization: Bearer abc.def "
        "https://user:password@example.com/path "
        "gsk_abcdefghijklmnopqrstuvwxyz123456 123456789:abcdefghijklmnopqrstuvwxyzABCDEFGH"
    )

    assert "secret-value" not in rendered
    assert "abc.def" not in rendered
    assert "user:password" not in rendered
    assert "gsk_abcdefghijklmnopqrstuvwxyz123456" not in rendered
    assert "123456789:abcdefghijklmnopqrstuvwxyzABCDEFGH" not in rendered
    assert "[REDACTED]" in rendered


def test_redacts_telegram_bot_token_inside_api_urls():
    token = "9237653525:AAGOA3C3mp4ZHQGWkAFfJuCesfBZA74GHc"
    rendered = sanitize_sensitive_text(
        f"https://api.telegram.org/bot{token}/getUpdates?offset=10"
    )

    assert token not in rendered
    assert "/bot***:REDACTED/getUpdates" in rendered
    assert "offset=10" in rendered


def test_redacts_telegram_bot_token_in_exception_text_and_traceback_fragments():
    token = "1234567890:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLM"
    rendered = sanitize_sensitive_text(
        f"ConnectTimeout: HTTPSConnectionPool(url='/bot{token}/getMe')"
    )

    assert token not in rendered
    assert "bot***:REDACTED" in rendered


def test_redacts_secrets_in_json_and_quoted_assignments():
    rendered = sanitize_sensitive_text(
        '{"api_key": "json-secret", "access_token":"token-secret", '
        '"password": "a password with spaces", \'secret\': \'quoted-secret\'} '
        'api_key="cli-secret"'
    )

    for secret in (
        "json-secret",
        "token-secret",
        "a password with spaces",
        "quoted-secret",
        "cli-secret",
    ):
        assert secret not in rendered
    assert rendered.count("[REDACTED]") >= 5


def test_redacts_windows_user_profile_paths():
    rendered = sanitize_sensitive_text(
        r"failed at C:\Users\Alice Smith\MyProjects\Neurovia\main.py pid=5972 status=healthy"
    )

    assert "C:\\Users" not in rendered
    assert "Alice Smith" not in rendered
    assert "[USER_PATH_REDACTED]" in rendered
    assert "pid=5972" in rendered
    assert "status=healthy" in rendered


def test_redacts_telegram_send_message_query_payloads():
    token = "123456789:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLM"
    rendered = sanitize_sensitive_text(
        "Max retries exceeded with url: "
        f"/bot{token}/sendMessage?chat_id=123&text=private+message"
        "&reply_markup=%7B%22keyboard%22%3A%5B%5D%7D"
    )

    assert token not in rendered
    assert "private+message" not in rendered
    assert "chat_id=[REDACTED]" in rendered
    assert "text=[REDACTED]" in rendered
    assert "reply_markup=[REDACTED]" in rendered
    assert "/bot***:REDACTED/sendMessage?" in rendered


def test_strips_provider_ansi_colors_without_removing_plain_text():
    rendered = sanitize_sensitive_text(
        "\x1b[0;31mERROR:\x1b[0m SoundCloud timeout"
    )

    assert rendered == "ERROR: SoundCloud timeout"
    assert "\x1b" not in rendered


def test_redacts_telegram_payload_parameters_but_preserves_safe_polling_controls():
    rendered = sanitize_sensitive_text(
        "https://api.telegram.org/bot123456789:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLM/"
        "sendMessage?chat_id=123456&text=private+message&reply_markup=%7B%7D&offset=10"
    )

    assert "private+message" not in rendered
    assert "123456" not in rendered
    assert "%7B%7D" not in rendered
    assert "offset=10" in rendered

