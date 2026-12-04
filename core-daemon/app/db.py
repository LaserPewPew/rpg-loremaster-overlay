"""SQLite + FTS5 episodic memory store for entities, raw OCR events, and session summaries."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .schemas import (
    ContextSearchResult,
    DossierUpsertItem,
    EntityDossier,
    EventRecord,
    SceneArtifactRecord,
)

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)

# Game window title heuristics for matching active RPG process titles
_GAME_WINDOW_HINTS: tuple[tuple[str, str], ...] = (
    ("morrowind", "Morrowind"),
    ("openmw", "Morrowind"),
    ("kingdom come", "Kingdom Come: Deliverance II"),
    ("kcd2", "Kingdom Come: Deliverance II"),
    ("banquet for fools", "Banquet for Fools"),
)


def infer_game_title(active_window: str | None) -> str:
    """Infer canonical game title from active window title, if recognizable."""
    if not active_window:
        return ""
    lowered = active_window.lower()
    for needle, canonical in _GAME_WINDOW_HINTS:
        if needle in lowered:
            return canonical
    return active_window.strip()


def _sanitize_fts_query(raw_terms: list[str], max_tokens: int = 10) -> str:
    """Convert arbitrary OCR/user text into a safe FTS5 OR query."""
    tokens: list[str] = []
    seen: set[str] = set()
    for term in raw_terms:
        if not term:
            continue
        for tok in _WORD_RE.findall(term):
            norm = tok.lower()
            if len(norm) < 2 or norm in seen:
                continue
            seen.add(norm)
            tokens.append(f'"{tok}"*')
            if len(tokens) >= max_tokens:
                return " OR ".join(tokens)
    return " OR ".join(tokens)


class MemoryStore:
    """Thread-safe SQLite + FTS5 storage for NPC dossiers and chronological RPG logs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                PRAGMA synchronous = NORMAL;
                PRAGMA foreign_keys = ON;

                CREATE TABLE IF NOT EXISTS entities_dossier (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_title TEXT NOT NULL,
                    entity_name TEXT NOT NULL,
                    aliases TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    summary_points_json TEXT NOT NULL DEFAULT '[]',
                    summary_text TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_entities_game_name
                    ON entities_dossier (game_title, entity_name);

                CREATE VIRTUAL TABLE IF NOT EXISTS entities_fts USING fts5(
                    entity_name,
                    aliases,
                    status,
                    summary_text,
                    game_title,
                    content='entities_dossier',
                    content_rowid='id',
                    tokenize='unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS entities_ai AFTER INSERT ON entities_dossier BEGIN
                    INSERT INTO entities_fts(rowid, entity_name, aliases, status, summary_text, game_title)
                    VALUES (new.id, new.entity_name, new.aliases, new.status, new.summary_text, new.game_title);
                END;

                CREATE TRIGGER IF NOT EXISTS entities_ad AFTER DELETE ON entities_dossier BEGIN
                    INSERT INTO entities_fts(entities_fts, rowid, entity_name, aliases, status, summary_text, game_title)
                    VALUES ('delete', old.id, old.entity_name, old.aliases, old.status, old.summary_text, old.game_title);
                END;

                CREATE TRIGGER IF NOT EXISTS entities_au AFTER UPDATE ON entities_dossier BEGIN
                    INSERT INTO entities_fts(entities_fts, rowid, entity_name, aliases, status, summary_text, game_title)
                    VALUES ('delete', old.id, old.entity_name, old.aliases, old.status, old.summary_text, old.game_title);
                    INSERT INTO entities_fts(rowid, entity_name, aliases, status, summary_text, game_title)
                    VALUES (new.id, new.entity_name, new.aliases, new.status, new.summary_text, new.game_title);
                END;

                CREATE TABLE IF NOT EXISTS events_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    active_window_title TEXT NOT NULL DEFAULT '',
                    phash TEXT NOT NULL DEFAULT '',
                    speaker_name TEXT,
                    raw_text TEXT NOT NULL,
                    is_summarized INTEGER NOT NULL DEFAULT 0
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
                    speaker_name,
                    raw_text,
                    active_window_title,
                    content='events_log',
                    content_rowid='id',
                    tokenize='unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events_log BEGIN
                    INSERT INTO events_fts(rowid, speaker_name, raw_text, active_window_title)
                    VALUES (new.id, COALESCE(new.speaker_name, ''), new.raw_text, new.active_window_title);
                END;

                CREATE TRIGGER IF NOT EXISTS events_ad AFTER DELETE ON events_log BEGIN
                    INSERT INTO events_fts(events_fts, rowid, speaker_name, raw_text, active_window_title)
                    VALUES ('delete', old.id, COALESCE(old.speaker_name, ''), old.raw_text, old.active_window_title);
                END;

                CREATE TRIGGER IF NOT EXISTS events_au AFTER UPDATE ON events_log BEGIN
                    INSERT INTO events_fts(events_fts, rowid, speaker_name, raw_text, active_window_title)
                    VALUES ('delete', old.id, COALESCE(old.speaker_name, ''), old.raw_text, old.active_window_title);
                    INSERT INTO events_fts(rowid, speaker_name, raw_text, active_window_title)
                    VALUES (new.id, COALESCE(new.speaker_name, ''), new.raw_text, new.active_window_title);
                END;

                CREATE TABLE IF NOT EXISTS session_summaries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_title TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    bullet_points_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scene_artifacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    artifact_uid TEXT NOT NULL UNIQUE,
                    timestamp TEXT NOT NULL,
                    game_title TEXT NOT NULL DEFAULT '',
                    active_window_title TEXT NOT NULL DEFAULT '',
                    profile_name TEXT NOT NULL DEFAULT 'default',
                    trigger_source TEXT NOT NULL DEFAULT 'manual',
                    phash TEXT NOT NULL DEFAULT '',
                    speaker_name TEXT,
                    ocr_text TEXT NOT NULL DEFAULT '',
                    artifact_dir TEXT NOT NULL,
                    collage_path TEXT NOT NULL,
                    markdown_path TEXT NOT NULL,
                    processing_status TEXT NOT NULL DEFAULT 'pending',
                    processed_at TEXT,
                    analysis_notes TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_artifacts_status_ts
                    ON scene_artifacts (processing_status, timestamp DESC);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _upsert_entity_locked(
        self,
        *,
        game_title: str,
        entity_name: str,
        status: str,
        summary_points: list[str],
        aliases: str = "",
    ) -> int:
        now_iso = datetime.now(timezone.utc).isoformat()
        points_json = json.dumps(summary_points, ensure_ascii=False)
        summary_text = " | ".join(summary_points)
        cur = self._conn.execute(
            """
            INSERT INTO entities_dossier (
                game_title, entity_name, aliases, status, summary_points_json, summary_text, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_title, entity_name) DO UPDATE SET
                aliases = CASE WHEN excluded.aliases != '' THEN excluded.aliases ELSE entities_dossier.aliases END,
                status = excluded.status,
                summary_points_json = excluded.summary_points_json,
                summary_text = excluded.summary_text,
                updated_at = excluded.updated_at
            RETURNING id
            """,
            (game_title, entity_name, aliases, status, points_json, summary_text, now_iso),
        )
        row = cur.fetchone()
        return int(row["id"])

    def upsert_entity(
        self,
        *,
        game_title: str,
        entity_name: str,
        status: str,
        summary_points: list[str],
        aliases: str = "",
    ) -> int:
        """Insert or update an NPC/entity dossier entry."""
        with self._lock:
            entity_id = self._upsert_entity_locked(
                game_title=game_title,
                entity_name=entity_name,
                status=status,
                summary_points=summary_points,
                aliases=aliases,
            )
            self._conn.commit()
            return entity_id

    def log_event(
        self,
        *,
        raw_text: str,
        active_window_title: str = "",
        phash: str = "",
        speaker_name: str | None = None,
        timestamp: str | None = None,
    ) -> int:
        """Append a chronological event record into events_log (and events_fts via trigger)."""
        ts = timestamp or datetime.now(timezone.utc).isoformat()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO events_log (timestamp, active_window_title, phash, speaker_name, raw_text)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ts, active_window_title, phash, speaker_name, raw_text),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def _row_to_dossier(self, row: sqlite3.Row) -> EntityDossier:
        return EntityDossier(
            id=int(row["id"]),
            game_title=row["game_title"],
            entity_name=row["entity_name"],
            aliases=row["aliases"],
            status=row["status"],
            summary_points=json.loads(row["summary_points_json"] or "[]"),
            updated_at=row["updated_at"],
        )

    def _row_to_event(self, row: sqlite3.Row) -> EventRecord:
        return EventRecord(
            id=int(row["id"]),
            timestamp=row["timestamp"],
            active_window_title=row["active_window_title"],
            phash=row["phash"],
            speaker_name=row["speaker_name"],
            raw_text=row["raw_text"],
            is_summarized=bool(row["is_summarized"]),
        )

    def _row_to_artifact(self, row: sqlite3.Row) -> SceneArtifactRecord:
        return SceneArtifactRecord(
            id=int(row["id"]),
            artifact_uid=row["artifact_uid"],
            timestamp=row["timestamp"],
            game_title=row["game_title"],
            active_window_title=row["active_window_title"],
            profile_name=row["profile_name"],
            trigger_source=row["trigger_source"],
            phash=row["phash"],
            speaker_name=row["speaker_name"],
            ocr_text=row["ocr_text"],
            artifact_dir=row["artifact_dir"],
            collage_path=row["collage_path"],
            markdown_path=row["markdown_path"],
            processing_status=row["processing_status"],
            processed_at=row["processed_at"],
            analysis_notes=row["analysis_notes"],
        )

    def save_artifact_record(self, record: SceneArtifactRecord) -> SceneArtifactRecord:
        """Persist a Scene Artifact metadata record with initial pending status."""
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO scene_artifacts (
                    artifact_uid, timestamp, game_title, active_window_title,
                    profile_name, trigger_source, phash, speaker_name, ocr_text,
                    artifact_dir, collage_path, markdown_path,
                    processing_status, processed_at, analysis_notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING *
                """,
                (
                    record.artifact_uid,
                    record.timestamp,
                    record.game_title,
                    record.active_window_title,
                    record.profile_name,
                    record.trigger_source,
                    record.phash,
                    record.speaker_name,
                    record.ocr_text,
                    record.artifact_dir,
                    record.collage_path,
                    record.markdown_path,
                    record.processing_status,
                    record.processed_at,
                    record.analysis_notes,
                ),
            )
            row = cur.fetchone()
            self._conn.commit()
            return self._row_to_artifact(row)

    def get_last_artifact_phash(self, game_title: str) -> str | None:
        """Return the most recent artifact perceptual hash for the given game title."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT phash FROM scene_artifacts
                WHERE lower(game_title) = lower(?) AND phash != ''
                ORDER BY id DESC
                LIMIT 1
                """,
                (game_title,),
            ).fetchone()
            return str(row["phash"]) if row else None

    def list_artifacts(
        self,
        *,
        status: str | None = None,
        game_title: str | None = None,
        limit: int = 20,
    ) -> list[SceneArtifactRecord]:
        """Query queued/processed Scene Artifacts."""
        clauses: list[str] = []
        params: list[object] = []
        if status:
            clauses.append("processing_status = ?")
            params.append(status)
        if game_title:
            clauses.append("lower(game_title) = lower(?)")
            params.append(game_title)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM scene_artifacts
                {where_sql}
                ORDER BY id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_artifact(r) for r in rows]

    def _mark_artifact_locked(
        self,
        artifact_uid: str,
        *,
        analysis_notes: str = "",
        status: str = "processed",
    ) -> bool:
        now_iso = datetime.now(timezone.utc).isoformat()
        cur = self._conn.execute(
            """
            UPDATE scene_artifacts
            SET processing_status = ?,
                processed_at = ?,
                analysis_notes = CASE WHEN ? != '' THEN ? ELSE analysis_notes END
            WHERE artifact_uid = ?
            """,
            (status, now_iso, analysis_notes, analysis_notes, artifact_uid),
        )
        return cur.rowcount > 0

    def mark_artifact_processed(
        self,
        artifact_uid: str,
        analysis_notes: str = "",
        status: str = "processed",
    ) -> bool:
        """Update artifact processing status (for Antigravity or deferred batch worker)."""
        with self._lock:
            updated = self._mark_artifact_locked(
                artifact_uid,
                analysis_notes=analysis_notes,
                status=status,
            )
            self._conn.commit()
            return updated

    def import_dossiers(
        self,
        dossiers: list[DossierUpsertItem],
        artifact_uids: list[str] | None = None,
        analysis_notes: str = "",
    ) -> dict[str, int]:
        """Atomically import synthesized NPC dossiers and mark source artifacts processed."""
        upserted = 0
        marked = 0
        with self._lock:
            for item in dossiers:
                self._upsert_entity_locked(
                    game_title=item.game_title,
                    entity_name=item.entity_name,
                    status=item.status,
                    summary_points=item.summary_points,
                    aliases=item.aliases,
                )
                upserted += 1
            for uid in artifact_uids or []:
                if self._mark_artifact_locked(uid, analysis_notes=analysis_notes, status="processed"):
                    marked += 1
            self._conn.commit()
        return {"upserted_dossiers": upserted, "marked_artifacts": marked}

    def search_entity_context(
        self,
        query_name: str | None,
        raw_ocr_text: str,
        active_window: str | None = None,
        limit: int = 5,
    ) -> ContextSearchResult:
        """Search exact/alias dossier matches and SQLite FTS5 across dossiers and event logs."""
        inferred_game = infer_game_title(active_window)
        dossiers: list[EntityDossier] = []
        seen_dossier_ids: set[int] = set()
        recent_events: list[EventRecord] = []

        with self._lock:
            if query_name:
                name_clean = query_name.strip().lower()
                rows = self._conn.execute(
                    """
                    SELECT * FROM entities_dossier
                    WHERE lower(entity_name) = ? OR lower(aliases) LIKE ?
                    ORDER BY CASE WHEN lower(game_title) = lower(?) THEN 0 ELSE 1 END, updated_at DESC
                    LIMIT ?
                    """,
                    (name_clean, f"%{name_clean}%", inferred_game, limit),
                ).fetchall()
                for row in rows:
                    dossier = self._row_to_dossier(row)
                    dossiers.append(dossier)
                    seen_dossier_ids.add(dossier.id)

            fts_query = _sanitize_fts_query([query_name or "", raw_ocr_text])
            if fts_query:
                fts_rows = self._conn.execute(
                    """
                    SELECT d.*, bm25(entities_fts) AS rank
                    FROM entities_fts
                    JOIN entities_dossier d ON d.id = entities_fts.rowid
                    WHERE entities_fts MATCH ?
                    ORDER BY CASE WHEN lower(d.game_title) = lower(?) THEN 0 ELSE 1 END, rank
                    LIMIT ?
                    """,
                    (fts_query, inferred_game, limit),
                ).fetchall()
                for row in fts_rows:
                    dossier = self._row_to_dossier(row)
                    if dossier.id not in seen_dossier_ids:
                        dossiers.append(dossier)
                        seen_dossier_ids.add(dossier.id)

                event_rows = self._conn.execute(
                    """
                    SELECT e.*, bm25(events_fts) AS rank
                    FROM events_fts
                    JOIN events_log e ON e.id = events_fts.rowid
                    WHERE events_fts MATCH ?
                    ORDER BY rank, e.id DESC
                    LIMIT ?
                    """,
                    (fts_query, limit),
                ).fetchall()
                recent_events = [self._row_to_event(r) for r in event_rows]

        return ContextSearchResult(
            dossiers=dossiers[:limit],
            recent_events=recent_events[:limit],
            inferred_game=inferred_game,
        )

    def seed_demo_data(self) -> None:
        """Seed initial RPG dossiers & logs when empty so Stage 1 can be tested immediately."""
        with self._lock:
            count = self._conn.execute("SELECT COUNT(*) FROM entities_dossier").fetchone()[0]
            if count > 0:
                return

        demo_entities = [
            {
                "game_title": "Morrowind",
                "entity_name": "Jiub",
                "aliases": "Saint Jiub",
                "status": "Former fellow prisoner on the Imperial ship",
                "summary_points": [
                    "Woke you up in the hold of the prison ship near Seyda Neen.",
                    "Advised staying quiet and waiting for the guard before heading topside.",
                ],
            },
            {
                "game_title": "Morrowind",
                "entity_name": "Sellus Gravius",
                "aliases": "Captain Sellus Gravius",
                "status": "Imperial officer, Seyda Neen Census and Excise Office",
                "summary_points": [
                    "Processed your release papers and handed you a sealed package for Balmora.",
                    "Directed you to find Caius Cosades near the Odai River.",
                ],
            },
            {
                "game_title": "Morrowind",
                "entity_name": "Caius Cosades",
                "aliases": "Caius, Blades Grandmaster",
                "status": "Blades Spymaster in Vvardenfell (Balmora)",
                "summary_points": [
                    "Accepted the sealed orders from the Imperial Census Office in his Balmora house.",
                    "Instructed you to gather local rumors about the Sixth House and Nerevarine cult.",
                ],
            },
            {
                "game_title": "Kingdom Come: Deliverance II",
                "entity_name": "Hans Capon",
                "aliases": "Sir Hans Capon, Jan Ptacek",
                "status": "Nobleman of Rattay, Henry's companion",
                "summary_points": [
                    "Rode with you toward Trosky carrying a letter for Lord Bergow before the pond ambush.",
                    "Parted ways with you in Troskowitz after an argument over next steps.",
                ],
            },
            {
                "game_title": "Kingdom Come: Deliverance II",
                "entity_name": "Blacksmith Radovan",
                "aliases": "Radovan, Radovan of Tachov",
                "status": "Blacksmith in Tachov village",
                "summary_points": [
                    "Offered a recommendation for the Semine wedding in exchange for smithy help.",
                    "Asked you to track down a missing iron cart and forge a hunting sword.",
                ],
            },
            {
                "game_title": "Banquet for Fools",
                "entity_name": "Lord Virren",
                "aliases": "Virren",
                "status": "Estate holder on the coast of Inoverna",
                "summary_points": [
                    "Hired your party to investigate missing farmers and unrest in the northern valley.",
                    "Promised provisions and passage aboard a merchant vessel after your report.",
                ],
            },
        ]
        for entity in demo_entities:
            self.upsert_entity(**entity)

        self.log_event(
            active_window_title="Morrowind",
            speaker_name="Sellus Gravius",
            raw_text="Sellus Gravius: Deliver these papers to Caius Cosades in Balmora, and keep a low profile.",
        )
        self.log_event(
            active_window_title="Kingdom Come: Deliverance II",
            speaker_name="Hans Capon",
            raw_text="Hans Capon: Henry, after that ambush by the rocks we're left without horses or our letter.",
        )
        self.log_event(
            active_window_title="Kingdom Come: Deliverance II",
            speaker_name="Blacksmith Radovan",
            raw_text="Blacksmith Radovan: Bring me good steel from Tachov, and we'll talk about that wedding invitation.",
        )
