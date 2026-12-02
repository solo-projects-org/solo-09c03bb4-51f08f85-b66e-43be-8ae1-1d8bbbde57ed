"""SQLite 连接、表结构与事务。

写操作在单连接 + 显式 BEGIN IMMEDIATE 事务中完成：
考生记录与受影响的汇总在同一事务内提交，要么一起生效，要么整体回滚，
失败时保留原数据。WAL 模式保证更正期间读请求照常按已提交数据换算。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from collections.abc import Iterator

from .config import database_url

_write_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        database_url(),
        timeout=30.0,
        isolation_level=None,  # 事务由代码显式控制
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db() -> None:
    """幂等建表：CREATE TABLE IF NOT EXISTS，可在新库上重复调用。"""
    conn = _connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS examinees (
                exam_id       TEXT PRIMARY KEY,
                paper         TEXT NOT NULL CHECK (paper IN ('A', 'B')),
                total_score   INTEGER NOT NULL CHECK (total_score BETWEEN 0 AND 150),
                common_json   TEXT NOT NULL,
                group_key     TEXT NOT NULL,
                updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )
            """
        )
        # 汇总：卷型 × 公共题组 × 总分 -> 人数
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS score_summary (
                paper        TEXT NOT NULL CHECK (paper IN ('A', 'B')),
                group_key    TEXT NOT NULL,
                total_score  INTEGER NOT NULL CHECK (total_score BETWEEN 0 AND 150),
                headcount    INTEGER NOT NULL CHECK (headcount >= 0),
                PRIMARY KEY (paper, group_key, total_score)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_summary_paper_group "
            "ON score_summary(paper, group_key)"
        )
        # 题项核查摘要：指定一道公共题 q，按「总分 - 该题得分」的余分分层。
        # 每个 (题, 卷, 余分层) 存人数与该题得分合计，层内该题均分 = q_score_sum / headcount。
        # 由 POST /questions/{qid}/backfill 从 score_summary 回填；摘要开放后由
        # 成绩录入/更正事务同步维护（与考生记录、score_summary 同提交）。
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS question_check_summary (
                question_id  TEXT NOT NULL,
                paper        TEXT NOT NULL CHECK (paper IN ('A', 'B')),
                remainder    INTEGER NOT NULL,
                headcount    INTEGER NOT NULL CHECK (headcount > 0),
                q_score_sum  INTEGER NOT NULL CHECK (q_score_sum >= 0),
                PRIMARY KEY (question_id, paper, remainder)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_qcs_question "
            "ON question_check_summary(question_id)"
        )
        # 回填状态：存在 status='ready' 行即表示该题摘要已回填并开放查询，
        # 且与当时已提交成绩一致；回填事务与数据重建在同一事务内提交。
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS question_check_state (
                question_id      TEXT PRIMARY KEY,
                status           TEXT NOT NULL CHECK (status = 'ready'),
                backfilled_at    TEXT NOT NULL,
                strata_count     INTEGER NOT NULL DEFAULT 0,
                total_headcount  INTEGER NOT NULL DEFAULT 0,
                updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )
            """
        )
    finally:
        conn.close()


def get_read_conn() -> sqlite3.Connection:
    """只读连接：每次请求独立连接，只看到已提交的数据。"""
    return _connect()


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """串行化的写事务，BEGIN IMMEDIATE 立即拿写锁。"""
    with _write_lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
