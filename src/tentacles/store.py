"""SQLite storage. Schema versions are tracked with PRAGMA user_version; each
entry in MIGRATIONS upgrades the schema by one version."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from time import monotonic, sleep
from dataclasses import dataclass, field
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

from tentacles.dedup import split_similar
from tentacles.diagnostics import DiagnosticEvent, FailedTargetRef, RunErrorDetail, RunErrorRecord
from tentacles.models import (CONTENT_UNITS, SUMMARY_UNITS, Item, ItemObservation, LinkDisposition,
                              item_id, normalize_url)
from tentacles.text import truncate_content_units
from tentacles.errors import Conflict, TentaclesError
from tentacles.personas.models import FeedbackView, PersonaEdit, PersonaView, edit_keywords, keywords
from tentacles.timeutil import from_iso, to_iso, to_utc, utcnow
from tentacles.tasks import Claim, Task, TaskState
from tentacles.pipelines.models import Evaluation, PipelineQuery, ReportDraft, ReportView
from tentacles.pipelines.report_path import new_report_location

log = logging.getLogger(__name__)


URL_CACHE_MAX_TITLE_CHARS = 500
URL_CACHE_MAX_TEXT_CHARS = 20000
URL_CACHE_MAX_CONTENT_TYPE_CHARS = 120
URL_CACHE_MAX_ERROR_CHARS = 500
UrlCacheStatus = Literal['ok', 'empty', 'error']


@dataclass(frozen=True)
class UrlCacheRecord:
    """Typed record shared across URL fetchers and Store's `url_fetch_cache` table."""

    normalized_url: str
    url: str
    final_url: str
    status: UrlCacheStatus
    http_status: int | None
    content_type: str
    title: str
    text: str
    error: str | None
    fetched_at: datetime

    def bounded(self) -> 'UrlCacheRecord':
        return UrlCacheRecord(
            normalized_url=self.normalized_url,
            url=self.url.strip(),
            final_url=self.final_url,
            status=self.status,
            http_status=self.http_status,
            content_type=self.content_type[:URL_CACHE_MAX_CONTENT_TYPE_CHARS],
            title=self.title[:URL_CACHE_MAX_TITLE_CHARS],
            text=self.text[:URL_CACHE_MAX_TEXT_CHARS],
            error=self.error[:URL_CACHE_MAX_ERROR_CHARS] if self.error is not None else None,
            fetched_at=to_utc(self.fetched_at),
        )


@dataclass
class SourceState:
    source_id: str
    cursor: dict[str, Any] = field(default_factory=dict)
    last_fetch_at: datetime | None = None
    last_status: str | None = None
    last_error: str | None = None
    total_items: int = 0


@dataclass
class RunRecord:
    id: int
    kind: str
    target: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    stats: dict[str, Any]
    cost: float | None
    error: str | None


@dataclass
class ItemQuery:
    source_ids: list[str] | None = None
    kinds: list[str] | None = None
    since: datetime | None = None
    until: datetime | None = None
    search: str | None = None
    limit: int = 50
    offset: int = 0
    pipeline_id: str | None = None
    # --persona 在 Service 中解析成使用该画像的 pipeline 集合
    pipeline_ids: list[str] | None = None
    passed: bool | None = None
    min_score: float | None = None
    topic: str | None = None
    # relevance 只在带 search 时改变排序：FTS5 命中按 BM25，纯短词查询按标题命中优先
    sort: Literal['time', 'relevance'] = 'time'


@dataclass(frozen=True)
class ItemHit:
    """一条列出的条目，附带检索时才有的相关性排名分与命中摘录。"""

    item: Item
    evaluation: Evaluation | None
    bm25_rank: float | None = None
    snippet: str = ''
    # Read-implementation metadata, never part of ItemView/ItemSearchView JSON.
    _order_rank: float = field(default=0.0, repr=False, compare=False)

    @property
    def order_key(self) -> tuple[float, timedelta, str]:
        """The SQL order carried across database reads, without reinterpreting a query."""
        when = self.item.published or self.item.fetched_at
        return self._order_rank, datetime.min.replace(tzinfo=when.tzinfo) - when, self.item.id


@dataclass(frozen=True)
class ArchiveCopy:
    """一条待迁入冷归档库的条目及其对应评估。"""

    item: Item
    evaluations: tuple[Evaluation, ...] = ()


@dataclass(frozen=True)
class ArchiveExemptions:
    """早于截止时间但因活跃关联而豁免归档的条目数；三个原因互不重叠。"""

    recent_activity: int = 0
    active_feedback: int = 0
    unresolved_errors: int = 0


@dataclass(frozen=True)
class DatabaseStats:
    """一个数据库的体积无关计数：schema 版本、各表行数与条目时间范围。"""

    schema_version: int
    tables: dict[str, int]
    fts_indexed_rows: int
    oldest_item_at: datetime | None
    newest_item_at: datetime | None


@dataclass
class RunErrorQuery:
    """Filters over the diagnostics ledger, newest first."""

    unresolved: bool = False
    source_id: str | None = None
    pipeline_id: str | None = None
    phase: str | None = None
    error_code: str | None = None
    run_id: int | None = None
    since: datetime | None = None
    until: datetime | None = None
    limit: int = 50
    offset: int = 0


_V1 = """
CREATE TABLE items (
    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, kind TEXT NOT NULL, external_id TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, author TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', published TEXT,
    fetched_at TEXT NOT NULL, fingerprint TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}',
    UNIQUE (source_id, external_id)
);
CREATE INDEX idx_items_url ON items (url) WHERE url != '';
CREATE INDEX idx_items_fp ON items (fingerprint);
CREATE INDEX idx_items_time ON items (COALESCE(published, fetched_at));
CREATE INDEX idx_items_fetched ON items (fetched_at);
CREATE TABLE source_state (
    source_id TEXT PRIMARY KEY, cursor TEXT NOT NULL DEFAULT '{}', last_fetch_at TEXT,
    last_status TEXT, last_error TEXT, total_items INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, target TEXT NOT NULL,
    status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
    stats TEXT NOT NULL DEFAULT '{}', cost REAL, error TEXT
);
"""


# 旧版 feeds.yaml 中的中文源名 -> 新配置里的信息源 id
_LEGACY_SOURCE_IDS = {"少数派": "sspai", "BBC中文": "bbc-zh", "界面新闻": "jiemian"}


def _migrate_v1(conn: sqlite3.Connection) -> None:
    for stmt in filter(str.strip, _V1.split(";")):
        conn.execute(stmt)
    legacy = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'articles'").fetchone()
    if not legacy:
        return
    # 旧版 RSS 文章表一次性导入为条目；旧表保留不删
    for r in conn.execute("SELECT url, source, title, summary, published, fetched_at, fingerprint "
                          "FROM articles").fetchall():
        source_id = _LEGACY_SOURCE_IDS.get(r[1], r[1])
        conn.execute(
            "INSERT OR IGNORE INTO items (id, source_id, kind, external_id, url, title, summary,"
            " published, fetched_at, fingerprint) VALUES (?, ?, 'rss', ?, ?, ?, ?, ?, ?, ?)",
            (item_id(source_id, r[0]), source_id, r[0], r[0], r[2], r[3] or "",
             _legacy_time(r[4]), _legacy_time(r[5]), r[6]),
        )
    conn.execute("INSERT INTO source_state (source_id, total_items)"
                 " SELECT source_id, COUNT(*) FROM items GROUP BY source_id")


def _legacy_time(s: str | None) -> str | None:
    return to_iso(from_iso(s)) if s else None


def _migrate_v2(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE suppressed_items (source_id TEXT NOT NULL, external_id TEXT NOT NULL,"
                 " PRIMARY KEY (source_id, external_id))")
    # Older skeleton builds kept a bounded list in each source's cursor.
    for row in conn.execute("SELECT source_id, cursor FROM source_state").fetchall():
        cursor = json.loads(row[1])
        suppressed = cursor.pop("_suppressed", [])
        conn.executemany("INSERT OR IGNORE INTO suppressed_items VALUES (?, ?)",
                         [(row[0], external_id) for external_id in suppressed])
        conn.execute("UPDATE source_state SET cursor = ?, total_items ="
                     " (SELECT COUNT(*) FROM items WHERE source_id = ?) WHERE source_id = ?",
                     (json.dumps(cursor, ensure_ascii=False), row[0], row[0]))


def _migrate_v3(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE task_state (
        kind TEXT NOT NULL, target TEXT NOT NULL, first_seen_at TEXT NOT NULL,
        last_run_at TEXT, last_status TEXT, last_error TEXT, token TEXT,
        lease_until TEXT, started_at TEXT, run_id INTEGER,
        PRIMARY KEY (kind, target)
    )""")


def _migrate_v4(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE persona_versions (
        name TEXT NOT NULL, version INTEGER NOT NULL, profile TEXT NOT NULL,
        tags TEXT NOT NULL, include_keywords TEXT NOT NULL, exclude_keywords TEXT NOT NULL,
        source TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL,
        tag_status TEXT NOT NULL, tag_error TEXT, PRIMARY KEY (name, version)
    )""")


def _migrate_v5(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE evaluations (
        pipeline_id TEXT NOT NULL, item_id TEXT NOT NULL, persona_version INTEGER NOT NULL,
        passed INTEGER NOT NULL, score REAL NOT NULL, tags TEXT NOT NULL, reason TEXT NOT NULL,
        stage TEXT NOT NULL, stage_scores TEXT NOT NULL, evaluated_at TEXT NOT NULL, reported_at TEXT,
        PRIMARY KEY (pipeline_id, item_id, persona_version)
    )""")
    conn.execute('CREATE INDEX idx_evaluations_pending ON evaluations'
                 ' (pipeline_id, persona_version, passed, reported_at, score DESC)')
    conn.execute("""CREATE TABLE reports (
        id TEXT PRIMARY KEY, pipeline_id TEXT NOT NULL, persona_version INTEGER NOT NULL,
        kind TEXT NOT NULL, title TEXT NOT NULL, markdown TEXT NOT NULL, item_ids TEXT NOT NULL,
        model TEXT, usage TEXT NOT NULL, cost REAL, path TEXT NOT NULL, created_at TEXT NOT NULL
    )""")
    conn.execute('CREATE INDEX idx_reports_time ON reports (created_at DESC, id DESC)')
    conn.execute('CREATE INDEX idx_reports_pipeline ON reports (pipeline_id, created_at DESC, id DESC)')


def _migrate_v6(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE pipeline_consumption (
        pipeline_id TEXT NOT NULL, item_id TEXT NOT NULL, consumed_at TEXT NOT NULL,
        report_id TEXT, PRIMARY KEY (pipeline_id, item_id)
    )""")
    conn.execute('INSERT INTO pipeline_consumption (pipeline_id, item_id, consumed_at)'
                 ' SELECT pipeline_id, item_id, MIN(reported_at) FROM evaluations'
                 ' WHERE reported_at IS NOT NULL GROUP BY pipeline_id, item_id')
    # A pre-ledger explicit re-evaluation may have deleted its reported marker.
    # Reports still contain the immutable material IDs, so recover those too.
    for row in conn.execute('SELECT id, pipeline_id, item_ids, created_at FROM reports'
                            ' ORDER BY created_at, id').fetchall():
        for item_id in json.loads(row['item_ids']):
            conn.execute('INSERT INTO pipeline_consumption VALUES (?, ?, ?, ?)'
                ' ON CONFLICT (pipeline_id, item_id) DO UPDATE SET'
                ' consumed_at = MIN(consumed_at, excluded.consumed_at),'
                ' report_id = COALESCE(report_id, excluded.report_id)',
                (row['pipeline_id'], item_id, row['created_at'], row['id']))
    conn.execute('UPDATE evaluations SET reported_at = (SELECT consumed_at FROM pipeline_consumption c'
                 ' WHERE c.pipeline_id = evaluations.pipeline_id AND c.item_id = evaluations.item_id)'
                 ' WHERE EXISTS (SELECT 1 FROM pipeline_consumption c WHERE c.pipeline_id = evaluations.pipeline_id'
                 ' AND c.item_id = evaluations.item_id)')


def _migrate_v7(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE pipeline_schedule_state (
        kind TEXT NOT NULL CHECK (kind IN ('filter', 'pipeline')), target TEXT NOT NULL,
        active INTEGER NOT NULL CHECK (active IN (0, 1)), PRIMARY KEY (kind, target)
    )""")


def _migrate_v8(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE feedback (
        id INTEGER PRIMARY KEY, item_id TEXT NOT NULL, persona TEXT NOT NULL,
        rating INTEGER NOT NULL CHECK (rating IN (-1, 1)), note TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""")
    conn.execute('CREATE INDEX feedback_persona_time ON feedback (persona, created_at, id)')


def _migrate_v9(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE items ADD COLUMN identity_policy TEXT NOT NULL DEFAULT 'standard'"
                 " CHECK (identity_policy IN ('standard', 'revision'))")
    conn.execute("CREATE INDEX idx_items_article_url ON items (url)"
                 " WHERE url != '' AND identity_policy = 'standard'")
    conn.execute("CREATE INDEX idx_items_article_fp ON items (fingerprint)"
                 " WHERE kind != 'email' AND identity_policy = 'standard'")


def _migrate_v10(conn: sqlite3.Connection) -> None:
    # The cursor is only a 500-id cache; observations survive eviction and
    # article deduplication, so old links never trigger detail downloads again.
    conn.execute("""CREATE TABLE source_seen_ids (
        source_id TEXT NOT NULL, external_id TEXT NOT NULL,
        PRIMARY KEY (source_id, external_id)
    )""")


def _migrate_v11(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE task_schedule_state (
        kind TEXT NOT NULL, target TEXT NOT NULL,
        active INTEGER NOT NULL CHECK (active IN (0, 1)), PRIMARY KEY (kind, target)
    )""")
    conn.execute('INSERT INTO task_schedule_state SELECT * FROM pipeline_schedule_state')
    # Fetch enrollment previously had no activation flag. Preserve its anchor
    # on upgrade; the next config registration records actual enablement.
    conn.execute("INSERT INTO task_schedule_state SELECT kind, target, 1 FROM task_state WHERE kind = 'fetch'")
    conn.execute('DROP TABLE pipeline_schedule_state')


def _migrate_v12(conn: sqlite3.Connection) -> None:
    conn.execute('ALTER TABLE items ADD COLUMN updated_at TEXT')
    conn.execute('ALTER TABLE items ADD COLUMN content_revision INTEGER NOT NULL DEFAULT 1 CHECK (content_revision >= 1)')
    conn.execute('ALTER TABLE evaluations ADD COLUMN input_revision INTEGER NOT NULL DEFAULT 1 CHECK (input_revision >= 1)')
    conn.execute('CREATE INDEX idx_items_activity ON items (COALESCE(updated_at, fetched_at))')
    conn.execute('CREATE INDEX idx_items_source_activity ON items (source_id, COALESCE(updated_at, fetched_at))')


def _migrate_v13(conn: sqlite3.Connection) -> None:
    # Alternative source identities point at the original Item, never replace
    # its external_id or retain historical content.
    conn.execute("""CREATE TABLE source_item_aliases (
        source_id TEXT NOT NULL, external_id TEXT NOT NULL, item_id TEXT NOT NULL REFERENCES items(id),
        PRIMARY KEY (source_id, external_id)
    )""")


def _migrate_v14(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE items ADD COLUMN page_url TEXT NOT NULL DEFAULT ''")
    conn.execute('ALTER TABLE items ADD COLUMN content_truncated INTEGER NOT NULL DEFAULT 0')
    conn.execute("ALTER TABLE evaluations ADD COLUMN match_points TEXT NOT NULL DEFAULT '[]'")
    # 存量超长正文与摘要按同一单位规则回填，保证库内文本与文档上限一致。
    for row in conn.execute("SELECT id, summary, content FROM items").fetchall():
        content, _, truncated = truncate_content_units(row['content'], CONTENT_UNITS)
        summary = truncate_content_units(row['summary'], SUMMARY_UNITS)[0]
        if truncated or summary != row['summary']:
            conn.execute('UPDATE items SET content = ?, content_truncated = ?, summary = ? WHERE id = ?',
                         (content, int(truncated), summary, row['id']))


def _migrate_v15(conn: sqlite3.Connection) -> None:
    # The failure/cancel cleanup path writes this ledger in its own transaction,
    # so a run still records its failed targets when the business write never commits.
    conn.execute("""CREATE TABLE run_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        occurred_at TEXT NOT NULL,
        phase TEXT NOT NULL,
        severity TEXT NOT NULL DEFAULT 'error',
        source_id TEXT,
        pipeline_id TEXT,
        page_url TEXT,
        target_url TEXT,
        item_id TEXT,
        external_id TEXT,
        error_code TEXT NOT NULL,
        http_status INTEGER,
        exception_type TEXT,
        message TEXT NOT NULL,
        retryable INTEGER NOT NULL DEFAULT 1,
        resolved_at TEXT,
        debug_context TEXT NOT NULL DEFAULT '{}'
    )""")
    conn.execute('CREATE INDEX idx_run_errors_run ON run_errors (run_id)')
    conn.execute('CREATE INDEX idx_run_errors_unresolved ON run_errors (source_id, resolved_at, occurred_at DESC)')
    conn.execute('CREATE INDEX idx_run_errors_target ON run_errors (target_url)')


def _migrate_v16(conn: sqlite3.Connection) -> None:
    # 硬排除与软 exclude 分离：存量 persona 版本没有硬排除词。
    conn.execute("ALTER TABLE persona_versions ADD COLUMN hard_exclude TEXT NOT NULL DEFAULT '[]'")


def _migrate_v17(conn: sqlite3.Connection) -> None:
    # 外部内容 FTS5 表：只存倒排索引，正文仍留在 items，触发器保证任何写入路径都同步。
    conn.execute("""CREATE VIRTUAL TABLE items_fts USING fts5(
        title, summary, author, content,
        content='items', content_rowid='rowid', tokenize='trigram case_sensitive 0')""")
    conn.execute("""CREATE TRIGGER items_fts_ai AFTER INSERT ON items BEGIN
        INSERT INTO items_fts (rowid, title, summary, author, content)
        VALUES (new.rowid, new.title, new.summary, new.author, new.content);
    END""")
    conn.execute("""CREATE TRIGGER items_fts_ad AFTER DELETE ON items BEGIN
        INSERT INTO items_fts (items_fts, rowid, title, summary, author, content)
        VALUES ('delete', old.rowid, old.title, old.summary, old.author, old.content);
    END""")
    # `UPDATE OF` keeps metadata-only writes (meta, updated_at) off the index.
    conn.execute("""CREATE TRIGGER items_fts_au AFTER UPDATE OF title, summary, author, content ON items BEGIN
        INSERT INTO items_fts (items_fts, rowid, title, summary, author, content)
        VALUES ('delete', old.rowid, old.title, old.summary, old.author, old.content);
        INSERT INTO items_fts (rowid, title, summary, author, content)
        VALUES (new.rowid, new.title, new.summary, new.author, new.content);
    END""")
    conn.execute("INSERT INTO items_fts (items_fts) VALUES ('rebuild')")


def _migrate_v18(conn: sqlite3.Connection) -> None:
    # 条目迁入按年冷库后，热库永久保留最窄的身份墓碑，保证旧文不会被重新当成新条目。
    conn.execute("""CREATE TABLE archived_identities (
        source_id TEXT NOT NULL, external_id TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
        fingerprint TEXT NOT NULL DEFAULT '', archive_year INTEGER NOT NULL, archived_at TEXT NOT NULL,
        PRIMARY KEY (source_id, external_id)
    )""")
    conn.execute("CREATE INDEX idx_archived_identities_url ON archived_identities (url) WHERE url != ''")
    conn.execute('CREATE INDEX idx_archived_identities_fp ON archived_identities (fingerprint)'
                 " WHERE fingerprint != ''")


def _migrate_v19(conn: sqlite3.Connection) -> None:
    # 墓碑要按与热行相同的身份规则去重，因此记住原条目的 kind 与 identity_policy；
    # 旧库里的墓碑没有这两列，按最保守的 standard 加非 email 继续参与全部三条规则。
    conn.execute("ALTER TABLE archived_identities ADD COLUMN kind TEXT NOT NULL DEFAULT 'rss'")
    conn.execute("ALTER TABLE archived_identities ADD COLUMN identity_policy TEXT NOT NULL DEFAULT 'standard'")
    # 守卫条件进了查询，部分索引必须带同样的条件才能继续被选中
    conn.execute('DROP INDEX IF EXISTS idx_archived_identities_url')
    conn.execute("CREATE INDEX idx_archived_identities_url ON archived_identities (url)"
                 " WHERE url != '' AND identity_policy = 'standard'")
    conn.execute('DROP INDEX IF EXISTS idx_archived_identities_fp')
    conn.execute('CREATE INDEX idx_archived_identities_fp ON archived_identities (fingerprint)'
                 " WHERE fingerprint != '' AND identity_policy = 'standard' AND kind != 'email'")


def _migrate_v20(conn: sqlite3.Connection) -> None:
    # 轻量网页抓取缓存：Persona 演化按需补抓外链/原帖后复用，避免重复 dry-run 重复抓取。
    conn.execute("""CREATE TABLE url_fetch_cache (
        normalized_url TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        final_url TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (status IN ('ok', 'empty', 'error')),
        http_status INTEGER,
        content_type TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL DEFAULT '',
        error TEXT,
        fetched_at TEXT NOT NULL
    )""")
    conn.execute('CREATE INDEX idx_url_fetch_cache_time ON url_fetch_cache (fetched_at)')


MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [_migrate_v1, _migrate_v2, _migrate_v3, _migrate_v4, _migrate_v5, _migrate_v6, _migrate_v7, _migrate_v8, _migrate_v9, _migrate_v10, _migrate_v11, _migrate_v12, _migrate_v13, _migrate_v14, _migrate_v15, _migrate_v16, _migrate_v17, _migrate_v18, _migrate_v19, _migrate_v20]

_ITEM_COLUMNS = ("id, source_id, kind, external_id, url, page_url, title, author, summary, content,"
                 " content_truncated, published, fetched_at, fingerprint, meta, identity_policy,"
                 " updated_at, content_revision")
_EVAL_COLUMNS = ('pipeline_id', 'item_id', 'persona_version', 'passed', 'score', 'tags',
                 'reason', 'stage', 'stage_scores', 'evaluated_at', 'reported_at', 'input_revision',
                 'match_points')
_EVAL_PROJECTION = ', '.join(f'e.{column} AS eval_{column}' for column in _EVAL_COLUMNS)
_SORT_TIME = "COALESCE(published, fetched_at)"
_ACTIVITY_TIME = "COALESCE(updated_at, fetched_at)"
_CONTENT_FIELDS = ('title', 'summary', 'content', 'author', 'url', 'page_url', 'published')
# 参与全文检索的四列，顺序与 items_fts 的列一致
_SEARCH_COLUMNS = ('title', 'summary', 'author', 'content')
# trigram 分词器只索引 >= 3 个字符的片段，1–2 字词必须走原生列匹配
_FTS_MIN_CHARS = 3
# 标题 > 摘要 > 正文 > 作者
_FTS_WEIGHTS = '10.0, 3.0, 1.5, 2.0'
# 短词回退路径只需展示命中位置左右各 60 字
_SNIPPET_WINDOW = 60
# 与正文一样参与更新比较的元数据：邮件收件人影响摘要生成，全文哈希感知截断外更新
_CONTENT_META_FIELDS = ('to', 'cc', 'full_content_sha1')
# 单条 UPDATE 的参数上限远高于此；分块只是让超大批次不会碰到它
_RESOLVE_CHUNK = 400
_RUN_ERROR_COLUMNS = ("id, run_id, occurred_at, phase, severity, source_id, pipeline_id, page_url,"
                      " target_url, item_id, external_id, error_code, http_status, exception_type,"
                      " message, retryable, resolved_at")

# 精确关联某个 pipeline 当前最新 Persona 版本的评估
_PIPELINE_EVAL_JOIN = (
    ' JOIN evaluations e ON e.item_id = items.id AND e.pipeline_id = ?'
    ' AND e.input_revision = items.content_revision'
    ' AND e.persona_version = (SELECT MAX(n.persona_version) FROM evaluations n'
    ' WHERE n.pipeline_id = e.pipeline_id AND n.item_id = e.item_id)')
# 未指定 pipeline 时关联最新一次有效评估（可为空）
# 版本过滤发生在排名之前，否则最新一次评估失效会让条目丢掉全部评估
_LATEST_EVAL_JOIN = (
    ' LEFT JOIN (SELECT * FROM (SELECT e.*, ROW_NUMBER() OVER (PARTITION BY e.item_id'
    ' ORDER BY e.evaluated_at DESC, e.pipeline_id) AS eval_rank FROM evaluations e'
    ' JOIN items i ON i.id = e.item_id AND e.input_revision = i.content_revision'
    ' WHERE e.persona_version = (SELECT MAX(n.persona_version) FROM evaluations n'
    ' WHERE n.pipeline_id = e.pipeline_id AND n.item_id = e.item_id){scope})'
    ' WHERE eval_rank = 1) e ON e.item_id = items.id')
# 只把命中行放进子查询：外层才能同时拿到 BM25 排名分与摘录
_FTS_JOIN = (
    ' JOIN (SELECT rowid AS fts_rowid, bm25(items_fts, ' + _FTS_WEIGHTS + ') AS fts_rank,'
    " snippet(items_fts, -1, '[', ']', '...', 24) AS fts_snippet"
    ' FROM items_fts WHERE items_fts MATCH ?) fts ON fts.fts_rowid = items.rowid')

# 归档筛选：截止时间之外还要避开仍活跃的关联（参数顺序按 SQL 出现顺序）
_ARCHIVE_OLDER = 'COALESCE(published, fetched_at) < ?'
_ARCHIVE_ACTIVE = 'COALESCE(updated_at, fetched_at) >= ?'
_ARCHIVE_FEEDBACK = 'EXISTS (SELECT 1 FROM feedback f WHERE f.item_id = items.id AND f.created_at >= ?)'
_ARCHIVE_UNRESOLVED = ('EXISTS (SELECT 1 FROM run_errors e WHERE e.item_id = items.id'
                       ' AND e.resolved_at IS NULL)')
# 可安全归档：早于截止时间，且最近没有活动、没有活跃反馈、没有未决错误
_ARCHIVE_SAFE = (f'{_ARCHIVE_OLDER} AND NOT ({_ARCHIVE_ACTIVE})'
                 f' AND NOT ({_ARCHIVE_FEEDBACK}) AND NOT ({_ARCHIVE_UNRESOLVED})')
# 单条复查用同一组条件（不带截止时间），正文又变了就留在热库
_ARCHIVE_RECHECK = (f'NOT ({_ARCHIVE_ACTIVE}) AND NOT ({_ARCHIVE_FEEDBACK})'
                    f' AND NOT ({_ARCHIVE_UNRESOLVED})')
# storage status 报行数的表，以及冷库同样是这套 schema
_STATS_TABLES = ('items', 'evaluations', 'reports', 'runs', 'run_errors', 'archived_identities')


@dataclass(frozen=True)
class SearchPlan:
    """一个已解析的检索词串：可走倒排索引的长词项 + 只能逐列比较的短词项。"""

    phrases: tuple[str, ...] = ()
    shorts: tuple[str, ...] = ()

    @property
    def match(self) -> str | None:
        """FTS5 查询表达式；每个词项都括成短语，特殊字符因此不会变成语法。"""
        if not self.phrases:
            return None
        return ' AND '.join(_fts_phrase(phrase) for phrase in self.phrases)


@dataclass(frozen=True)
class ItemWriteResult:
    new_ids: list[str]
    updated: int
    dup: int


class Store:
    def __init__(self, path: str | Path, *, snapshot: bool = False, read_only: bool = False):
        if snapshot and read_only:
            raise ValueError('a snapshot store is writable in memory; read_only is for on-disk archives')
        self.path = Path(path)
        if not (snapshot or read_only):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        target = ':memory:' if snapshot else (
            self.path.resolve().as_uri() + '?mode=ro' if read_only else self.path)
        self._conn = sqlite3.connect(target, uri=read_only, check_same_thread=False)
        try:
            if snapshot and self.path.exists():
                # Copy through SQLite's backup API, including live WAL data. All
                # migrations/seeds/task initialization then affect memory only.
                deadline = monotonic() + 5

                def progress(status: int, remaining: int, total: int) -> None:
                    if monotonic() >= deadline:
                        raise sqlite3.OperationalError('database snapshot timeout')

                with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)) as source:
                    source.backup(self._conn, pages=256, progress=progress)
            self._conn.row_factory = sqlite3.Row
            self._conn.create_function("casefold", 1, str.casefold, deterministic=True)
            self._conn.execute("PRAGMA busy_timeout = 5000")
            if read_only:
                # 冷库只读打开：不换 WAL、不迁移，并让任何误写直接报错
                self._conn.execute("PRAGMA query_only = ON")
            else:
                self._enable_wal()
                self._migrate()
        except BaseException:
            self._conn.close()
            raise

    def _enable_wal(self) -> None:
        """Retry initial mode-switch races within a five-second IO budget.

        A transient lock upgrade can fail without invoking SQLite's busy handler.
        The monotonic resource budget is independent of the domain clock.
        """
        deadline = monotonic() + 5
        last_error: sqlite3.OperationalError | None = None
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                if last_error is not None:
                    raise last_error
                raise sqlite3.OperationalError('database initialization lock timeout')
            # A retry must not start another full five-second native wait.
            self._conn.execute(f'PRAGMA busy_timeout = {max(1, int(remaining * 1000))}')
            try:
                self._conn.execute('PRAGMA journal_mode = WAL')
            except sqlite3.OperationalError as exc:
                # Error names are available on newer Python; 3.10 needs text.
                name = str(getattr(exc, 'sqlite_errorname', '') or '')
                message = str(exc).casefold()
                transient = name.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED')) or 'locked' in message or 'busy' in message
                remaining = deadline - monotonic()
                if not transient or remaining <= 0:
                    raise
                last_error = exc
                sleep(min(0.01, remaining))
            else:
                self._conn.execute('PRAGMA busy_timeout = 5000')
                return

    def _migrate(self) -> None:
        """Each migration (DDL included) runs in one explicit transaction, so a
        failure leaves the schema at the previous version and is retryable."""
        with self._lock:
            while True:
                # IMMEDIATE 先拿写锁再读版本：多个进程同时打开新库时只有一个执行迁移
                self._conn.execute("BEGIN IMMEDIATE")
                version = self._conn.execute("PRAGMA user_version").fetchone()[0]
                if version >= len(MIGRATIONS):
                    self._conn.rollback()
                    return
                try:
                    MIGRATIONS[version](self._conn)
                    self._conn.execute(f"PRAGMA user_version = {version + 1}")
                except BaseException:
                    self._conn.rollback()
                    raise
                self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- pipeline evaluations ----------------------------------------------

    def filter_candidates(self, q: PipelineQuery, *, reevaluate: bool = False,
                          run_id: int | None = None) -> list[Item]:
        placeholders = ','.join('?' for _ in q.sources)
        with self._lock, self._conn:
            if reevaluate:
                assert run_id is not None
                self._conn.execute('BEGIN IMMEDIATE')
                self._require_running(run_id)
                self._conn.execute('DELETE FROM evaluations WHERE pipeline_id = ? AND persona_version = ?'
                    f' AND item_id IN (SELECT id FROM items WHERE source_id IN ({placeholders})'
                    f' AND {_ACTIVITY_TIME} >= ? AND {_ACTIVITY_TIME} <= ?)',
                    [q.pipeline_id, q.persona_version, *q.sources, to_iso(q.since), to_iso(q.until)])
            rows = self._conn.execute(
                f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id IN ({placeholders})"
                f" AND {_ACTIVITY_TIME} >= ? AND {_ACTIVITY_TIME} <= ? AND NOT EXISTS"
                " (SELECT 1 FROM evaluations e WHERE e.item_id = items.id AND e.pipeline_id = ?"
                f" AND e.persona_version = ? AND e.input_revision = items.content_revision)"
                f" ORDER BY {_ACTIVITY_TIME} DESC, id LIMIT ?",
                [*q.sources, to_iso(q.since), to_iso(q.until), q.pipeline_id, q.persona_version, q.limit]).fetchall()
        return [_row_to_item(row) for row in rows]

    @staticmethod
    def _pending_from(q: PipelineQuery) -> tuple[str, list[Any]]:
        placeholders = ','.join('?' for _ in q.sources)
        sql = (' FROM items i JOIN evaluations e ON e.item_id = i.id'
               f' WHERE e.pipeline_id = ? AND e.persona_version = ? AND i.source_id IN ({placeholders})'
               ' AND COALESCE(i.updated_at, i.fetched_at) >= ? AND COALESCE(i.updated_at, i.fetched_at) <= ?'
               ' AND e.input_revision = i.content_revision AND e.passed = 1 AND e.reported_at IS NULL'
               ' AND NOT EXISTS (SELECT 1 FROM pipeline_consumption c'
               ' WHERE c.pipeline_id = e.pipeline_id AND c.item_id = e.item_id)')
        return sql, [q.pipeline_id, q.persona_version, *q.sources, to_iso(q.since), to_iso(q.until)]

    def pending_items(self, q: PipelineQuery) -> list[tuple[Item, Evaluation]]:
        sql, args = self._pending_from(q)
        with self._lock:
            rows = self._conn.execute(f'SELECT i.*, {_EVAL_PROJECTION}' + sql +
                ' ORDER BY e.score DESC, COALESCE(i.updated_at, i.fetched_at) DESC, i.id LIMIT ?',
                [*args, q.limit]).fetchall()
        return [(_row_to_item(row), _row_to_evaluation(row, 'eval_')) for row in rows]

    def pending_count(self, q: PipelineQuery) -> int:
        sql, args = self._pending_from(q)
        with self._lock:
            return self._conn.execute('SELECT COUNT(*)' + sql, args).fetchone()[0]

    def pipeline_ids(self) -> set[str]:
        with self._lock:
            return {row[0] for row in self._conn.execute(
                'SELECT DISTINCT pipeline_id FROM evaluations UNION SELECT DISTINCT pipeline_id FROM reports'
                ' UNION SELECT DISTINCT pipeline_id FROM pipeline_consumption')}

    def _check_pending(self, evaluations: list[Evaluation]) -> None:
        for evaluation in evaluations:
            row = self._conn.execute(
                'SELECT * FROM evaluations WHERE pipeline_id = ? AND item_id = ? AND persona_version = ?'
                ' AND input_revision = (SELECT content_revision FROM items WHERE id = evaluations.item_id)'
                ' AND NOT EXISTS (SELECT 1 FROM pipeline_consumption c'
                ' WHERE c.pipeline_id = evaluations.pipeline_id AND c.item_id = evaluations.item_id)',
                (evaluation.pipeline_id, evaluation.item_id, evaluation.persona_version)).fetchone()
            if row is None or _row_to_evaluation(row) != evaluation or evaluation.reported_at is not None or not evaluation.passed:
                raise Conflict('evaluations changed while preparing the report')

    def _consume(self, evaluations: list[Evaluation], now: datetime, reports: list[ReportView]) -> None:
        report_ids = {item_id: report.id for report in reports for item_id in report.item_ids}
        self._conn.executemany('INSERT INTO pipeline_consumption VALUES (?, ?, ?, ?)',
            [(e.pipeline_id, e.item_id, to_iso(now), report_ids.get(e.item_id)) for e in evaluations])
        self._conn.executemany('UPDATE evaluations SET reported_at = ? WHERE pipeline_id = ? AND item_id = ?',
            [(to_iso(now), e.pipeline_id, e.item_id) for e in evaluations])

    def list_reports(self, pipeline_id: str | None, limit: int, offset: int) -> tuple[list[ReportView], int]:
        condition = 'pipeline_id = ?' if pipeline_id is not None else '1 = 1'
        args = [pipeline_id] if pipeline_id is not None else []
        with self._lock:
            total = self._conn.execute('SELECT COUNT(*) FROM reports WHERE ' + condition, args).fetchone()[0]
            rows = self._conn.execute('SELECT * FROM reports WHERE ' + condition +
                ' ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?', [*args, limit, offset]).fetchall()
        return [_row_to_report(row) for row in rows], total

    def get_report(self, report_id: str) -> ReportView | None:
        with self._lock:
            row = self._conn.execute('SELECT * FROM reports WHERE id = ?', (report_id,)).fetchone()
        return _row_to_report(row) if row else None

    def item_evaluations(self, item_id: str, pipeline_id: str | None = None) -> list[Evaluation]:
        where = 'e.item_id = ?'
        args = [item_id]
        if pipeline_id is not None:
            where += ' AND e.pipeline_id = ?'
            args.append(pipeline_id)
        with self._lock:
            rows = self._conn.execute(
                'SELECT e.* FROM evaluations e WHERE ' + where +
                ' AND e.persona_version = (SELECT MAX(newer.persona_version) FROM evaluations newer'
                ' WHERE newer.pipeline_id = e.pipeline_id AND newer.item_id = e.item_id)'
                ' ORDER BY e.pipeline_id', args).fetchall()
        return [_row_to_evaluation(row) for row in rows]

    def latest_evaluation(self, item_id: str) -> Evaluation | None:
        """The newest evaluation of the item's current content revision, if any."""
        with self._lock:
            row = self._conn.execute(
                'SELECT e.* FROM evaluations e JOIN items i ON i.id = e.item_id'
                ' WHERE e.item_id = ? AND e.input_revision = i.content_revision'
                ' AND e.persona_version = (SELECT MAX(n.persona_version) FROM evaluations n'
                ' WHERE n.pipeline_id = e.pipeline_id AND n.item_id = e.item_id)'
                ' ORDER BY e.evaluated_at DESC, e.pipeline_id LIMIT 1', (item_id,)).fetchone()
        return _row_to_evaluation(row) if row is not None else None

    def submit_feedback(self, item_id: str, persona: str, rating: int, note: str,
                        now: datetime) -> FeedbackView:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                'INSERT INTO feedback (item_id, persona, rating, note, created_at) VALUES (?, ?, ?, ?, ?)',
                (item_id, persona, rating, note, to_iso(now)))
            return FeedbackView.model_validate(dict(id=cursor.lastrowid, item_id=item_id, persona=persona,
                                                    rating=rating, note=note, created_at=to_utc(now)))

    def get_feedback(self, item_id: str, persona: str) -> FeedbackView | None:
        with self._lock:
            row = self._conn.execute(
                'SELECT * FROM feedback WHERE item_id = ? AND persona = ? ORDER BY id DESC LIMIT 1',
                (item_id, persona)).fetchone()
        return FeedbackView.model_validate(dict(row)) if row is not None else None

    def eligible_feedback(self, persona: str, since: datetime, until: datetime, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT f.id, f.item_id, f.rating, substr(f.note, 1, 2000) AS note, f.created_at,"
                " i.source_id, i.kind, i.url, i.page_url, i.author, i.published,"
                " substr(i.title, 1, 500) AS title, substr(i.summary, 1, 2000) AS summary,"
                " substr(i.content, 1, 12000) AS content, i.content_truncated, i.meta"
                " FROM feedback f JOIN items i ON i.id = f.item_id"
                " WHERE f.persona = ? AND f.created_at >= ? AND f.created_at <= ?"
                " AND f.created_at > COALESCE((SELECT created_at FROM persona_versions"
                " WHERE name = ? AND source = 'llm' ORDER BY version DESC LIMIT 1), '')"
                " ORDER BY f.created_at DESC, f.id DESC LIMIT ?",
                (persona, to_iso(since), to_iso(until), persona, limit)).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            entry = dict(row)
            raw_meta = entry.pop('meta', None)
            try:
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta else {}
            except ValueError:
                meta = {}
            entry['meta'] = meta if isinstance(meta, dict) else {}
            entry['content_truncated'] = bool(entry.get('content_truncated'))
            results.append(entry)
        return results

    # ---- url fetch cache ---------------------------------------------------

    def get_url_cache(self, urls: Sequence[str], *, min_fetched_at: datetime | None = None) -> dict[str, UrlCacheRecord]:
        """Read cached URL fetches keyed by normalized URL, filtering out expired rows."""
        normalized = list(dict.fromkeys(normalize_url(url) for url in urls if url and url.strip()))
        if not normalized:
            return {}
        cutoff = to_iso(min_fetched_at) if min_fetched_at is not None else None
        found: dict[str, UrlCacheRecord] = {}
        with self._lock:
            for start in range(0, len(normalized), _RESOLVE_CHUNK):
                chunk = normalized[start:start + _RESOLVE_CHUNK]
                placeholders = ','.join('?' for _ in chunk)
                sql = (
                    'SELECT normalized_url, url, final_url, status, http_status, content_type,'
                    ' title, text, error, fetched_at FROM url_fetch_cache'
                    f' WHERE normalized_url IN ({placeholders})'
                )
                args: list[Any] = list(chunk)
                if cutoff is not None:
                    sql += ' AND fetched_at >= ?'
                    args.append(cutoff)
                for row in self._conn.execute(sql, args).fetchall():
                    raw_status = row['status']
                    status: UrlCacheStatus = (
                        'ok' if raw_status == 'ok' else
                        'empty' if raw_status == 'empty' else
                        'error'
                    )
                    fetched = from_iso(row['fetched_at'])
                    assert fetched is not None
                    found[row['normalized_url']] = UrlCacheRecord(
                        normalized_url=row['normalized_url'],
                        url=row['url'],
                        final_url=row['final_url'],
                        status=status,
                        http_status=row['http_status'],
                        content_type=row['content_type'],
                        title=row['title'],
                        text=row['text'],
                        error=row['error'],
                        fetched_at=fetched,
                    )
        return found

    def put_url_cache(self, entries: Sequence[UrlCacheRecord]) -> None:
        """Upsert fetched URL records into the lightweight SQLite cache."""
        if not entries:
            return
        rows = []
        for raw in entries:
            rec = raw.bounded()
            if not rec.url:
                continue
            rows.append((
                rec.normalized_url or normalize_url(rec.url),
                rec.url,
                rec.final_url,
                rec.status,
                rec.http_status,
                rec.content_type,
                rec.title,
                rec.text,
                rec.error,
                to_iso(rec.fetched_at),
            ))
        if not rows:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                'INSERT INTO url_fetch_cache'
                ' (normalized_url, url, final_url, status, http_status, content_type, title, text, error, fetched_at)'
                ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
                ' ON CONFLICT(normalized_url) DO UPDATE SET'
                ' url = excluded.url, final_url = excluded.final_url, status = excluded.status,'
                ' http_status = excluded.http_status, content_type = excluded.content_type,'
                ' title = excluded.title, text = excluded.text, error = excluded.error,'
                ' fetched_at = excluded.fetched_at',
                rows,
            )

    # ---- versioned personas ------------------------------------------------

    def seed_personas(self, seeds: list[tuple[str, Callable[[], PersonaView]]]) -> None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            for name, load in seeds:
                if self.get_persona(name) is None:
                    self._insert_persona(load())

    def get_persona(self, name: str, version: int | None = None) -> PersonaView | None:
        with self._lock:
            if version is None:
                row = self._conn.execute(
                    "SELECT * FROM persona_versions WHERE name = ? ORDER BY version DESC LIMIT 1",
                    (name,)).fetchone()
            else:
                row = self._conn.execute("SELECT * FROM persona_versions WHERE name = ? AND version = ?",
                                         (name, version)).fetchone()
        return _row_to_persona(row) if row else None

    def list_personas(self) -> list[PersonaView]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT p.* FROM persona_versions p JOIN"
                " (SELECT name, MAX(version) AS version FROM persona_versions GROUP BY name) latest"
                " USING (name, version) ORDER BY name").fetchall()
        return [_row_to_persona(row) for row in rows]

    def persona_history(self, name: str) -> list[PersonaView]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM persona_versions WHERE name = ? ORDER BY version DESC",
                                      (name,)).fetchall()
        return [_row_to_persona(row) for row in rows]

    def _insert_persona(self, view: PersonaView) -> None:
        self._conn.execute(
            "INSERT INTO persona_versions (name, version, profile, tags, include_keywords, exclude_keywords,"
            " source, note, created_at, tag_status, tag_error, hard_exclude)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (view.name, view.version, view.profile,
             json.dumps([tag.model_dump() for tag in view.tags], ensure_ascii=False),
             json.dumps(view.include, ensure_ascii=False), json.dumps(view.exclude, ensure_ascii=False),
             view.source, view.note, to_iso(view.created_at), view.tag_status, view.tag_error,
             json.dumps(view.hard_exclude, ensure_ascii=False)))

    # ---- scheduler tasks ---------------------------------------------------

    def register_tasks(self, tasks: list[Task], now: datetime) -> None:
        """Enroll all scheduled roles without confusing them with manual locks.

        A never-run cron job begins at first activation, not when its reusable
        manual lock happened to be registered. Executed tasks retain progress.
        Only supplied identities are touched; a history-only config is harmless.
        """
        if not tasks:
            return
        with self._lock, self._conn:
            self._conn.execute('BEGIN IMMEDIATE')
            for task in tasks:
                self._conn.execute('INSERT OR IGNORE INTO task_state (kind, target, first_seen_at) VALUES (?, ?, ?)',
                                   (task.kind, task.target, to_iso(now)))
                state = self._reconcile_completed_task(task)
                previous = self._conn.execute('SELECT active FROM task_schedule_state WHERE kind = ? AND target = ?',
                                              (task.kind, task.target)).fetchone()
                was_active = bool(previous['active']) if previous is not None else False
                if task.enabled and not was_active and state.last_run_at is None and state.token is None:
                    self._conn.execute('UPDATE task_state SET first_seen_at = ? WHERE kind = ? AND target = ?',
                                       (to_iso(now), task.kind, task.target))
                self._conn.execute('INSERT INTO task_schedule_state VALUES (?, ?, ?)'
                    ' ON CONFLICT (kind, target) DO UPDATE SET active = excluded.active'
                    ' WHERE active != excluded.active', (task.kind, task.target, task.enabled))

    def get_task_state(self, task: Task) -> TaskState:
        with self._lock:
            row = self._conn.execute("SELECT * FROM task_state WHERE kind = ? AND target = ?",
                                     (task.kind, task.target)).fetchone()
        assert row is not None, "task must be registered before use"
        return TaskState(from_iso(row['first_seen_at']), from_iso(row['last_run_at']),
                         row['last_status'], row['last_error'], row['token'],
                         from_iso(row['lease_until']), from_iso(row['started_at']), row['run_id'])

    def claim_task(self, task: Task, token: str, now: datetime, *, force: bool = False,
                   lease: timedelta = timedelta(hours=1)) -> Claim:
        """Serialize the due check, lease acquisition and run creation across processes."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            state = self._reconcile_completed_task(task)
            if state.running(now):
                return Claim('busy')
            # An abandoned run is retried once its lease expires, even for a long interval.
            if not force and state.token is None and state.next_run(task) > now:
                return Claim('not_due')
            if state.run_id is not None and state.token is not None:
                self._finish_run(state.run_id, status='failed', now=now, error='task lease expired')
                self._complete_task_run(state.run_id, 'failed', 'task lease expired')
            cur = self._conn.execute(
                "INSERT INTO runs (kind, target, status, started_at) VALUES (?, ?, 'running', ?)",
                (task.kind, task.target, to_iso(now)))
            run_id = cur.lastrowid
            self._conn.execute(
                "UPDATE task_state SET token = ?, lease_until = ?, started_at = ?, run_id = ?"
                " WHERE kind = ? AND target = ?",
                (token, to_iso(now + lease), to_iso(now), run_id, task.kind, task.target))
            return Claim('ready', run_id)

    def finish_task(self, task: Task, token: str, now: datetime) -> None:
        """The owner alone releases a lease. A committed successful run stays successful."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            state = self.get_task_state(task)
            if state.token != token:
                return
            run = self._conn.execute("SELECT status, error FROM runs WHERE id = ?",
                                     (state.run_id,)).fetchone()
            status, error = run['status'], run['error']
            if status == 'running':
                status, error = 'failed', 'task cancelled before completion'
                assert state.run_id is not None
                self._finish_run(state.run_id, status=status, now=now, error=error)
                if task.kind == 'fetch':
                    assert state.started_at is not None
                    RunWriter(self, now).save_source_failure(task.target, state.started_at, error)
            assert state.run_id is not None
            self._complete_task_run(state.run_id, status, error)

    def _complete_task_run(self, run_id: int, status: str, error: str | None) -> None:
        """Advance scheduling alongside run/cursor completion in the caller's transaction."""
        self._conn.execute(
            "UPDATE task_state SET last_run_at = started_at, last_status = ?, last_error = ?,"
            " token = NULL, lease_until = NULL, started_at = NULL, run_id = NULL WHERE run_id = ?",
            ('ok' if status == 'ok' else 'error', error, run_id))

    def _reconcile_completed_task(self, task: Task) -> TaskState:
        state = self.get_task_state(task)
        if state.token is not None and state.run_id is not None:
            run = self._conn.execute("SELECT status, error FROM runs WHERE id = ?",
                                     (state.run_id,)).fetchone()
            if run is not None and run['status'] != 'running':
                # Repair a terminal run left with a lease by an interrupted older writer.
                self._complete_task_run(state.run_id, run['status'], run['error'])
                state = self.get_task_state(task)
        return state

    # ---- items -------------------------------------------------------------

    def seen_links(self, source_id: str, urls: list[str]) -> set[str]:
        known: set[str] = set()
        with self._lock:
            for offset in range(0, len(urls), 500):
                chunk = urls[offset:offset + 500]
                placeholders = ','.join('?' for _ in chunk)
                for table in ('source_seen_ids', 'suppressed_items', 'archived_identities'):
                    rows = self._conn.execute(f'SELECT external_id FROM {table}'
                        f' WHERE source_id = ? AND external_id IN ({placeholders})', [source_id, *chunk]).fetchall()
                    known.update(row[0] for row in rows)
                rows = self._conn.execute(f"SELECT url FROM items WHERE identity_policy = 'standard'"
                    f" AND url != '' AND url IN ({placeholders})", chunk).fetchall()
                known.update(row[0] for row in rows)
                # 已归档条目的原文链接同样是旧链接：URL 级身份从不分来源，
                # 但只在原条目按 standard 策略参与 URL 去重时才成立
                rows = self._conn.execute(
                    f"SELECT url FROM archived_identities WHERE url != '' AND identity_policy = 'standard'"
                    f" AND url IN ({placeholders})", chunk).fetchall()
                known.update(row[0] for row in rows)
        return known

    def classify_links(self, source_id: str, urls: list[str]) -> dict[str, LinkDisposition]:
        """Classify current Web links before downloading details.

        Observations alone never authorize a refresh. Only this source's stored
        standard identity does; suppression wins even if an Item still exists.
        This is a read hint, not write authorization: upsert resolves identity
        and article dedup again inside the fenced publication transaction.
        """
        with self._lock:
            known = self.seen_links(source_id, urls)
            refreshable: set[str] = set()
            suppressed: set[str] = set()
            for offset in range(0, len(urls), 500):
                chunk = urls[offset:offset + 500]
                placeholders = ','.join('?' for _ in chunk)
                rows = self._conn.execute(
                    "SELECT external_id FROM items WHERE source_id = ? AND identity_policy = 'standard'"
                    f" AND external_id IN ({placeholders})", [source_id, *chunk]).fetchall()
                refreshable.update(row[0] for row in rows)
                rows = self._conn.execute(
                    f"SELECT external_id FROM suppressed_items WHERE source_id = ?"
                    f" AND external_id IN ({placeholders})", [source_id, *chunk]).fetchall()
                suppressed.update(row[0] for row in rows)
        return {url: 'refresh' if url in refreshable and url not in suppressed
                else 'skip' if url in known else 'new' for url in urls}

    def upsert_items(self, items: list[Item], *, source_id: str,
                     title_since: datetime | None, run_id: int | None = None,
                     observations: dict[str, ItemObservation] | list[ItemObservation] | None = None,
                     now: datetime | None = None) -> ItemWriteResult:
        """Standalone fenced batch seam; RunWriter shares its implementation."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._require_running(run_id)
            return self._upsert_items(items, source_id=source_id, title_since=title_since,
                                      observations=observations or {}, now=now)

    def _upsert_items(self, items: list[Item], *, source_id: str, title_since: datetime | None,
                      observations: dict[str, ItemObservation] | list[ItemObservation],
                      now: datetime | None) -> ItemWriteResult:
        """Caller owns the write transaction before any identity/dedup reads."""
        if any(it.source_id != source_id for it in items):
            raise Conflict('source batch identity mismatch')
        if isinstance(observations, list) and observations and len(observations) != len(items):
            raise Conflict('source observation batch length mismatch')
        if observations:
            return self._upsert_observed_items(items, source_id=source_id, title_since=title_since,
                                               observations=observations, now=now)
        fetched = len(items)
        new: list[str] = []
        self._conn.executemany('INSERT OR IGNORE INTO source_seen_ids VALUES (?, ?)',
            [(source_id, it.external_id) for it in items if it.kind == 'web' and it.identity_policy == 'standard'])
        candidates: list[Item] = []
        for it in items:
            if not self._is_duplicate(it):
                candidates.append(it)
        suppressed: list[Item] = []
        if candidates and title_since is not None:
            kept, suppressed = split_similar(
                [it for it in candidates if it.identity_policy == 'standard'],
                self._recent_titles(exclude_source=source_id, since=title_since))
            allowed = {it.id for it in kept}
            candidates = [it for it in candidates if it.identity_policy == 'revision' or it.id in allowed]
        for it in candidates:
            if self._is_duplicate(it):
                continue
            self._insert_item(it)
            new.append(it.id)
        self._conn.execute(
            "INSERT INTO source_state (source_id, total_items) VALUES (?, ?)"
            " ON CONFLICT (source_id) DO UPDATE SET total_items = total_items + excluded.total_items",
            (source_id, len(new)))
        self._conn.executemany("INSERT OR IGNORE INTO suppressed_items VALUES (?, ?)",
                              [(it.source_id, it.external_id) for it in suppressed])
        self._resolve_source_errors(source_id, urls=[it.url for it in items],
                                    external_ids=[it.external_id for it in items], now=now or utcnow())
        return ItemWriteResult(new, 0, fetched - len(new))

    def _observation_target(self, it: Item, observation: ItemObservation) -> Item | Literal['suppressed'] | None:
        """Classify an opted-in observation under the caller's write fence.

        Only standard, non-email Items participate. An observation-only or
        suppressed identity is not an alias and must never acquire a winner.
        URL identity uses an actually observed URL, not an adapter's fallback.
        """
        if it.identity_policy != 'standard' or it.kind == 'email':
            return None
        rows = self._conn.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? AND identity_policy = 'standard'"
            " AND kind != 'email' AND external_id = ? UNION "
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? AND identity_policy = 'standard'"
            " AND kind != 'email' AND id = (SELECT item_id FROM source_item_aliases"
            " WHERE source_id = ? AND external_id = ?)",
            (it.source_id, it.external_id, it.source_id, it.source_id, it.external_id)).fetchall()
        identity = None
        if observation.stable_external_id:
            if len(rows) > 1:
                raise Conflict('source external identity resolves to multiple items')
            identity = _row_to_item(rows[0]) if rows else None
        # An unstable ID is not update identity, but a canonical row still
        # distinguishes an owned observation from a dedup loser's seen record.
        if not rows and any(self._conn.execute(
                f'SELECT 1 FROM {table} WHERE source_id = ? AND external_id = ?',
                (it.source_id, it.external_id)).fetchone()
                for table in ('suppressed_items', 'source_seen_ids', 'archived_identities')):
            return 'suppressed'
        url = normalize_url(observation.url) if observation.url else ''
        matches = self._conn.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? AND url = ?"
            " AND url != '' AND identity_policy = 'standard' AND kind != 'email'",
            (it.source_id, url)).fetchall() if url else []
        if len(matches) > 1:
            raise Conflict('source URL resolves to multiple items')
        by_url = _row_to_item(matches[0]) if matches else None
        if identity is not None and by_url is not None and identity.id != by_url.id:
            raise Conflict('source external identity and URL resolve to different items')
        target = identity or by_url
        if target is not None and url and self._conn.execute(
                "SELECT 1 FROM items WHERE url = ? AND id != ? AND identity_policy = 'standard'",
                (url, target.id)).fetchone():
            raise Conflict('updated item URL conflicts with an existing item')
        return target

    def _upsert_observed_items(self, items: list[Item], *, source_id: str, title_since: datetime | None,
                               observations: dict[str, ItemObservation] | list[ItemObservation],
                               now: datetime | None) -> ItemWriteResult:
        new: list[str] = []
        updated = 0
        seen_targets: set[str] = set()
        titles = self._recent_titles(exclude_source=source_id, since=title_since) if title_since is not None else []
        for index, it in enumerate(items):
            observation = observations[index] if isinstance(observations, list) else observations.get(it.id)
            target = self._observation_target(it, observation) if observation is not None else None
            if target == 'suppressed':
                continue
            if isinstance(target, Item):
                # Bind even an unchanged/second alias, but adopt mutable fields
                # only once per canonical target, including newly inserted Items.
                if observation is not None and observation.stable_external_id and it.external_id != target.external_id:
                    self._conn.execute('INSERT OR IGNORE INTO source_item_aliases VALUES (?, ?, ?)',
                                       (source_id, it.external_id, target.id))
                if target.id in seen_targets:
                    continue
                seen_targets.add(target.id)
                assert observation is not None
                latest = observation.apply(target)
                changed = (any(getattr(target, key) != getattr(latest, key) for key in _CONTENT_FIELDS)
                           or any(str(target.meta.get(key, '')) != str(latest.meta.get(key, ''))
                                  for key in _CONTENT_META_FIELDS))
                if changed:
                    if now is None:
                        raise ValueError('content updates require an observation time')
                    self._conn.execute(
                        'UPDATE items SET title = ?, summary = ?, content = ?, author = ?, url = ?, page_url = ?,'
                        ' content_truncated = ?, published = ?, fingerprint = ?, meta = ?, updated_at = ?,'
                        ' content_revision = content_revision + 1 WHERE id = ?',
                        (latest.title, latest.summary, latest.content, latest.author, latest.url,
                         latest.page_url, int(latest.content_truncated), to_iso(latest.published),
                         latest.fingerprint, json.dumps(latest.meta, ensure_ascii=False), to_iso(now), target.id))
                    self._conn.execute('DELETE FROM evaluations WHERE item_id = ?', (target.id,))
                    updated += 1
                elif latest.meta != target.meta:
                    self._conn.execute('UPDATE items SET meta = ? WHERE id = ?',
                                       (json.dumps(latest.meta, ensure_ascii=False), target.id))
                continue
            candidate = observation.apply(it) if observation is not None else it
            if observation is not None and not candidate.title:
                continue  # unknown partial identities do not reserve a later valid candidate
            duplicate = self._is_duplicate(candidate)
            if not duplicate and title_since is not None and candidate.identity_policy == 'standard':
                kept, _ = split_similar([candidate], titles)
                duplicate = not kept
            if duplicate:
                if candidate.identity_policy == 'standard' and candidate.kind != 'email':
                    self._conn.execute('INSERT OR IGNORE INTO suppressed_items VALUES (?, ?)',
                                       (source_id, candidate.external_id))
                continue
            self._insert_item(candidate)
            new.append(candidate.id)
            seen_targets.add(candidate.id)
            if candidate.identity_policy == 'standard':
                titles.append(candidate.title)
        # Record Web observations only after resolution; recording them before
        # classification would mistake this batch's fresh identities for old
        # observation-only entries. No fetch behaviour is changed here.
        self._conn.executemany('INSERT OR IGNORE INTO source_seen_ids VALUES (?, ?)',
            [(source_id, it.external_id) for it in items if it.kind == 'web' and it.identity_policy == 'standard'])
        self._conn.execute(
            "INSERT INTO source_state (source_id, total_items) VALUES (?, ?)"
            " ON CONFLICT (source_id) DO UPDATE SET total_items = total_items + excluded.total_items",
            (source_id, len(new)))
        self._resolve_source_errors(source_id, urls=[it.url for it in items],
                                    external_ids=[it.external_id for it in items], now=now or utcnow())
        return ItemWriteResult(new, updated, len(items) - len(new) - updated)

    def _insert_item(self, it: Item) -> None:
        self._conn.execute(
            f"INSERT INTO items ({_ITEM_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (it.id, it.source_id, it.kind, it.external_id, it.url, it.page_url, it.title, it.author,
             it.summary, it.content, int(it.content_truncated), to_iso(it.published), to_iso(it.fetched_at),
             it.fingerprint, json.dumps(it.meta, ensure_ascii=False), it.identity_policy, None, 1))

    # 三条规则各走自己的索引；合成一个 OR 查询会退化为全表扫描
    # 墓碑参与同样三条规则，且带上与热行完全一致的守卫条件：URL 只压制 standard，
    # 指纹只压制 standard 且非 email，旧文因此不会以 new 重新入库
    _SUPPRESSED = "SELECT 1 FROM suppressed_items WHERE source_id = ? AND external_id = ?"
    _DUP_BY_ID = ("SELECT 1 FROM items WHERE source_id = ? AND external_id = ?"
                  " UNION ALL SELECT 1 FROM archived_identities WHERE source_id = ? AND external_id = ?")
    _DUP_BY_URL = ("SELECT 1 FROM items WHERE url = ? AND url != '' AND identity_policy = 'standard'"
                   " UNION ALL SELECT 1 FROM archived_identities"
                   " WHERE url = ? AND url != '' AND identity_policy = 'standard'")
    _DUP_BY_FP = ("SELECT 1 FROM items WHERE fingerprint = ? AND kind != 'email'"
                  " AND identity_policy = 'standard'"
                  " UNION ALL SELECT 1 FROM archived_identities"
                  " WHERE fingerprint = ? AND fingerprint != '' AND kind != 'email'"
                  " AND identity_policy = 'standard'")

    def _is_duplicate(self, it: Item) -> bool:
        c = self._conn
        if it.identity_policy == 'standard' and c.execute(self._SUPPRESSED, (it.source_id, it.external_id)).fetchone():
            return True
        if c.execute(self._DUP_BY_ID, (it.source_id, it.external_id, it.source_id, it.external_id)).fetchone():
            return True
        if it.identity_policy == 'revision':
            return False
        if it.url and c.execute(self._DUP_BY_URL, (it.url, it.url)).fetchone():
            return True
        return it.kind != "email" and bool(c.execute(self._DUP_BY_FP, (it.fingerprint, it.fingerprint)).fetchone())

    def source_ids(self) -> set[str]:
        with self._lock:
            return {r[0] for r in self._conn.execute(
                "SELECT DISTINCT source_id FROM items UNION SELECT DISTINCT source_id FROM archived_identities")}

    def _recent_titles(self, *, exclude_source: str, since: datetime) -> list[str]:
        """Titles of non-email items other sources stored since `since`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT title FROM items WHERE source_id != ? AND kind != 'email' AND identity_policy = 'standard' AND fetched_at >= ?",
                (exclude_source, to_iso(since))).fetchall()
        return [r[0] for r in rows]

    def item_exists(self, item_id_: str) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id_,)).fetchone() is not None

    def get_item(self, item_id_: str) -> Item | None:
        with self._lock:
            row = self._conn.execute(f"SELECT {_ITEM_COLUMNS} FROM items WHERE id = ?",
                                     (item_id_,)).fetchone()
        return _row_to_item(row) if row else None

    def list_items(self, q: ItemQuery) -> tuple[list[ItemHit], int]:
        """List Items with their latest valid evaluation, optionally ranked by relevance.

        Terms of three characters or more go through the trigram index, which also
        supplies the BM25 rank and the excerpt; shorter terms (invisible to trigram
        tokens) are matched natively per column, so no query falls back to a Python
        callback per row.
        """
        plan = _parse_search(q.search) if q.search else SearchPlan()
        where = ["1 = 1"]
        where_args: list[Any] = []
        from_args: list[Any] = []
        if q.pipeline_id is not None:
            joined = _PIPELINE_EVAL_JOIN
            from_args = [q.pipeline_id]
        else:
            scope = ''
            if q.pipeline_ids is not None:
                # 画像未配置任何 pipeline 时没有任何评估可关联
                scope = f" AND e.pipeline_id IN ({','.join('?' * len(q.pipeline_ids))})" \
                    if q.pipeline_ids else ' AND 0'
                from_args = list(q.pipeline_ids)
            joined = _LATEST_EVAL_JOIN.format(scope=scope)
        if q.passed is not None:
            where.append('e.passed = ?')
            where_args.append(q.passed)
        if q.min_score is not None:
            where.append('e.score >= ?')
            where_args.append(q.min_score)
        if q.topic is not None:
            where.append('EXISTS (SELECT 1 FROM json_each(e.tags) WHERE json_each.value = ?)')
            where_args.append(q.topic)
        if q.source_ids:
            where.append(f"source_id IN ({','.join('?' * len(q.source_ids))})")
            where_args += q.source_ids
        if q.kinds:
            where.append(f"kind IN ({','.join('?' * len(q.kinds))})")
            where_args += q.kinds
        if q.since:
            where.append(f"{_SORT_TIME} >= ?")
            where_args.append(to_iso(q.since))
        if q.until:
            where.append(f"{_SORT_TIME} < ?")
            where_args.append(to_iso(q.until))
        if plan.match is not None:
            joined += _FTS_JOIN
            from_args.append(plan.match)
        for term in plan.shorts:
            short_cond, short_args = _literal_hit_condition(_SEARCH_COLUMNS, (term,))
            where.append(short_cond)
            where_args += short_args
        if q.search and not plan.phrases and not plan.shorts:
            # 只剩标点或引号的查询没有可匹配词项：按“无命中”处理，而不是退回全表
            where.append('0')
        cond = " AND ".join(where)
        # Project the primary ordering value as well as using it in SQL: a merge
        # must carry this decision, not reconstruct relevance from public BM25.
        order_rank = '0.0'
        order_args: list[Any] = []
        if q.sort == 'relevance' and plan.match is not None:
            order_rank = 'fts.fts_rank'
        elif q.sort == 'relevance' and plan.shorts:
            title_cond, order_args = _literal_hit_condition(('title',), plan.shorts)
            order_rank = f'CASE WHEN {title_cond} THEN -1.0 ELSE 0.0 END'
        order = f"item_order_rank, {_SORT_TIME} DESC, id"
        args = [*from_args, *where_args]
        rank_columns = "fts.fts_rank, fts.fts_snippet" if plan.match is not None else "NULL AS fts_rank, '' AS fts_snippet"
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) FROM items{joined} WHERE {cond}", args).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT {_ITEM_COLUMNS}, {_EVAL_PROJECTION}, {rank_columns},"
                f" {order_rank} AS item_order_rank FROM items{joined} WHERE {cond}"
                f" ORDER BY {order} LIMIT ? OFFSET ?",
                [*order_args, *args, q.limit, q.offset],
            ).fetchall()
        hits: list[ItemHit] = []
        for row in rows:
            item = _row_to_item(row)
            snippet = row['fts_snippet'] or (_short_excerpt(item, plan.shorts) if plan.shorts else '')
            hits.append(ItemHit(item, _row_to_evaluation(row, 'eval_') if row['eval_pipeline_id'] is not None else None,
                                row['fts_rank'], snippet, _order_rank=row['item_order_rank']))
        return hits, total

    # ---- cold archive & storage ops ---------------------------------------

    def archive_candidates(self, cutoff: datetime, *, activity_since: datetime,
                           feedback_since: datetime) -> tuple[list[ArchiveCopy], ArchiveExemptions]:
        """Read-only selection of everything `storage archive` would move out.

        `cutoff` is the newest publish/fetch time that still qualifies; the other
        two instants protect the activity window and the active feedback window.
        """
        args = [to_iso(cutoff), to_iso(activity_since), to_iso(feedback_since)]
        exempt_queries = [
            (f'{_ARCHIVE_OLDER} AND {_ARCHIVE_ACTIVE}', args[:2]),
            (f'{_ARCHIVE_OLDER} AND NOT ({_ARCHIVE_ACTIVE}) AND {_ARCHIVE_FEEDBACK}', args),
            (f'{_ARCHIVE_OLDER} AND NOT ({_ARCHIVE_ACTIVE}) AND NOT ({_ARCHIVE_FEEDBACK})'
             f' AND {_ARCHIVE_UNRESOLVED}', args),
        ]
        with self._lock:
            rows = self._conn.execute(f'SELECT {_ITEM_COLUMNS} FROM items WHERE {_ARCHIVE_SAFE}'
                                      f' ORDER BY {_SORT_TIME}, id', args).fetchall()
            evaluations: dict[str, list[Evaluation]] = {}
            for row in self._conn.execute('SELECT e.* FROM evaluations e JOIN items ON items.id = e.item_id'
                                          f' WHERE {_ARCHIVE_SAFE} ORDER BY e.pipeline_id, e.item_id', args):
                evaluations.setdefault(row['item_id'], []).append(_row_to_evaluation(row))
            counts = [self._conn.execute(f'SELECT COUNT(*) FROM items WHERE {condition}',
                                         condition_args).fetchone()[0]
                      for condition, condition_args in exempt_queries]
        exempt = ArchiveExemptions(*counts)
        return ([ArchiveCopy(_row_to_item(row), tuple(evaluations.get(row['id'], ()))) for row in rows], exempt)

    def archive_move(self, year: int, items: Sequence[Item], *, now: datetime,
                     activity_since: datetime, feedback_since: datetime) -> list[str]:
        """Tombstone the identities of `items`, then delete their hot rows at once.

        A row that changed after the cold copy was taken, or that gained a pending
        error or feedback since selection, stays hot: the caller drops its stale
        cold copy and retries later. Returns the ids that really moved.
        """
        stamp, moved = to_iso(now), []
        recheck = f'SELECT id, fingerprint FROM items WHERE id = ? AND {_ARCHIVE_RECHECK}'
        recheck_args = (to_iso(activity_since), to_iso(feedback_since))
        with self._lock, self._conn:
            self._conn.execute('BEGIN IMMEDIATE')
            for it in items:
                row = self._conn.execute(recheck, (it.id, *recheck_args)).fetchone()
                if row is None or row['fingerprint'] != it.fingerprint:
                    continue
                identities = {it.source_id: [it.external_id]}
                for alias in self._conn.execute(
                        'SELECT source_id, external_id FROM source_item_aliases WHERE item_id = ?', (it.id,)):
                    identities.setdefault(alias['source_id'], []).append(alias['external_id'])
                self._conn.executemany(
                    'INSERT OR REPLACE INTO archived_identities'
                    ' (source_id, external_id, url, fingerprint, kind, identity_policy,'
                    ' archive_year, archived_at)'
                    ' VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                    [(source_id, external_id, it.url, it.fingerprint, it.kind,
                      it.identity_policy, year, stamp)
                     for source_id, external_ids in identities.items()
                     for external_id in dict.fromkeys(external_ids)])
                self._conn.execute('DELETE FROM source_item_aliases WHERE item_id = ?', (it.id,))
                self._conn.execute('DELETE FROM evaluations WHERE item_id = ?', (it.id,))
                self._conn.execute('DELETE FROM items WHERE id = ?', (it.id,))
                moved.append(it.id)
        return moved

    def import_archived(self, items: Sequence[Item], evaluations: Sequence[Evaluation]) -> None:
        """Write archived rows verbatim into a cold database, then verify the copy.

        Re-runs replace rows in place, so an interrupted archive can repeat safely.
        A copy that is not complete and not covered by `items_fts` rolls back here,
        which is what lets the caller defer deleting the hot rows to a later step.
        """
        with self._lock, self._conn:
            self._conn.execute('BEGIN IMMEDIATE')
            for it in items:
                self._conn.execute(
                    f'INSERT OR REPLACE INTO items ({_ITEM_COLUMNS})'
                    ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (it.id, it.source_id, it.kind, it.external_id, it.url, it.page_url, it.title,
                     it.author, it.summary, it.content, int(it.content_truncated), to_iso(it.published),
                     to_iso(it.fetched_at), it.fingerprint, json.dumps(it.meta, ensure_ascii=False),
                     it.identity_policy, to_iso(it.updated_at), it.content_revision))
            for evaluation in evaluations:
                self._conn.execute(
                    'INSERT OR REPLACE INTO evaluations (pipeline_id, item_id, persona_version, passed,'
                    ' score, tags, reason, stage, stage_scores, evaluated_at, reported_at, input_revision,'
                    ' match_points) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (evaluation.pipeline_id, evaluation.item_id, evaluation.persona_version,
                     evaluation.passed, evaluation.score,
                     json.dumps(evaluation.tags, ensure_ascii=False), evaluation.reason, evaluation.stage,
                     json.dumps([score.model_dump() for score in evaluation.stage_scores], ensure_ascii=False),
                     to_iso(evaluation.evaluated_at), to_iso(evaluation.reported_at),
                     evaluation.input_revision,
                     json.dumps(evaluation.match_points, ensure_ascii=False)))
            ids = [it.id for it in items]
            for start in range(0, len(ids), _RESOLVE_CHUNK):
                chunk = ids[start:start + _RESOLVE_CHUNK]
                placeholders = ','.join('?' for _ in chunk)
                if self._conn.execute(f'SELECT COUNT(*) FROM items WHERE id IN ({placeholders})',
                                      chunk).fetchone()[0] != len(chunk):
                    raise TentaclesError('archive copy is incomplete')
            rows = self._conn.execute('SELECT COUNT(*) FROM items').fetchone()[0]
            if self._conn.execute('SELECT COUNT(*) FROM items_fts').fetchone()[0] != rows:
                raise TentaclesError('archive full-text index does not match its rows')

    def drop_archived(self, item_ids: Sequence[str]) -> None:
        """Remove copies a later archive run superseded; triggers keep FTS in sync."""
        with self._lock, self._conn:
            self._conn.execute('BEGIN IMMEDIATE')
            self._conn.executemany('DELETE FROM evaluations WHERE item_id = ?', [(i,) for i in item_ids])
            self._conn.executemany('DELETE FROM items WHERE id = ?', [(i,) for i in item_ids])

    def database_stats(self) -> DatabaseStats:
        """Counts and item time range; both the hot database and a cold archive use it."""
        with self._lock:
            version = self._conn.execute('PRAGMA user_version').fetchone()[0]
            present = {row[0] for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            tables = {name: self._conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                      for name in _STATS_TABLES if name in present}
            fts = (self._conn.execute('SELECT COUNT(*) FROM items_fts').fetchone()[0]
                   if 'items_fts' in present else 0)
            oldest, newest = self._conn.execute(
                f'SELECT MIN({_SORT_TIME}), MAX({_SORT_TIME}) FROM items').fetchone()
        return DatabaseStats(version, tables, fts, from_iso(oldest), from_iso(newest))

    def reindex_fts(self, *, optimize: bool) -> int:
        """Rebuild (or merge) the FTS5 index in place; returns the indexed row count."""
        with self._lock, self._conn:
            self._conn.execute('INSERT INTO items_fts (items_fts) VALUES (?)',
                               ('optimize' if optimize else 'rebuild',))
            return self._conn.execute('SELECT COUNT(*) FROM items_fts').fetchone()[0]

    def vacuum(self) -> None:
        """Return freed pages to the filesystem; only valid outside a transaction."""
        with self._lock:
            self._conn.execute('VACUUM')
            self._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def seal_archive(self) -> None:
        """Checkpoint a cold archive out of WAL mode before closing it.

        Archives are written once and then read, often concurrently; without a WAL
        a plain read-only open creates neither `-wal` nor `-shm` side files.
        """
        with self._lock:
            self._conn.execute('PRAGMA journal_mode = DELETE')

    # ---- source state -----------------------------------------------------

    def get_source_state(self, source_id: str) -> SourceState:
        with self._lock:
            row = self._conn.execute("SELECT * FROM source_state WHERE source_id = ?",
                                     (source_id,)).fetchone()
        if not row:
            return SourceState(source_id)
        return SourceState(source_id, json.loads(row["cursor"]), from_iso(row["last_fetch_at"]),
                           row["last_status"], row["last_error"], row["total_items"])

    # ---- runs ---------------------------------------------------------------

    def commit_run(self, run_id: int, write: Callable[[RunWriter], None], *, now: datetime,
                   stats: dict[str, Any], cost: float | None = None, error: str | None = None,
                   status: Literal['ok', 'failed'] | None = None,
                   errors: Sequence[DiagnosticEvent] = ()) -> list[FailedTargetRef]:
        """Fence domain writes, Run completion and task progress in one transaction.

        File rollback is best effort on an observed failure, not crash atomicity.
        Only newly created files are removed, including on a later SQL/commit
        failure. Callers must drain worker IO before closing Store.

        Collected diagnostics ride the same transaction, after `write`, so a
        batch cannot resolve an error it has just recorded.
        """
        writer = RunWriter(self, now)
        try:
            with self._lock, self._conn:
                self._conn.execute('BEGIN IMMEDIATE')
                self._require_running(run_id)
                write(writer)
                refs = self._save_run_errors(run_id, errors, now)
                status = status or ('failed' if error is not None else 'ok')
                self._finish_run(run_id, status=status, now=now, stats=stats, cost=cost, error=error)
                self._complete_task_run(run_id, status, error)
        except BaseException:
            for path in writer._created_files:
                try:
                    path.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    log.warning('could not remove uncommitted report file (%s)', type(cleanup_error).__name__)
            raise
        return refs

    def checkpoint_run(self, run_id: int, write: Callable[[RunWriter], None], *, now: datetime,
                       cost: float | None = None) -> None:
        """Persist finished work under the Run's lease without finishing the Run.

        Incremental checkpoints keep every completed batch of an interrupted Run;
        the fence still refuses writes once the lease has been reclaimed.
        """
        writer = RunWriter(self, now)
        with self._lock, self._conn:
            self._conn.execute('BEGIN IMMEDIATE')
            self._require_running(run_id)
            write(writer)
            if cost is not None:
                self._conn.execute("UPDATE runs SET cost = ? WHERE id = ? AND status = 'running'",
                                   (cost, run_id))

    def start_run(self, kind: str, target: str, now: datetime) -> int:
        """Create an unleased Run; RunLifecycle owns its terminal cleanup."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO runs (kind, target, status, started_at) VALUES (?, ?, 'running', ?)",
                (kind, target, to_iso(now)))
        assert cur.lastrowid is not None
        return cur.lastrowid

    def finish_run(self, run_id: int, *, status: str, now: datetime, error: str | None = None,
                   stats: dict[str, Any] | None = None, cost: float | None = None,
                   errors: Sequence[DiagnosticEvent] = ()) -> list[FailedTargetRef]:
        """Terminate a Run, persisting diagnostics a rollback would otherwise lose."""
        with self._lock, self._conn:
            self._conn.execute('BEGIN IMMEDIATE')
            refs = self._save_run_errors(run_id, errors, now)
            previous = self._conn.execute(
                'SELECT status, kind, target, started_at FROM runs WHERE id = ?', (run_id,)).fetchone()
            if previous is not None and previous['status'] == 'running' and status == 'failed' and previous['kind'] == 'fetch':
                # Only the still-running owner may change source status. Never
                # touch the cursor, even when the fetch failed after item upsert.
                RunWriter(self, now).save_source_failure(
                    previous['target'], from_iso(previous['started_at']), error)
            self._finish_run(run_id, status=status, now=now, error=error, stats=stats, cost=cost)
            if previous is not None and previous['status'] == status == 'failed' and stats is not None:
                # A late response may reveal billed usage after lease reclamation.
                # Update that old run's metrics only, never its status or replacement task.
                self._backfill_failed_run_metrics(run_id, stats, cost)
            actual = self._conn.execute('SELECT status, error FROM runs WHERE id = ?', (run_id,)).fetchone()
            if actual is not None and actual['status'] != 'running':
                self._complete_task_run(run_id, actual['status'], actual['error'])
        return refs

    def _backfill_failed_run_metrics(self, run_id: int, stats: dict[str, Any], cost: float | None) -> None:
        """Caller holds the transaction; backfill telemetry, not ownership/state."""
        previous = self._conn.execute("SELECT stats FROM runs WHERE id = ? AND status = 'failed'", (run_id,)).fetchone()
        if previous is None:
            return
        updated = {**json.loads(previous['stats']), **stats}
        self._conn.execute("UPDATE runs SET stats = ?, cost = COALESCE(?, cost) WHERE id = ? AND status = 'failed'",
                           (json.dumps(updated, ensure_ascii=False), cost, run_id))

    def _run_is_running(self, run_id: int) -> bool:
        row = self._conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
        return row is not None and row['status'] == 'running'

    def _require_running(self, run_id: int | None) -> None:
        if run_id is not None and not self._run_is_running(run_id):
            raise Conflict('run no longer owns its task lease')

    def _finish_run(self, run_id: int, *, status: str, now: datetime, stats: dict[str, Any] | None = None,
                    cost: float | None = None, error: str | None = None) -> None:
        self._conn.execute(
            "UPDATE runs SET status = ?, finished_at = ?, stats = ?, cost = ?, error = ? WHERE id = ? AND status = 'running'",
            (status, to_iso(now), json.dumps(stats or {}, ensure_ascii=False), cost, error, run_id))

    def list_runs(self, kind: str | None = None, target: str | None = None,
                  limit: int = 50) -> list[RunRecord]:
        where, args = ["1 = 1"], []
        if kind:
            where.append("kind = ?")
            args.append(kind)
        if target:
            where.append("target = ?")
            args.append(target)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM runs WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
                [*args, limit]).fetchall()
        return [RunRecord(r["id"], r["kind"], r["target"], r["status"], from_iso(r["started_at"]),
                          from_iso(r["finished_at"]), json.loads(r["stats"]), r["cost"], r["error"])
                for r in rows]

    def get_run(self, run_id: int) -> RunRecord | None:
        with self._lock:
            row = self._conn.execute('SELECT * FROM runs WHERE id = ?', (run_id,)).fetchone()
        if row is None:
            return None
        return RunRecord(row['id'], row['kind'], row['target'], row['status'], from_iso(row['started_at']),
                         from_iso(row['finished_at']), json.loads(row['stats']), row['cost'], row['error'])

    # ---- diagnostics ledger -------------------------------------------------

    def _save_run_errors(self, run_id: int, events: Sequence[DiagnosticEvent],
                         now: datetime) -> list[FailedTargetRef]:
        """Caller holds the transaction; a commit-path ledger row rides it.

        On the commit path these rows share the business write, so a rollback
        loses them with it; the failure/cancel cleanup path (`finish_run`)
        persists the collected events in its own transaction afterwards.
        """
        refs: list[FailedTargetRef] = []
        for event in events:
            cursor = self._conn.execute(
                'INSERT INTO run_errors (run_id, occurred_at, phase, severity, source_id, pipeline_id,'
                ' page_url, target_url, item_id, external_id, error_code, http_status, exception_type,'
                ' message, retryable, debug_context) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (run_id, to_iso(event.occurred_at or now), event.phase, event.severity, event.source_id,
                 event.pipeline_id, event.page_url, event.target_url, event.item_id, event.external_id,
                 event.error_code, event.http_status, event.exception_type, event.message,
                 int(event.retryable), json.dumps(event.debug_context, ensure_ascii=False)))
            assert cursor.lastrowid is not None
            refs.append(FailedTargetRef(error_id=cursor.lastrowid, target_url=event.target_url,
                                        external_id=event.external_id, error_code=event.error_code))
        return refs

    def list_run_errors(self, q: RunErrorQuery) -> tuple[list[RunErrorRecord], int]:
        """Page the ledger without its debug contexts, so scanning stays dense."""
        where, args = ['1 = 1'], []
        if q.unresolved:
            where.append('resolved_at IS NULL')
        for column, value in (('source_id', q.source_id), ('pipeline_id', q.pipeline_id),
                              ('phase', q.phase), ('error_code', q.error_code), ('run_id', q.run_id)):
            if value is not None:
                where.append(f'{column} = ?')
                args.append(value)
        if q.since is not None:
            where.append('occurred_at >= ?')
            args.append(to_iso(q.since))
        if q.until is not None:
            where.append('occurred_at <= ?')
            args.append(to_iso(q.until))
        condition = ' AND '.join(where)
        with self._lock:
            total = self._conn.execute(f'SELECT COUNT(*) FROM run_errors WHERE {condition}', args).fetchone()[0]
            rows = self._conn.execute(
                f'SELECT {_RUN_ERROR_COLUMNS} FROM run_errors WHERE {condition}'
                ' ORDER BY occurred_at DESC, id DESC LIMIT ? OFFSET ?', [*args, q.limit, q.offset]).fetchall()
        return [_row_to_run_error(row) for row in rows], total

    def get_run_error(self, error_id: int) -> RunErrorDetail | None:
        with self._lock:
            row = self._conn.execute('SELECT * FROM run_errors WHERE id = ?', (error_id,)).fetchone()
        if row is None:
            return None
        return RunErrorDetail(**_run_error_fields(row), debug_context=json.loads(row['debug_context']))

    def _resolve_source_errors(self, source_id: str, *, urls: Sequence[str],
                               external_ids: Sequence[str], now: datetime) -> None:
        """A stored batch means those targets were fetched successfully this time."""
        stamp = to_iso(now)
        for column, values in (('target_url', urls), ('external_id', external_ids)):
            unique = list(dict.fromkeys(values))
            for start in range(0, len(unique), _RESOLVE_CHUNK):
                chunk = unique[start:start + _RESOLVE_CHUNK]
                placeholders = ','.join('?' for _ in chunk)
                self._conn.execute(
                    f'UPDATE run_errors SET resolved_at = ? WHERE resolved_at IS NULL AND source_id = ?'
                    f' AND {column} IN ({placeholders})', (stamp, source_id, *chunk))

    def _resolve_evaluation_errors(self, evaluations: Sequence[Evaluation], now: datetime) -> None:
        """A stored evaluation resolves that pipeline's earlier per-item failures."""
        self._conn.executemany(
            'UPDATE run_errors SET resolved_at = ? WHERE resolved_at IS NULL'
            " AND phase = 'filter_stage' AND pipeline_id = ? AND item_id = ?",
            [(to_iso(now), evaluation.pipeline_id, evaluation.item_id) for evaluation in evaluations])


class RunWriter:
    """Domain writes available only inside Store.commit_run's fenced transaction."""

    def __init__(self, store: Store, now: datetime) -> None:
        self._store, self._now = store, now
        self._created_files: list[Path] = []

    def upsert_items(self, items: list[Item], *, source_id: str, title_since: datetime | None,
                     observations: dict[str, ItemObservation] | list[ItemObservation]) -> ItemWriteResult:
        return self._store._upsert_items(items, source_id=source_id, title_since=title_since,
                                         observations=observations, now=self._now)

    def save_source_state(self, st: SourceState) -> None:
        """Publish cursor/status without overwriting the upsert's item count."""
        self._store._conn.execute(
            "INSERT INTO source_state (source_id, cursor, last_fetch_at, last_status,"
            " last_error, total_items) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (source_id) DO UPDATE SET cursor = excluded.cursor,"
            " last_fetch_at = excluded.last_fetch_at, last_status = excluded.last_status,"
            " last_error = excluded.last_error",
            (st.source_id, json.dumps(st.cursor, ensure_ascii=False), to_iso(st.last_fetch_at),
             st.last_status, st.last_error, st.total_items))

    def save_source_failure(self, source_id: str, started_at: datetime, error: str | None) -> None:
        self._store._conn.execute(
            "INSERT INTO source_state (source_id, last_fetch_at, last_status, last_error)"
            " VALUES (?, ?, 'error', ?) ON CONFLICT (source_id) DO UPDATE SET"
            " last_fetch_at = excluded.last_fetch_at, last_status = excluded.last_status,"
            " last_error = excluded.last_error", (source_id, to_iso(started_at), error))

    def save_persona(self, edit: PersonaEdit) -> PersonaView:
        old = self._store.get_persona(edit.name)
        version = old.version if old else 0
        if edit.expected_version is not None and edit.expected_version != version:
            raise Conflict('persona changed while preparing the edit; refresh and retry')
        view = PersonaView(
            name=edit.name, version=version + 1,
            profile=edit.profile if edit.profile is not None else old.profile if old else '',
            tags=edit.tags if edit.tags is not None else old.tags if old else [],
            include=keywords(edit.include_replace) if edit.include_replace is not None else
                    edit_keywords(old.include if old else [], edit.include_add, edit.include_remove),
            exclude=keywords(edit.exclude_replace) if edit.exclude_replace is not None else
                    edit_keywords(old.exclude if old else [], edit.exclude_add, edit.exclude_remove),
            hard_exclude=keywords(edit.hard_exclude_replace) if edit.hard_exclude_replace is not None else
                    edit_keywords(old.hard_exclude if old else [], edit.hard_exclude_add, edit.hard_exclude_remove),
            source=edit.source, note=edit.note, created_at=to_utc(self._now),
            tag_status=edit.tag_status, tag_error=edit.tag_error)
        self._store._insert_persona(view)
        return view

    def save_evaluations(self, evaluations: list[Evaluation]) -> None:
        for evaluation in evaluations:
            row = self._store._conn.execute('SELECT content_revision FROM items WHERE id = ?',
                                            (evaluation.item_id,)).fetchone()
            if row is None or row['content_revision'] != evaluation.input_revision:
                raise Conflict('item content changed while evaluating')
            self._store._conn.execute(
                'INSERT OR IGNORE INTO evaluations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?,'
                ' (SELECT consumed_at FROM pipeline_consumption WHERE pipeline_id = ? AND item_id = ?), ?, ?)',
                (evaluation.pipeline_id, evaluation.item_id, evaluation.persona_version,
                 evaluation.passed, evaluation.score, json.dumps(evaluation.tags, ensure_ascii=False),
                 evaluation.reason, evaluation.stage,
                 json.dumps([s.model_dump() for s in evaluation.stage_scores], ensure_ascii=False),
                 to_iso(evaluation.evaluated_at), evaluation.pipeline_id, evaluation.item_id,
                 evaluation.input_revision, json.dumps(evaluation.match_points, ensure_ascii=False)))
        self._store._resolve_evaluation_errors(evaluations, self._now)

    def save_reports(self, drafts: list[ReportDraft], evaluations: list[Evaluation], *,
                     reports_dir: Path) -> list[ReportView]:
        """Allocate and publish a complete draft batch in the fenced transaction.

        An empty batch still consumes all selected evaluations. The returned
        views are final only if the enclosing commit succeeds.
        """
        self._store._check_pending(evaluations)
        reports = []
        for draft in drafts:
            report_id, path = new_report_location(
                reports_dir, draft.pipeline_id, draft.kind, draft.title, draft.created_at)
            report = ReportView(id=report_id, path=str(path), **draft.model_dump())
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, 'x', encoding='utf-8',
                      opener=lambda target, flags: os.open(target, flags, 0o600)) as handle:
                self._created_files.append(path)
                handle.write(report.markdown)
                handle.flush()
                os.fsync(handle.fileno())
            self._store._conn.execute('INSERT INTO reports VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (report.id, report.pipeline_id, report.persona_version, report.kind, report.title,
                 report.markdown, json.dumps(report.item_ids), report.model,
                 report.usage.model_dump_json(), report.cost, report.path, to_iso(report.created_at)))
            reports.append(report)
        self._store._consume(evaluations, self._now, reports)
        return reports


def _parse_search(text: str) -> SearchPlan:
    """Split a query into quoted phrases and 1–2 character fallback terms.

    A phrase is any whitespace-free run of characters; surrounding double quotes
    keep a phrase that contains spaces together. Terms shorter than a trigram are
    returned separately because the index can never hold them.
    """
    terms: list[str] = []
    current: list[str] = []
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
        elif char.isspace() and not quoted:
            if current:
                terms.append(''.join(current))
                current = []
        else:
            current.append(char)
    if current:
        terms.append(''.join(current))
    return SearchPlan(tuple(term for term in terms if len(term) >= _FTS_MIN_CHARS),
                      tuple(term for term in terms if len(term) < _FTS_MIN_CHARS))


def _fts_phrase(term: str) -> str:
    """Quote one term so operators and punctuation (`C++`, `OR`, `%`) stay literal."""
    return '"' + term.replace('"', '""') + '"'


def _literal_hit_condition(columns: Sequence[str], terms: Sequence[str]) -> tuple[str, list[Any]]:
    """OR every (column, term) pair with native comparisons, never a Python callback.

    LIKE is ASCII-case-insensitive and only needs its own wildcards escaped; CJK has
    no case, so `instr` compares bytes. A short Latin-extended term additionally
    matches its casefolded spelling because the column itself stays unfolded.
    """
    conditions: list[str] = []
    args: list[Any] = []
    for term in terms:
        if term.isascii():
            pattern = '%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            for column in columns:
                conditions.append(f"{column} LIKE ? ESCAPE '\\'")
                args.append(pattern)
        else:
            variants = (term,) if term.casefold() == term else (term, term.casefold())
            for variant in variants:
                for column in columns:
                    conditions.append(f'instr({column}, ?) > 0')
                    args.append(variant)
    return '(' + ' OR '.join(conditions) + ')', args


def _short_excerpt(item: Item, shorts: Sequence[str]) -> str:
    """A compact `[...]`-marked excerpt around the first short-term hit.

    The hit is located in the original text: casefolding can change length
    (`İ`, `ß`), so an index found in the folded copy would highlight the wrong
    characters.
    """
    for text in (item.title, item.summary, item.content):
        for term in shorts:
            match = re.search(re.escape(term), text, re.IGNORECASE)
            if match is None:
                continue
            start = max(0, match.start() - _SNIPPET_WINDOW)
            end = min(len(text), match.end() + _SNIPPET_WINDOW)
            return (('...' if start else '') + text[start:match.start()] + '['
                    + text[match.start():match.end()] + ']' + text[match.end():end]
                    + ('...' if end < len(text) else ''))
    return ''


def _row_to_run_error(row: sqlite3.Row) -> RunErrorRecord:
    return RunErrorRecord(**_run_error_fields(row))


def _run_error_fields(row: sqlite3.Row) -> dict[str, Any]:
    return dict(
        id=row['id'], run_id=row['run_id'], occurred_at=from_iso(row['occurred_at']), phase=row['phase'],
        severity=row['severity'], source_id=row['source_id'], pipeline_id=row['pipeline_id'],
        page_url=row['page_url'], target_url=row['target_url'], item_id=row['item_id'],
        external_id=row['external_id'], error_code=row['error_code'], http_status=row['http_status'],
        exception_type=row['exception_type'], message=row['message'], retryable=bool(row['retryable']),
        resolved_at=from_iso(row['resolved_at']))


def _row_to_item(r: sqlite3.Row) -> Item:
    return Item(
        id=r["id"], source_id=r["source_id"], kind=r["kind"], external_id=r["external_id"],
        url=r["url"], page_url=r["page_url"], title=r["title"], author=r["author"], summary=r["summary"],
        content=r["content"], content_truncated=bool(r["content_truncated"]), published=from_iso(r["published"]),
        fetched_at=from_iso(r["fetched_at"]), fingerprint=r["fingerprint"],
        updated_at=from_iso(r["updated_at"]), content_revision=r["content_revision"],
        meta=json.loads(r["meta"]), identity_policy=r["identity_policy"],
    )


def _row_to_persona(row: sqlite3.Row) -> PersonaView:
    return PersonaView(name=row['name'], version=row['version'], profile=row['profile'],
                       tags=json.loads(row['tags']), include=json.loads(row['include_keywords']),
                       exclude=json.loads(row['exclude_keywords']), hard_exclude=json.loads(row['hard_exclude']),
                       source=row['source'], note=row['note'],
                       created_at=from_iso(row['created_at']), tag_status=row['tag_status'],
                       tag_error=row['tag_error'])


def _row_to_evaluation(row: sqlite3.Row, prefix: str = '') -> Evaluation:
    data = {column: row[prefix + column] for column in _EVAL_COLUMNS}
    data['tags'] = json.loads(data['tags'])
    data['match_points'] = json.loads(data['match_points'])
    data['stage_scores'] = json.loads(data['stage_scores'])
    data['evaluated_at'], data['reported_at'] = from_iso(data['evaluated_at']), from_iso(data['reported_at'])
    return Evaluation.model_validate(data)


def _row_to_report(row: sqlite3.Row) -> ReportView:
    return ReportView(id=row['id'], pipeline_id=row['pipeline_id'], persona_version=row['persona_version'],
        kind=row['kind'], title=row['title'], markdown=row['markdown'], item_ids=json.loads(row['item_ids']),
        model=row['model'], usage=json.loads(row['usage']), cost=row['cost'], path=row['path'],
        created_at=from_iso(row['created_at']))
