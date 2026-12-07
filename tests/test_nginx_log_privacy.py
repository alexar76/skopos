"""Installer upgrades keep existing logging and redact private MCP URLs."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "scripts" / "patch_nginx_skopos_host.py"
spec = importlib.util.spec_from_file_location("patch_nginx_skopos_host", MODULE)
patch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(patch)

SKOPOS = patch.INITIAL_FORMAT + "\naccess_log /var/log/nginx/access.log skopos buffer=16k;"
FACTORY = '''
map $request $request_redacted {
    default $request;
    ~*/private/ hidden;
}
log_format combined_redacted '$remote_addr - $remote_user [$time_local] "$request_redacted" '
    '$status $body_bytes_sent "$http_referer" "$http_user_agent"';
access_log /var/log/nginx/access.log combined_redacted;
'''


@pytest.mark.parametrize("snippet", [
    "  access_log /var/log/nginx/access.log;",
    SKOPOS,
    FACTORY,
])
def test_upgrades_are_idempotent_and_preserve_unrelated_directives(snippet):
    config = "events {}\nhttp {\n" + snippet + "\ninclude conf.d/*.conf;\n}\n"
    updated = patch.patch_config(config)
    assert patch.patch_config(updated) == updated
    assert "include conf.d/*.conf;" in updated
    assert updated.count("access_log /var/log/nginx/access.log") == 1
    assert '"$skopos_safe_request"' in updated
    assert '"$skopos_safe_referer"' in updated
    if snippet == SKOPOS:
        assert "skopos buffer=16k;" in updated
    if snippet == FACTORY:
        assert "default $request_redacted;" in updated
        assert "~*/private/ hidden;" in updated
        assert "access.log combined_redacted;" in updated


def test_unknown_format_is_left_for_its_owner():
    with pytest.raises(ValueError):
        patch.patch_config("access_log /var/log/nginx/access.log unrelated;")


def test_invalid_candidate_leaves_main_untouched(tmp_path, monkeypatch):
    conf = tmp_path / "nginx.conf"
    conf.write_text(SKOPOS)
    backup = tmp_path / "nginx.conf.bak"
    monkeypatch.setattr(patch, "CONF", conf)
    monkeypatch.setattr(patch, "BACKUP", backup)

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0])

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        patch.main()
    assert conf.read_text() == SKOPOS
    assert not backup.exists()


def test_preserves_original_backup_and_permissions(tmp_path, monkeypatch):
    conf = tmp_path / "nginx.conf"
    conf.write_text(SKOPOS)
    conf.chmod(0o640)
    backup = tmp_path / "nginx.conf.bak"
    backup.write_text("first backup")
    monkeypatch.setattr(patch, "CONF", conf)
    monkeypatch.setattr(patch, "BACKUP", backup)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    assert patch.main() == 0
    assert conf.stat().st_mode & 0o777 == 0o640
    assert backup.read_text() == "first backup"
    assert patch.main() == 0


def test_pingblip_installs_private_formats_on_bootstrap_tls_and_redirect_servers():
    root = MODULE.parents[2]
    nginx = root / "pingblip" / "deploy" / "nginx"
    if not nginx.is_dir():
        import pytest

        pytest.skip("pingblip tree is not present in the skopos satellite checkout")
    privacy = (nginx / "pingblip-log-privacy.conf").read_text()
    assert privacy.count(patch.SENSITIVE) == 2
    for name in ("pingblip.conf", "pingblip.bootstrap.conf"):
        config = (nginx / name).read_text()
        assert "include /etc/nginx/snippets/pingblip-log-privacy.conf;" in config
        assert "$status $pingblip_safe_uri';" in config
        for server in config.split("\nserver {")[1:]:
            assert "access_log " in server
    tls_config = (nginx / "pingblip.conf").read_text()
    assert '"$pingblip_safe_request" $status' in tls_config
    assert '"$pingblip_safe_referer" "$http_user_agent"' in tls_config
    assert "install -m 644 /opt/pingblip/deploy/nginx/pingblip-log-privacy.conf" in (
        root / "pingblip/deploy/deploy_pingblip.sh").read_text()
