"""本地 SQLite 已审白名单缓存与 CSV 审计报表模块.

核心作用：
1. 对已被判定为「保留」的正常评论持久化缓存（指纹不含相对时间，避免 '5分钟前' 变成 '1小时前' 后重复调 API 扣费）。
2. 导出带 UTF-8 BOM (utf-8-sig) 的 CSV 明细报表，Mac / Windows Excel 双击直开不乱码。
"""

from __future__ import annotations

import csv
import hashlib
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Set

from .config_loader import DB_PATH, REPORTS_DIR, ensure_runtime_dirs


@dataclass
class CommentItem:
    """从创作者中心评论列表单行提取的结构化评论."""

    index_on_page: int
    work_title: str
    user_name: str
    content: str
    publish_time: str = ""
    is_author: bool = False
    is_pinned: bool = False

    @property
    def fingerprint(self) -> str:
        """生成跨时间稳定的唯一指纹（不包含 '3分钟前' 等动态相对时间）."""
        norm_work = self.work_title.strip()
        norm_user = self.user_name.strip()
        norm_text = " ".join(self.content.strip().split())
        raw = f"{norm_work}||{norm_user}||{norm_text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass
class ReviewDecision:
    """单条评论的过滤判定结果."""

    comment: CommentItem
    action: str  # "DELETE" | "KEEP" | "SKIP"
    source: str  # "PROTECTED" | "CACHE_KEEP" | "RULE_EMOJI" | "RULE_KEYWORD" | "LLM" | "FALLBACK"
    reason: str
    is_high_intent: bool = False


@dataclass
class RunSummary:
    """单轮巡检汇总统计."""

    dry_run: bool
    scan_mode: str
    started_at: datetime = field(default_factory=datetime.now)
    scanned_count: int = 0
    cached_skip_count: int = 0
    protected_skip_count: int = 0
    rule_delete_count: int = 0
    llm_delete_count: int = 0
    llm_keep_count: int = 0
    actual_deleted_count: int = 0
    work_stats: Dict[str, int] = field(default_factory=dict)
    decisions: List[ReviewDecision] = field(default_factory=list)
    high_intent_leads: List[ReviewDecision] = field(default_factory=list)
    report_path: Path | None = None

    @property
    def total_marked_delete(self) -> int:
        return self.rule_delete_count + self.llm_delete_count


class StateStore:
    """SQLite 本地状态存储与 CSV 报表导出器."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        ensure_runtime_dirs()
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kept_comments (
                    fingerprint TEXT PRIMARY KEY,
                    work_title TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    reason TEXT,
                    is_high_intent INTEGER DEFAULT 0,
                    reviewed_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS deleted_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    work_title TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    reason TEXT,
                    dry_run INTEGER NOT NULL,
                    logged_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_deleted_logs_work_id
                ON deleted_logs (work_title, id DESC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS learned_keyword_candidates (
                    keyword TEXT PRIMARY KEY,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    sample_comment TEXT NOT NULL DEFAULT '',
                    promoted INTEGER NOT NULL DEFAULT 0,
                    ignored INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def has_kept_comment_containing(self, keyword: str) -> bool:
        """检查历史已审保留的真实用户评论中是否包含该关键词（用于防止自动回填误杀正常用户）."""
        kw = keyword.strip()
        if not kw:
            return True
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM kept_comments WHERE instr(content, ?) > 0 LIMIT 1",
                (kw,),
            ).fetchone()
        return row is not None

    def record_keyword_candidate(
        self,
        keyword: str,
        sample_comment: str,
        min_hits: int = 2,
    ) -> tuple[int, bool]:
        """累加 AI 提议的新水军候选词命中次数。返回 (当前累计次数, 本次是否刚达到回填阈值)."""
        kw = keyword.strip()
        if not kw:
            return (0, False)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sample = sample_comment.strip()[:120]
        threshold = max(1, int(min_hits))
        with self._connect() as conn:
            row = conn.execute(
                "SELECT hit_count, promoted, ignored FROM learned_keyword_candidates WHERE keyword = ?",
                (kw,),
            ).fetchone()
            if row:
                old_hits, promoted, ignored = int(row[0]), int(row[1]), int(row[2])
                if ignored or promoted:
                    return (old_hits, False)
                new_hits = old_hits + 1
                should_promote = new_hits >= threshold
                conn.execute(
                    """
                    UPDATE learned_keyword_candidates
                    SET hit_count = ?, sample_comment = ?, promoted = ?, updated_at = ?
                    WHERE keyword = ?
                    """,
                    (new_hits, sample, 1 if should_promote else 0, now_str, kw),
                )
                return (new_hits, should_promote)
            should_promote = 1 >= threshold
            conn.execute(
                """
                INSERT INTO learned_keyword_candidates
                (keyword, hit_count, sample_comment, promoted, ignored, updated_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (kw, 1, sample, 1 if should_promote else 0, now_str),
            )
            return (1, should_promote)

    def mark_removed_keywords_ignored(self, removed_keywords: List[str]) -> None:
        """用户手动从直删词库删除某词时，将其标为忽略，避免 AI 后续再自动加回."""
        clean = [str(k).strip() for k in removed_keywords if str(k).strip()]
        if not clean:
            return
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            for kw in clean:
                conn.execute(
                    """
                    INSERT INTO learned_keyword_candidates
                    (keyword, hit_count, sample_comment, promoted, ignored, updated_at)
                    VALUES (?, 0, '', 0, 1, ?)
                    ON CONFLICT(keyword) DO UPDATE SET ignored = 1, promoted = 0, updated_at = ?
                    """,
                    (kw, now_str, now_str),
                )

    def get_kept_fingerprints(self, fingerprints: List[str]) -> Set[str]:
        """批量查询哪些评论已经在历史巡检中被判定为【保留】."""
        if not fingerprints:
            return set()
        placeholders = ",".join("?" for _ in fingerprints)
        query = f"SELECT fingerprint FROM kept_comments WHERE fingerprint IN ({placeholders})"
        with self._connect() as conn:
            rows = conn.execute(query, fingerprints).fetchall()
        return {row[0] for row in rows}

    def remove_kept_fingerprints(self, fingerprints: List[str]) -> None:
        """当历史保留的评论命中了新增的 0-Token 直删规则时，将其移出白名单缓存."""
        if not fingerprints:
            return
        placeholders = ",".join("?" for _ in fingerprints)
        with self._connect() as conn:
            conn.execute(
                f"DELETE FROM kept_comments WHERE fingerprint IN ({placeholders})",
                fingerprints,
            )

    def save_kept_decisions(self, decisions: List[ReviewDecision]) -> None:
        """将本页新判定为【保留】的评论写入白名单缓存，下次巡检直接跳过."""
        keep_items = [d for d in decisions if d.action == "KEEP"]
        if not keep_items:
            return
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            (
                d.comment.fingerprint,
                d.comment.work_title,
                d.comment.user_name,
                d.comment.content,
                d.reason,
                1 if d.is_high_intent else 0,
                now_str,
            )
            for d in keep_items
        ]
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO kept_comments
                (fingerprint, work_title, user_name, content, reason, is_high_intent, reviewed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def log_deleted_decisions(self, decisions: List[ReviewDecision], dry_run: bool) -> None:
        """记录被判定删除（或试运行拟删除）的水贴日志."""
        del_items = [d for d in decisions if d.action == "DELETE"]
        if not del_items:
            return
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            (
                d.comment.fingerprint,
                d.comment.work_title,
                d.comment.user_name,
                d.comment.content,
                d.source,
                d.reason,
                1 if dry_run else 0,
                now_str,
            )
            for d in del_items
        ]
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO deleted_logs
                (fingerprint, work_title, user_name, content, source, reason, dry_run, logged_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def export_csv_report(self, summary: RunSummary) -> Path | None:
        """导出本轮判定明细 CSV（utf-8-sig 编码，Win/Mac Excel 直接打开不乱码）."""
        if not summary.decisions:
            return None
        ensure_runtime_dirs()
        ts = summary.started_at.strftime("%Y%m%d_%H%M%S")
        mode_tag = "试运行" if summary.dry_run else "正式清理"
        report_file = REPORTS_DIR / f"清评报告_{mode_tag}_{ts}.csv"

        with report_file.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "动作",
                    "高意向潜客",
                    "判定来源",
                    "判定原因",
                    "所属作品",
                    "评论用户",
                    "评论内容",
                    "页面显示时间",
                ]
            )
            for d in summary.decisions:
                action_cn = {
                    "DELETE": "拟删除(试运行)" if summary.dry_run else "已删除",
                    "KEEP": "保留",
                    "SKIP": "跳过",
                }.get(d.action, d.action)
                writer.writerow(
                    [
                        action_cn,
                        "★是" if d.is_high_intent else "",
                        d.source,
                        d.reason,
                        d.comment.work_title,
                        d.comment.user_name,
                        d.comment.content,
                        d.comment.publish_time,
                    ]
                )
        summary.report_path = report_file
        return report_file


    def get_deletion_metrics(self) -> Dict[str, int]:
        """查询今日已正式删除条数与历史累计正式删除条数."""
        today_prefix = datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            today_cnt = conn.execute(
                "SELECT COUNT(*) FROM deleted_logs WHERE dry_run = 0 AND logged_at LIKE ?",
                (f"{today_prefix}%",),
            ).fetchone()[0]
            total_cnt = conn.execute(
                "SELECT COUNT(*) FROM deleted_logs WHERE dry_run = 0"
            ).fetchone()[0]
        return {"today_deleted": int(today_cnt), "total_deleted": int(total_cnt)}

    def query_deleted_logs(
        self,
        work_title: str = "",
        page: int = 1,
        page_size: int = 15,
    ) -> Dict[str, object]:
        """按作品筛选并分页查询删除记录（严格按最新删除排在最上方：ORDER BY id DESC）."""
        safe_page = max(1, int(page))
        safe_size = max(5, min(100, int(page_size)))
        offset = (safe_page - 1) * safe_size
        work_filter = work_title.strip()

        with self._connect() as conn:
            # 获取所有已有记录的作品列表供前端下拉框筛选
            work_rows = conn.execute(
                "SELECT DISTINCT work_title FROM deleted_logs WHERE work_title != '' ORDER BY id DESC"
            ).fetchall()
            distinct_works = [r[0] for r in work_rows]

            if work_filter:
                total = conn.execute(
                    "SELECT COUNT(*) FROM deleted_logs WHERE work_title = ?",
                    (work_filter,),
                ).fetchone()[0]
                rows = conn.execute(
                    """
                    SELECT id, work_title, user_name, content, source, reason, dry_run, logged_at
                    FROM deleted_logs
                    WHERE work_title = ?
                    ORDER BY id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (work_filter, safe_size, offset),
                ).fetchall()
            else:
                total = conn.execute("SELECT COUNT(*) FROM deleted_logs").fetchone()[0]
                rows = conn.execute(
                    """
                    SELECT id, work_title, user_name, content, source, reason, dry_run, logged_at
                    FROM deleted_logs
                    ORDER BY id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (safe_size, offset),
                ).fetchall()

        total_int = int(total)
        total_pages = max(1, (total_int + safe_size - 1) // safe_size)
        items = [
            {
                "id": r[0],
                "work_title": r[1],
                "user_name": r[2],
                "content": r[3],
                "source": r[4],
                "reason": r[5],
                "dry_run": bool(r[6]),
                "logged_at": r[7],
            }
            for r in rows
        ]
        return {
            "items": items,
            "total": total_int,
            "page": safe_page,
            "page_size": safe_size,
            "total_pages": total_pages,
            "works": distinct_works,
        }
