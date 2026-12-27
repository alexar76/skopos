"""The fleet's own requests are counted, not stored, when the operator says so.

On 2026-11-01 ~93% of the requests one SKOPOS stored came from the fleet's own servers
(monitors, health checks, hubs polling each other), and they were filling its disk.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from skopos.collector import ingest_lines
from skopos.config import load_config
from skopos.db import connect, init_db, prune_dedup
from skopos.log_sources import LogSource
from skopos.own_traffic import is_own, own_addresses
from skopos.security.store import init_security_db

SRC = LogSource(id="file:/var/log/nginx/access.log", kind="file", parser="nginx")
FLEET = "9.9.9.9"
STRANGER = "8.8.8.8"


def _line(ip, path="/a", stamp="31/Oct/2026:10:00:00 +0000"):
    return f'{ip} - - [{stamp}] "GET {path} HTTP/1.1" 200 12 "-" "curl/8"'


@pytest.fixture
def db(tmp_path, monkeypatch):
    for name in ("SKOPOS_DATABASE_URL", "SKOPOS_IP_ANONYMIZE", "SKOPOS_STORE_RAW_LINES"):
        monkeypatch.delenv(name, raising=False)
    con = connect(str(tmp_path / "t.sqlite3"))
    init_db(con)
    return con


def _cfg(*, store=False, servers=(FLEET,), extra=()):
    return SimpleNamespace(
        store_own_traffic=store,
        own_addresses=tuple(extra),
        servers=[SimpleNamespace(ssh=SimpleNamespace(host=h)) for h in servers],
    )


def _count(con, sql):
    return con.execute(sql).fetchone()[0]


def test_own_lines_are_counted_once_and_strangers_are_stored(db):
    own = own_addresses(_cfg())
    lines = [(SRC, _line(FLEET, "/health")), (SRC, _line(STRANGER, "/pricing")), (SRC, _line(FLEET, "/.well-known/x"))]
    ingest_lines(db, server_name="factory", server_ip=FLEET, lines=lines, own=own)
    # The next report overlaps the last window: nothing may be counted twice.
    ingest_lines(db, server_name="factory", server_ip=FLEET, lines=lines, own=own)
    assert _count(db, "SELECT count(*) FROM http_requests") == 1
    assert db.execute("SELECT path FROM http_requests").fetchone()[0] == "/pricing"
    row = db.execute("SELECT day, server_name, requests FROM own_traffic_daily").fetchone()
    assert tuple(row) == ("2026-10-31", "factory", 2)


def test_storing_own_traffic_stays_the_default(db, monkeypatch):
    for name in ("SKOPOS_STORE_OWN_TRAFFIC", "SKOPOS_OWN_ADDRESSES", "SKOPOS_DEDUP_RETENTION_DAYS"):
        monkeypatch.delenv(name, raising=False)
    assert own_addresses(_cfg(store=True)) is None
    ingest_lines(db, server_name="s", server_ip=FLEET, lines=[(SRC, _line(FLEET))], own=own_addresses(_cfg(store=True)))
    assert _count(db, "SELECT count(*) FROM http_requests") == 1
    assert _count(db, "SELECT count(*) FROM own_traffic_daily") == 0


def test_private_addresses_are_never_the_fleets(db):
    # A docker gateway can stand in front of every real visitor of a service.
    own = own_addresses(_cfg(servers=(FLEET, "172.17.0.1"), extra=("10.0.0.5",)))
    assert own == frozenset({FLEET})
    assert not is_own("172.17.0.1", own)
    ingest_lines(db, server_name="s", server_ip=FLEET, lines=[(SRC, _line("172.17.0.4"))], own=own)
    assert _count(db, "SELECT count(*) FROM http_requests") == 1


def test_extra_addresses_count_and_host_names_do_not(db):
    # A name is not resolved: behind a CDN its addresses would be every visitor's.
    own = own_addresses(_cfg(servers=("-", "shop.example.org", "localhost"), extra=("1.1.1.1", " ", "example.com")))
    assert own == frozenset({"1.1.1.1"})
    assert is_own("1.1.1.1", own) and not is_own("1.1.1.2", own) and not is_own(None, own)


def test_config_reads_the_switches_from_the_environment(tmp_path, monkeypatch):
    path = tmp_path / "skopos.yml"
    path.write_text(
        "db_path: ./x.sqlite3\nservers:\n"
        "  - name: pushed\n    source: ssh_nginx_access_log\n    transport: agent-push\n"
        "    address: 9.9.9.9\n    nginx: {access_log_path: /var/log/nginx/access.log}\n"
    )
    monkeypatch.setenv("SKOPOS_STORE_OWN_TRAFFIC", "0")
    monkeypatch.setenv("SKOPOS_OWN_ADDRESSES", "1.1.1.1, 1.2.3.4")
    monkeypatch.setenv("SKOPOS_DEDUP_RETENTION_DAYS", "7")
    cfg = load_config(str(path))
    assert cfg.store_own_traffic is False
    assert cfg.own_addresses == ("1.1.1.1", "1.2.3.4")
    assert cfg.dedup_retention_days == 7
    assert own_addresses(cfg) == frozenset({"9.9.9.9", "1.1.1.1", "1.2.3.4"})


def test_pruning_finds_the_boundary_across_gaps(db):
    now = datetime.now(timezone.utc)
    for i in range(40):
        stamp = (now - timedelta(days=20 - i * 0.5)).isoformat()
        db.execute("INSERT INTO ingested_lines(server_name, line_sha1, ingested_at_utc) VALUES('s',?,?)", (f"h{i}", stamp))
    db.execute("DELETE FROM ingested_lines WHERE line_sha1 IN ('h3','h7','h20','h25')")
    db.commit()
    prune_dedup(db, 7)
    left = db.execute("SELECT min(ingested_at_utc) FROM ingested_lines").fetchone()[0]
    older = db.execute("SELECT count(*) FROM ingested_lines WHERE ingested_at_utc < ?",
                       ((now - timedelta(days=7)).isoformat(),)).fetchone()[0]
    assert older == 0 and left >= (now - timedelta(days=7, minutes=1)).isoformat()
    assert db.execute("SELECT count(*) FROM ingested_lines").fetchone()[0] == 13  # ages 6.5 .. 0.5 days


def test_line_hashes_older_than_the_window_are_pruned(db):
    old = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    new = datetime.now(timezone.utc).isoformat()
    db.execute("INSERT INTO ingested_lines(server_name, line_sha1, ingested_at_utc) VALUES('s','a',?)", (old,))
    db.execute("INSERT INTO ingested_lines(server_name, line_sha1, ingested_at_utc) VALUES('s','b',?)", (new,))
    db.commit()
    assert prune_dedup(db, 0) == 0
    assert prune_dedup(db, 7) == 1
    assert [r[0] for r in db.execute("SELECT line_sha1 FROM ingested_lines").fetchall()] == ["b"]


def test_the_postgres_schema_creates_the_totals_table():
    # SQLite runs the schema as one script; PostgreSQL runs it statement by statement, and a
    # statement with a comment above it was dropped there (own_traffic_daily, 2026-11-01).
    from skopos.db import POSTGRES_SCHEMA
    from skopos.db_dialect import split_sql_script

    statements = split_sql_script(POSTGRES_SCHEMA)
    assert any(s.startswith("CREATE TABLE IF NOT EXISTS own_traffic_daily") for s in statements)
    assert split_sql_script("-- only a comment\n;\n-- a note\nSELECT 1;") == ["SELECT 1"]


def test_the_api_applies_retention_where_nodes_push(tmp_path, monkeypatch):
    """metis runs only the API and the dashboard; its nodes push, so no collector cycle ever pruned
    there and SKOPOS_DEDUP_RETENTION_DAYS did nothing (2026-11-02). The API now does the pass."""
    import api_server

    for name in ("SKOPOS_DATABASE_URL", "SKOPOS_IP_ANONYMIZE", "SKOPOS_STORE_RAW_LINES"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "skopos.yml"
    path.write_text(
        f"db_path: {tmp_path / 's.sqlite3'}\nhttp_retention_days: 90\nservers:\n"
        "  - name: pushed\n    source: ssh_nginx_access_log\n    transport: agent-push\n"
        "    address: 9.9.9.9\n    nginx: {access_log_path: /var/log/nginx/access.log}\n"
    )
    monkeypatch.setenv("SKOPOS_CONFIG_PATH", str(path))
    monkeypatch.setenv("SKOPOS_DEDUP_RETENTION_DAYS", "7")
    con = connect(str(tmp_path / "s.sqlite3"))
    init_db(con)
    now = datetime.now(timezone.utc)
    for i, age in enumerate((9, 8, 1)):
        con.execute("INSERT INTO ingested_lines(server_name, line_sha1, ingested_at_utc) VALUES('pushed',?,?)",
                    (f"h{i}", (now - timedelta(days=age)).isoformat()))
    for age in (120, 10):
        stamp = (now - timedelta(days=age)).isoformat()
        con.execute("INSERT INTO http_requests(server_name, ts_utc, line_raw, ingested_at_utc) VALUES('pushed',?,'x',?)",
                    (stamp, stamp))
    for age in (120, 10):  # a container's log line, which carries no time
        con.execute("INSERT INTO http_requests(server_name, ts_utc, line_raw, ingested_at_utc) VALUES('pushed',NULL,'x',?)",
                    ((now - timedelta(days=age)).isoformat(),))
    con.commit()
    _knocks(con, now)

    assert api_server._apply_retention() == (2, 2, 2)
    assert {r[0] for r in con.execute("SELECT line_sha1 FROM port_knock_events").fetchall()} == {"new", "undated-new"}
    assert con.execute("SELECT count(*) FROM ingested_lines").fetchone()[0] == 1
    assert con.execute("SELECT count(*) FROM http_requests").fetchone()[0] == 2
    assert api_server._apply_retention() == (0, 0, 0)

    monkeypatch.setenv("SKOPOS_DEDUP_RETENTION_DAYS", "0")
    path.write_text(path.read_text().replace("http_retention_days: 90", "http_retention_days: 0"))
    assert api_server._apply_retention() == (0, 0, 0)


def _knocks(con, now):
    """Refused connection attempts, dated and undated, on both sides of 90 days."""
    init_security_db(con)
    for name, seen, stored in (("old", 91, 91), ("new", 89, 89), ("undated-old", None, 91), ("undated-new", None, 1)):
        con.execute(
            "INSERT INTO port_knock_events(server_name, remote_addr, event_type, ts_utc, line_raw, line_sha1, ingested_at_utc)"
            " VALUES('pushed', '8.8.8.8', 'ufw_block', ?, 'x', ?, ?)",
            (seen and (now - timedelta(days=seen)).isoformat(), name, (now - timedelta(days=stored)).isoformat()))
    con.commit()


def test_a_collect_cycle_drops_old_connection_attempts_too(db, tmp_path):
    from skopos.collector import collect_once

    path = tmp_path / "c.yml"
    path.write_text(
        f"db_path: {tmp_path / 't.sqlite3'}\nservers:\n"
        "  - name: pushed\n    source: ssh_nginx_access_log\n    transport: agent-push\n"
        "    address: 9.9.9.9\n    nginx: {access_log_path: /var/log/nginx/access.log}\n")
    _knocks(db, datetime.now(timezone.utc))
    collect_once(load_config(str(path)))
    assert db.execute("SELECT count(*) FROM port_knock_events").fetchone()[0] == 2


def test_pruning_reads_rows_by_name_as_postgres_returns_them(db):
    """psycopg's dict_row has no positions: `first[1]` raised KeyError on every Postgres pass."""
    db.connection.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
    now = datetime.now(timezone.utc)
    for i, age in enumerate((9, 8, 1)):
        db.execute("INSERT INTO ingested_lines(server_name, line_sha1, ingested_at_utc) VALUES('s',?,?)",
                   (f"h{i}", (now - timedelta(days=age)).isoformat()))
    db.commit()
    assert prune_dedup(db, 7) == 2
    assert db.execute("SELECT count(*) AS n FROM ingested_lines").fetchone()["n"] == 1
