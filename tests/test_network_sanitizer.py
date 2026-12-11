from security.network_sanitizer import sanitize_network_report


def test_sanitizer_keeps_private_and_loopback_ipv4_with_ports():
    source = "127.0.0.1:8080 192.168.1.10:443 10.2.3.4:53 172.20.1.2:80"
    assert sanitize_network_report(source) == source


def test_sanitizer_masks_all_public_ipv4_including_public_dns():
    result = sanitize_network_report("203.0.113.10:443 8.8.8.8:53 1.1.1.1")
    assert "[PUBLIC_IPV4_MASKED]:443" in result
    assert "[PUBLIC_IPV4_MASKED]:53" in result
    assert result.endswith("[PUBLIC_IPV4_MASKED]")


def test_sanitizer_handles_compressed_ipv6_and_ipv4_mapped_addresses():
    source = "::1 [fe80::1]:443 ::ffff:192.168.0.1 ::ffff:8.8.4.4"
    result = sanitize_network_report(source)
    assert "::1" in result
    assert "[fe80::1]:443" in result
    assert "::ffff:192.168.0.1" in result
    assert "[PUBLIC_IPV6_MASKED]" in result


def test_sanitizer_masks_all_public_ipv6_including_public_dns():
    result = sanitize_network_report(
        "[2001:4860:4860::8888]:443 [2001:db8::1]:443 2001:db8::2"
    )
    assert "[PUBLIC_IPV6_MASKED]:443" in result
    assert result.count("[PUBLIC_IPV6_MASKED]") == 3


def test_sanitizer_does_not_change_non_ip_versions_or_invalid_tokens():
    source = "version 1.2.3.4.5 and invalid 999.999.999.999"
    assert sanitize_network_report(source) == source
