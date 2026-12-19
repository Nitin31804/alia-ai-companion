"""Owner-scoped storage with sliding-window history and hybrid RAG (SQLite FTS5 + optional vectors)."""
import math
import os
import re
import sqlite3
from array import array
from contextlib import contextmanager
from pathlib import Path

_TOKEN_RE = re.compile(r'[\w]+', re.UNICODE)
_STOP_WORDS = frozenset({
    'the', 'and', 'for', 'that', 'this', 'with', 'from', 'your', 'you', 'are',
    'was', 'were', 'have', 'has', 'had', 'what', 'when', 'where', 'which', 'who',
    'how', 'why', 'did', 'does', 'can', 'could', 'would', 'should', 'will',
    'about', 'into', 'tell', 'know', 'just', 'like', 'some', 'more', 'please',
})


def retention_days():
    try:
        days = int(os.getenv('ALIA_RETENTION_DAYS', '30'))
    except ValueError as exc:
        raise RuntimeError('ALIA_RETENTION_DAYS must be an integer.') from exc
    if not 0 <= days <= 3650:
        raise RuntimeError('ALIA_RETENTION_DAYS must be between 0 and 3650.')
    return days


@contextmanager
def connection():
    path = Path(os.getenv('ALIA_DB_PATH', str(Path(__file__).parent / 'data' / 'alia.db')))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def _pack_vector(vector: list[float]) -> bytes:
    arr = array('f', (float(x) for x in vector))
    return arr.tobytes()


def _unpack_vector(blob: bytes) -> list[float]:
    arr = array('f')
    arr.frombytes(blob)
    return list(arr)


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _build_fts_query(text: str) -> str:
    tokens = []
    seen = set()
    for match in _TOKEN_RE.findall(text.casefold()):
        if len(match) < 3 or match in _STOP_WORDS or match in seen:
            continue
        seen.add(match)
        tokens.append(f'"{match}"')
        if len(tokens) >= 12:
            break
    return ' OR '.join(tokens)


def purge_expired_turns():
    days = retention_days()
    if not days:
        return 0
    with connection() as db:
        stale_ids = [
            row['id']
            for row in db.execute(
                "SELECT id FROM turns WHERE created_at < datetime('now', ?)",
                (f'-{days} days',),
            ).fetchall()
        ]
        if not stale_ids:
            return 0
        placeholders = ','.join('?' for _ in stale_ids)
        db.execute(f'DELETE FROM turns_fts WHERE turn_id IN ({placeholders})', stale_ids)
        db.execute(f'DELETE FROM turn_embeddings WHERE turn_id IN ({placeholders})', stale_ids)
        cursor = db.execute(f'DELETE FROM turns WHERE id IN ({placeholders})', stale_ids)
        return cursor.rowcount


def init_db():
    with connection() as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('''CREATE TABLE IF NOT EXISTS turns (
            id INTEGER PRIMARY KEY, owner TEXT NOT NULL, chat TEXT NOT NULL,
            request TEXT NOT NULL, user TEXT NOT NULL, assistant TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(owner, chat, request))''')
        db.execute('CREATE INDEX IF NOT EXISTS owner_chat ON turns(owner, chat, id)')
        db.execute('''CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
            turn_id UNINDEXED,
            owner UNINDEXED,
            chat UNINDEXED,
            content,
            tokenize='porter unicode61'
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS turn_embeddings (
            turn_id INTEGER PRIMARY KEY,
            owner TEXT NOT NULL,
            chat TEXT NOT NULL,
            vector BLOB NOT NULL
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS emb_owner ON turn_embeddings(owner, turn_id)')
        # Backfill any pre-existing turns missing from the FTS5 index
        db.execute('''
            INSERT INTO turns_fts(turn_id, owner, chat, content)
            SELECT t.id, t.owner, t.chat, t.user || char(10) || t.assistant
            FROM turns t
            WHERE NOT EXISTS (SELECT 1 FROM turns_fts f WHERE f.turn_id = t.id)
        ''')
    purge_expired_turns()


def check():
    with connection() as db:
        db.execute('SELECT id FROM turns LIMIT 1').fetchone()


def get_turn(owner, chat, request):
    with connection() as db:
        row = db.execute(
            'SELECT user, assistant FROM turns WHERE owner=? AND chat=? AND request=?',
            (owner, chat, request),
        ).fetchone()
        return dict(row) if row else None


def history_with_ids(owner, chat, limit=10):
    with connection() as db:
        rows = db.execute(
            'SELECT id, user, assistant FROM turns WHERE owner=? AND chat=? ORDER BY id DESC LIMIT ?',
            (owner, chat, limit),
        ).fetchall()
    ordered = list(reversed(rows))
    messages = [
        message
        for row in ordered
        for message in (
            {'role': 'user', 'content': row['user']},
            {'role': 'assistant', 'content': row['assistant']},
        )
    ]
    return messages, {row['id'] for row in ordered}


def history(owner, chat):
    messages, _ = history_with_ids(owner, chat)
    return messages


def save_turn(owner, chat, request, user, assistant, embedding: list[float] | None = None):
    with connection() as db:
        cursor = db.execute(
            'INSERT OR IGNORE INTO turns(owner,chat,request,user,assistant) VALUES (?,?,?,?,?)',
            (owner, chat, request, user, assistant),
        )
        if cursor.rowcount > 0:
            turn_id = cursor.lastrowid
            db.execute(
                'INSERT INTO turns_fts(turn_id, owner, chat, content) VALUES (?,?,?,?)',
                (turn_id, owner, chat, f'{user}\n{assistant}'),
            )
            if embedding:
                db.execute(
                    'INSERT OR REPLACE INTO turn_embeddings(turn_id, owner, chat, vector) VALUES (?,?,?,?)',
                    (turn_id, owner, chat, _pack_vector(embedding)),
                )
            return turn_id
        return None


def retrieve_memories(
    owner: str,
    query: str,
    query_embedding: list[float] | None = None,
    exclude_ids: set[int] | None = None,
    limit: int = 3,
    min_semantic_score: float = 0.55,
) -> list[dict]:
    """Owner-scoped Reciprocal Rank Fusion over SQLite FTS5 BM25 + optional cosine similarity."""
    excluded = exclude_ids or set()
    rrf_scores: dict[int, float] = {}
    k = 60.0

    with connection() as db:
        # 1. Lexical retrieval via SQLite FTS5 BM25
        fts_query = _build_fts_query(query)
        if fts_query:
            try:
                fts_rows = db.execute(
                    '''
                    SELECT turn_id
                    FROM turns_fts
                    WHERE turns_fts MATCH ? AND owner = ?
                    ORDER BY bm25(turns_fts)
                    LIMIT 20
                    ''',
                    (fts_query, owner),
                ).fetchall()
                rank = 0
                for row in fts_rows:
                    tid = row['turn_id']
                    if tid in excluded:
                        continue
                    rank += 1
                    rrf_scores[tid] = rrf_scores.get(tid, 0.0) + 1.0 / (k + rank)
            except sqlite3.OperationalError:
                pass

        # 2. Semantic retrieval via cosine similarity over stored embeddings (bounded to latest 500 per owner)
        if query_embedding:
            emb_rows = db.execute(
                '''
                SELECT turn_id, vector
                FROM turn_embeddings
                WHERE owner = ?
                ORDER BY turn_id DESC
                LIMIT 500
                ''',
                (owner,),
            ).fetchall()
            scored = []
            for row in emb_rows:
                tid = row['turn_id']
                if tid in excluded:
                    continue
                sim = _cosine_similarity(query_embedding, _unpack_vector(row['vector']))
                if sim >= min_semantic_score:
                    scored.append((sim, tid))
            scored.sort(reverse=True)
            for rank, (_sim, tid) in enumerate(scored[:20], start=1):
                rrf_scores[tid] = rrf_scores.get(tid, 0.0) + 1.0 / (k + rank)

        if not rrf_scores:
            return []

        top_ids = [tid for tid, _ in sorted(rrf_scores.items(), key=lambda item: item[1], reverse=True)[:limit]]
        placeholders = ','.join('?' for _ in top_ids)
        rows = db.execute(
            f'SELECT id, chat, user, assistant FROM turns WHERE owner = ? AND id IN ({placeholders})',
            [owner, *top_ids],
        ).fetchall()
        by_id = {row['id']: dict(row) for row in rows}
        return [
            {
                'turn_id': tid,
                'chat': by_id[tid]['chat'],
                'user': by_id[tid]['user'],
                'assistant': by_id[tid]['assistant'],
                'score': round(rrf_scores[tid], 5),
            }
            for tid in top_ids
            if tid in by_id
        ]


def delete_chat(owner, chat):
    with connection() as db:
        db.execute('PRAGMA secure_delete=ON')
        ids = [
            row['id']
            for row in db.execute('SELECT id FROM turns WHERE owner=? AND chat=?', (owner, chat)).fetchall()
        ]
        if ids:
            placeholders = ','.join('?' for _ in ids)
            db.execute(f'DELETE FROM turns_fts WHERE turn_id IN ({placeholders})', ids)
            db.execute(f'DELETE FROM turn_embeddings WHERE turn_id IN ({placeholders})', ids)
        db.execute('DELETE FROM turns WHERE owner=? AND chat=?', (owner, chat))
