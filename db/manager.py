import sqlite3
import json
from typing import Optional

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    role_key    TEXT NOT NULL,
    role_claude TEXT NOT NULL,
    role_codex  TEXT NOT NULL,
    meta        TEXT,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS questions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id        TEXT    NOT NULL REFERENCES sessions(id),
    question          TEXT    NOT NULL,
    first_agent       TEXT    NOT NULL,
    max_iterations    INTEGER NOT NULL,
    tools_mode        TEXT    NOT NULL DEFAULT 'suggest-only',
    resolved          INTEGER          DEFAULT 0,
    claude_session_id TEXT,
    codex_session_id  TEXT,
    created_at        DATETIME         DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS messages (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT    NOT NULL REFERENCES sessions(id),
    question_id    INTEGER NOT NULL REFERENCES questions(id),
    iteration      INTEGER NOT NULL,
    agent          TEXT    NOT NULL,
    content        TEXT    NOT NULL,
    raw_size       INTEGER          DEFAULT 0,
    tokens_in      INTEGER          DEFAULT 0,
    tokens_out     INTEGER          DEFAULT 0,
    cost_usd       REAL             DEFAULT 0.0,
    consensus_flag INTEGER          DEFAULT 0,
    created_at     DATETIME         DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_messages_session_question
    ON messages(session_id, question_id, iteration);

CREATE INDEX IF NOT EXISTS idx_questions_session
    ON questions(session_id, created_at);
"""


class DBManager:
    def __init__(self, db_path: str = "consensus.db"):
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_pragmas()
        self._init_schema()

    def _init_pragmas(self) -> None:
        # Foreign key enforcement — disabled by default in SQLite.
        self.conn.execute("PRAGMA foreign_keys = ON")
        # WAL mode — better concurrent performance.
        # Not all VFS support it; check return value, don't crash.
        result = self.conn.execute("PRAGMA journal_mode=WAL").fetchone()
        # result[0] will be "wal" on success, "delete" or other on failure — acceptable.
        # Prevent "database is locked" under concurrent writes.
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.commit()

    def _init_schema(self) -> None:
        # executescript() issues an implicit COMMIT before running,
        # but explicit commit() here documents intent clearly.
        self.conn.executescript(_SCHEMA_SQL)
        self.conn.commit()
        # Safe migration for existing DBs — ignore if columns already exist.
        for col in ("claude_session_id", "codex_session_id"):
            try:
                self.conn.execute(f"ALTER TABLE questions ADD COLUMN {col} TEXT")
                self.conn.commit()
            except Exception:
                pass
        # Migration for existing DBs — messages table new columns
        for col_def in (
            "raw_size        INTEGER DEFAULT 0",
            "tokens_in       INTEGER DEFAULT 0",
            "tokens_out      INTEGER DEFAULT 0",
            "cost_usd        REAL    DEFAULT 0.0",
            "consensus_flag  INTEGER DEFAULT 0",
        ):
            try:
                self.conn.execute(f"ALTER TABLE messages ADD COLUMN {col_def}")
                self.conn.commit()
            except Exception:
                pass

    def create_session(
        self,
        session_id: str,
        name: str,
        role_key: str,
        role_claude: str,
        role_codex: str,
        meta: Optional[dict] = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO sessions (id, name, role_key, role_claude, role_codex, meta) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, name, role_key, role_claude, role_codex,
             json.dumps(meta) if meta else None),
        )
        self.conn.commit()

    def list_sessions(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, name, role_key, created_at FROM sessions ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_session(self, session_id: str) -> dict:
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not row:
            raise ValueError(f"Session not found: {session_id}")
        return dict(row)

    def save_question(
        self,
        session_id: str,
        question: str,
        first_agent: str,
        max_iterations: int,
        tools_mode: str = "suggest-only",
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO questions "
            "(session_id, question, first_agent, max_iterations, tools_mode) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, question, first_agent, max_iterations, tools_mode),
        )
        self.conn.commit()
        return cur.lastrowid

    def update_session_id(self, question_id: int, agent: str, session_id: str) -> None:
        # Explicit allowlist: column name is interpolated into SQL (SQLite does not
        # support parameterised column names), so we must validate before use.
        _ALLOWED = {"claude": "claude_session_id", "codex": "codex_session_id"}
        if agent not in _ALLOWED:
            raise ValueError(f"update_session_id: unknown agent {agent!r}")
        col = _ALLOWED[agent]
        self.conn.execute(
            f"UPDATE questions SET {col} = ? WHERE id = ?",
            (session_id, question_id),
        )
        self.conn.commit()

    def get_session_ids(self, question_id: int) -> dict:
        row = self.conn.execute(
            "SELECT claude_session_id, codex_session_id FROM questions WHERE id = ?",
            (question_id,),
        ).fetchone()
        return dict(row) if row else {"claude_session_id": None, "codex_session_id": None}

    def resolve_question(self, question_id: int) -> None:
        self.conn.execute(
            "UPDATE questions SET resolved = 1 WHERE id = ?", (question_id,)
        )
        self.conn.commit()

    def get_question(self, question_id: int) -> dict | None:
        """Return a single question row by ID, or None if not found."""
        row = self.conn.execute(
            "SELECT * FROM questions WHERE id = ?",
            (question_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_last_message(self, question_id: int) -> dict | None:
        """Return the most recent non-synthetic message for a question, or None.

        Synthetic records ([PARTIAL...] and [EMPTY RESPONSE...]) are excluded so
        that a resume after a runner failure starts from the last real agent turn,
        not from a garbage error-placeholder that would corrupt the peer handoff.
        """
        row = self.conn.execute(
            "SELECT iteration, agent, content, consensus_flag "
            "FROM messages WHERE question_id = ? "
            "AND content NOT LIKE '[PARTIAL%' "
            "AND content NOT LIKE '[EMPTY RESPONSE%' "
            "ORDER BY id DESC LIMIT 1",
            (question_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_messages_for_iteration(
        self, question_id: int, iteration: int
    ) -> list[dict]:
        """Возвращает реальные (не синтетические) сообщения конкретной итерации вопроса.

        Синтетические записи ([PARTIAL...] и [EMPTY RESPONSE...]) исключаются,
        чтобы проверка полноты итерации при resume не ломалась из-за
        дополнительных строк от упавших агентов.
        """
        rows = self.conn.execute(
            "SELECT agent, content, consensus_flag "
            "FROM messages WHERE question_id = ? AND iteration = ? "
            "AND content NOT LIKE '[PARTIAL%' "
            "AND content NOT LIKE '[EMPTY RESPONSE%' "
            "ORDER BY id ASC",
            (question_id, iteration),
        ).fetchall()
        return [dict(r) for r in rows]

    def save_message(
        self,
        session_id: str,
        question_id: int,
        iteration: int,
        agent: str,
        content: str,
        consensus_flag: int,
        raw_size: int = 0,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: "float | None" = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO messages "
            "(session_id, question_id, iteration, agent, content, "
            "raw_size, tokens_in, tokens_out, cost_usd, consensus_flag) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, question_id, iteration, agent, content,
             raw_size, tokens_in, tokens_out, cost_usd, consensus_flag),
        )
        self.conn.commit()

    def get_recent_context(
        self, session_id: str, question_id: int, limit: int = 6
    ) -> list[dict]:
        # Exclude synthetic error messages so agents are never confused by
        # "[PARTIAL — runner failed]" or "[EMPTY RESPONSE …]" entries in history.
        rows = self.conn.execute(
            "SELECT agent, content, iteration FROM messages "
            "WHERE session_id = ? AND question_id = ? "
            "AND content NOT LIKE '[PARTIAL%' "
            "AND content NOT LIKE '[EMPTY RESPONSE%' "
            "ORDER BY id DESC LIMIT ?",
            (session_id, question_id, limit),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_question_history(self, session_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, question, first_agent, max_iterations, tools_mode, "
            "resolved, created_at "
            "FROM questions WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
