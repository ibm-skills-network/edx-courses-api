"""
Tests for the plugin settings Studio applies at startup.
"""
import secrets
from types import SimpleNamespace

import pytest

from edx_courses_api.settings import common


def test_reads_the_service_account_from_the_environment(monkeypatch):
    password = secrets.token_hex(8)
    monkeypatch.setenv('AUTH_USERNAME', 'svc-test')
    monkeypatch.setenv('AUTH_PASSWORD', password)
    settings = SimpleNamespace()
    common.plugin_settings(settings)
    assert (settings.AUTH_USERNAME, settings.AUTH_PASSWORD) == ('svc-test', password)
    assert settings.EMAIL == 'svc-test@skills.network'


# IsServiceAccount lets nobody in when AUTH_USERNAME is empty. Studio refusing to
# start makes that misconfiguration visible at deploy time.
@pytest.mark.parametrize('missing', ['AUTH_USERNAME', 'AUTH_PASSWORD'])
def test_refuses_to_start_without_the_service_account(monkeypatch, missing):
    monkeypatch.setenv('AUTH_USERNAME', 'svc-test')
    monkeypatch.setenv('AUTH_PASSWORD', secrets.token_hex(8))
    monkeypatch.delenv(missing)
    with pytest.raises(Exception, match='environment variables not set'):
        common.plugin_settings(SimpleNamespace())
