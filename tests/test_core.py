"""Basic integration tests for Coortx Core."""
import json
import os
import sqlite3
import tempfile
import time

import pytest

# Set up isolated test data directory before importing modules
_TEST_DIR = tempfile.mkdtemp(prefix="coortx-test-")
os.environ["COORTX_DATA_DIR"] = _TEST_DIR


class TestEventLedger:
    """Test the event ledger can store and query events."""

    def setup_method(self):
        self.db_path = os.path.join(_TEST_DIR, "coortx.db")
        os.makedirs(os.path.join(_TEST_DIR, "sessions"), exist_ok=True)
        os.makedirs(os.path.join(_TEST_DIR, "telemetry", "screens"), exist_ok=True)
        os.makedirs(os.path.join(_TEST_DIR, "logs"), exist_ok=True)

        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                source TEXT NOT NULL,
                event_type TEXT,
                entity_type TEXT,
                entity_id TEXT,
                project TEXT,
                desktop TEXT,
                title TEXT,
                summary TEXT,
                raw_json TEXT
            )
        """)
        conn.commit()
        conn.close()

    def test_insert_and_query_event(self):
        conn = sqlite3.connect(self.db_path)
        now = time.time()
        conn.execute(
            "INSERT INTO events (timestamp, source, event_type, title, desktop) VALUES (?, ?, ?, ?, ?)",
            (now, "window", "focus_change", "VS Code — main.py", "1"),
        )
        conn.commit()

        row = conn.execute("SELECT * FROM events WHERE source = 'window'").fetchone()
        assert row is not None
        assert row[3] == "focus_change"  # event_type
        assert row[8] == "VS Code — main.py"  # title
        conn.close()

    def test_multiple_sources(self):
        conn = sqlite3.connect(self.db_path)
        now = time.time()
        events = [
            (now, "window", "focus_change", "Terminal — zsh", "1"),
            (now + 5, "terminal", "command_run", "git status", "1"),
            (now + 10, "browser", "url_visit", "stackoverflow.com — python sqlite", "2"),
            (now + 15, "window", "focus_change", "VS Code — api/server.py", "1"),
        ]
        conn.executemany(
            "INSERT INTO events (timestamp, source, event_type, title, desktop) VALUES (?, ?, ?, ?, ?)",
            events,
        )
        conn.commit()

        count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        assert count >= 4

        window_events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE source = 'window'"
        ).fetchone()[0]
        assert window_events >= 2
        conn.close()


class TestSearchIndex:
    """Test FTS5 search indexing."""

    def setup_method(self):
        self.search_db = os.path.join(_TEST_DIR, "search.db")
        conn = sqlite3.connect(self.search_db)
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS session_fts USING fts5(
                sid, title, content, source
            )
        """)
        conn.commit()
        conn.close()

    def test_fts5_insert_and_search(self):
        conn = sqlite3.connect(self.search_db)
        conn.execute(
            "INSERT INTO session_fts (sid, title, content, source) VALUES (?, ?, ?, ?)",
            ("abc123", "Debugging auth flow", "The OAuth token was expired and needed refresh logic", "coortx"),
        )
        conn.execute(
            "INSERT INTO session_fts (sid, title, content, source) VALUES (?, ?, ?, ?)",
            ("def456", "Database schema design", "Created users table with foreign keys to projects", "coortx"),
        )
        conn.commit()

        results = conn.execute(
            "SELECT sid, title FROM session_fts WHERE session_fts MATCH 'OAuth'",
        ).fetchall()
        assert len(results) == 1
        assert results[0][0] == "abc123"

        results = conn.execute(
            "SELECT sid, title FROM session_fts WHERE session_fts MATCH 'database'",
        ).fetchall()
        assert len(results) == 1
        assert results[0][0] == "def456"
        conn.close()

    def test_fts5_no_results(self):
        conn = sqlite3.connect(self.search_db)
        results = conn.execute(
            "SELECT sid FROM session_fts WHERE session_fts MATCH 'nonexistent_xyz'",
        ).fetchall()
        assert len(results) == 0
        conn.close()


class TestMemoryPackets:
    """Test memory packet creation and retrieval."""

    def setup_method(self):
        self.db_path = os.path.join(_TEST_DIR, "coortx.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS memory_packets (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at REAL NOT NULL,
                time_start REAL,
                time_end REAL,
                summary TEXT,
                windows_json TEXT,
                captures_json TEXT,
                sessions_json TEXT,
                commands_json TEXT,
                notes TEXT,
                sealed INTEGER DEFAULT 0
            )
        """)
        conn.commit()
        conn.close()

    def test_create_packet(self):
        conn = sqlite3.connect(self.db_path)
        now = time.time()
        packet_id = f"pkt_{int(now)}"

        conn.execute(
            """INSERT INTO memory_packets 
               (id, title, created_at, time_start, time_end, summary, notes, sealed)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (packet_id, "Auth debugging session", now, now - 3600, now,
             "Debugged OAuth refresh flow", "Check token expiry logic", 0),
        )
        conn.commit()

        row = conn.execute(
            "SELECT title, sealed FROM memory_packets WHERE id = ?", (packet_id,)
        ).fetchone()
        assert row[0] == "Auth debugging session"
        assert row[1] == 0
        conn.close()

    def test_seal_packet(self):
        conn = sqlite3.connect(self.db_path)
        now = time.time()
        packet_id = f"pkt_seal_{int(now)}"

        conn.execute(
            """INSERT INTO memory_packets 
               (id, title, created_at, sealed) VALUES (?, ?, ?, ?)""",
            (packet_id, "Test packet", now, 0),
        )
        conn.execute(
            "UPDATE memory_packets SET sealed = 1 WHERE id = ?", (packet_id,)
        )
        conn.commit()

        row = conn.execute(
            "SELECT sealed FROM memory_packets WHERE id = ?", (packet_id,)
        ).fetchone()
        assert row[0] == 1
        conn.close()


class TestFixtureData:
    """Verify fixture data is valid and loadable."""

    def test_demo_events_valid_jsonl(self):
        fixture_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "fixtures", "demo_events.jsonl"
        )
        if not os.path.exists(fixture_path):
            pytest.skip("Fixture file not found")

        count = 0
        with open(fixture_path) as f:
            for line in f:
                event = json.loads(line)
                assert "timestamp" in event
                assert "source" in event
                assert event["source"] in ("window", "browser", "terminal", "ai_session")
                count += 1
        assert count >= 50

    def test_demo_captures_valid_json(self):
        fixture_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "fixtures", "demo_captures.json"
        )
        if not os.path.exists(fixture_path):
            pytest.skip("Fixture file not found")

        with open(fixture_path) as f:
            captures = json.load(f)
        assert len(captures) >= 10
        for cap in captures:
            assert "timestamp" in cap
            assert "ocr_text" in cap

    def test_demo_memory_packet_valid(self):
        fixture_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "fixtures", "demo_memory_packet.json"
        )
        if not os.path.exists(fixture_path):
            pytest.skip("Fixture file not found")

        with open(fixture_path) as f:
            packet = json.load(f)
        assert "id" in packet
        assert "title" in packet
        assert "summary" in packet
        assert "time_range" in packet
