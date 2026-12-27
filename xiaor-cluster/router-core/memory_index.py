"""Local long-term memory index (M1): chunk Markdown / chat sources into SQLite FTS5 and search.

Chinese text is indexed as overlapping character bigrams on top of the unicode61 tokenizer, so
BM25 works without jieba or any third-party package. Vector search (M3) plugs into ``search``.

CLI:  python3 memory_index.py refresh [--force] | search <query> | stats
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import xiaor_config as xc

SCHEMA_VERSION = "2"
MAX_CHARS = 600
HALF_LIFE_DAYS = 60.0
REFRESH_MAX_AGE = 120
BM25_LIMIT = 300
QUOTA_SOURCES = ("chat", "workspace")
DEFAULT_CONFIG = {
    "vec_weight": 0.8,           # semantic share; median-normalized fusion preserves exact BM25 hits
    "half_life_days": 60.0,
    "auto_recall_threshold": 0.5,
    "vec_floor": 0.35,           # cosine below this counts as unrelated for bge-zh
    "vec_span": 0.45,
    "memvec_url": "http://127.0.0.1:8791",
}
NO_DECAY = {"memory", "profile", "facts", "rules", "topic"}
SOURCE_WEIGHT = {
    "memory": 1.35, "rules": 1.25, "facts": 1.20, "profile": 1.15, "episode": 1.08,
    "daily": 1.05, "topic": 1.05, "shared": 0.92, "chat": 0.78, "workspace": 0.70,
    "digest": 0.80, "dream": 0.60, "archive": 0.60,
}
# Session titles that are notification plumbing, not conversations worth remembering.
SKIP_SESSION_TITLES = ("待办发送前核实", "待决通知整理", "历史通知整理", "debug")
SECRET_PATTERNS = re.compile(
    r"(?i)(sk-[a-z0-9_\-]{16,}|ghp_[a-z0-9]{20,}|xox[abp]-[a-z0-9\-]{10,}|AKIA[0-9A-Z]{16}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|bearer\s+[a-z0-9._\-]{20,}|"
    r"(?:password|passwd|token|secret|api[_-]?key)\s*[:=]\s*\S{6,})"
)
SKIP_PATH_PARTS = ("/secrets/", "/.ssh/", "/.git/", "/session-env/", "/health/", "/antigravity-cli/")

_CJK = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_TOKEN = re.compile(rf"[{_CJK}]+|[A-Za-z0-9]+")
_CJK_RUN = re.compile(rf"[{_CJK}]+")
_DATE = re.compile(r"(20\d\d-\d\d-\d\d)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_SENT = re.compile(r"(?<=[。；;！!？?])")
_QUERY_NOISE = re.compile(
    r"什么时候|什么|上次|之前|以前|哪些|哪个|有没有|是不是|怎么样|怎么|如何|多少|几点|来着|还记得|记得|一下|请问|"
    r"你知道|告诉我|帮我|查一下|查查|看看|当时|后来|的话|[吗呢吧么啊呀?？。，,！!、：:]"
)
_STOP_BIGRAMS = {"我们", "你们", "这个", "那个", "就是", "然后", "还有", "可以", "一个", "我的", "你的",
                 "的时", "时候", "现在", "定的", "说的", "的是", "了吗", "是什", "没有", "不是", "一下"}


# ---------------------------------------------------------------- text helpers

KIRO = re.compile(r"(?<![a-z0-9])kiro(?![a-z0-9])", re.I)
_CHANNELS = {"kiro": KIRO}
_BILLING = re.compile(
    r"计费|透传|倒挂|倍率|折算|卖价|售价|缓存注入|成本|定价|"
    r"\d\s*[x×]\s*(?:高于|超过|>|＞)\s*\d", re.I
)


def channel_keys(text: str) -> list[tuple[str, str]]:
    """Use the same topic for a rule and a report describing only its price comparison."""
    if not _BILLING.search(text):
        return []
    return [(name, "billing") for name, pattern in _CHANNELS.items() if pattern.search(text)]


def segment(text: str) -> str:
    """Tokens for FTS: CJK runs become overlapping bigrams, ASCII words are lower-cased."""
    out = []
    for m in _TOKEN.finditer(text or ""):
        tok = m.group(0)
        if _CJK_RUN.fullmatch(tok):
            if len(tok) == 1:
                out.append(tok)
            else:
                out.extend(tok[i:i + 2] for i in range(len(tok) - 1))
        else:
            out.append(tok.lower())
    return " ".join(out)


def query_tokens(query: str) -> list[str]:
    cleaned = _QUERY_NOISE.sub(" ", query or "")
    seen, out = set(), []
    for tok in segment(cleaned).split():
        if tok in _STOP_BIGRAMS or tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
    return out[:40]


_PRIVATE_KEY = re.compile(r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)", re.DOTALL)


def redact(text: str) -> str:
    return SECRET_PATTERNS.sub("[已脱敏]", _PRIVATE_KEY.sub("[已脱敏]", text or ""))


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _local_date(stamp) -> str:
    try:
        if isinstance(stamp, (int, float)):
            return dt.datetime.fromtimestamp(stamp, xc.get_tz()).date().isoformat()
        return dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone(xc.get_tz()).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return ""


def memory_dir(home: Path | None = None) -> Path:
    """Xiaor's own long-term memory files (MEMORY.md, daily/, topics/, DREAMS.md)."""
    if home is not None:
        return Path(home) / "router" / "longterm"
    return xc.resolve_path(None, "longterm_dir", "router/longterm")


def load_config(home: Path | None = None) -> dict:
    """Tunable retrieval parameters (memory/memory_config.json, changed only through releases/dream proposals)."""
    conf = dict(DEFAULT_CONFIG)
    try:
        data = json.loads((memory_dir(home) / "memory_config.json").read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key, default in DEFAULT_CONFIG.items():
                if key in data and isinstance(data[key], type(default)):
                    conf[key] = data[key]
    except (OSError, ValueError):
        pass
    conf["vec_weight"] = min(0.9, max(0.0, float(conf["vec_weight"])))
    conf["half_life_days"] = min(365.0, max(7.0, float(conf["half_life_days"])))
    return conf


def _memvec(path: str, payload: dict | None, timeout: float, url: str):
    import urllib.request
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {} if data is None else {"Content-Type": "application/json"}
    req = urllib.request.Request(url.rstrip("/") + path, data=data, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.load(resp)


def vector_hits(query: str, k: int = 80, *, conf: dict | None = None, timeout: float = 2.5) -> list:
    """[(chunk_id, cosine, hash)] from the local memvec daemon; [] when it is down (BM25-only fallback)."""
    conf = conf or load_config()
    if os.environ.get("XIAOR_MEMVEC_DISABLE") == "1" or not conf.get("memvec_url"):
        return []
    try:
        res = _memvec("/search", {"query": query, "k": k}, timeout, conf["memvec_url"])
        return [(int(i), float(score), digest) for i, score, digest in res.get("hits", [])] if res.get("ok") else []
    except Exception:
        return []


def request_vector_sync(conf: dict | None = None) -> None:
    conf = conf or load_config()
    if os.environ.get("XIAOR_MEMVEC_DISABLE") == "1" or not conf.get("memvec_url"):
        return
    with contextlib.suppress(Exception):
        _memvec("/sync", {}, 0.8, conf["memvec_url"])


# ---------------------------------------------------------------- chunkers

def _split_long(line: str, limit: int) -> list[str]:
    if len(line) <= limit:
        return [line]
    pieces, cur = [], ""
    for sent in _SENT.split(line):
        if not sent:
            continue
        while len(sent) > limit:
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(sent[:limit])
            sent = sent[limit:]
        if len(cur) + len(sent) > limit and cur:
            pieces.append(cur)
            cur = sent
        else:
            cur += sent
    if cur:
        pieces.append(cur)
    return pieces


def chunk_markdown(text: str, *, max_chars: int = MAX_CHARS) -> list[dict]:
    # Preserve source line numbers while removing multiline secrets before splitting.
    text = _PRIVATE_KEY.sub(lambda m: "[已脱敏]" + "\n" * m[0].count("\n"), text)
    lines = text.splitlines()
    start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, min(len(lines), 60)):
            if lines[i].strip() == "---":
                start = i + 1
                break
    heads: list[str] = []
    chunks: list[dict] = []
    buf: list[str] = []
    buf_start = 0
    buf_len = 0

    def flush(end_line: int):
        nonlocal buf, buf_len
        body = "\n".join(buf).strip()
        if body:
            chunks.append({"title": " / ".join(filter(None, heads)), "start": buf_start + 1, "end": end_line, "text": body})
        buf, buf_len = [], 0

    for idx in range(start, len(lines)):
        line = lines[idx].rstrip()
        m = _HEADING.match(line)
        if m:
            flush(idx)
            level = len(m.group(1))
            # Monthly episode files start at ##. Keep heading levels aligned
            # even when a document omits the parent, so topics never bleed over.
            heads[:] = (heads + [""] * level)[:level - 1] + [m.group(2).strip()[:60]]
            continue
        if not line.strip():
            if buf_len >= max_chars // 2:
                flush(idx)
            elif buf:
                buf.append("")
                buf_end = idx + 1
            continue
        for piece in _split_long(line, max_chars):
            if buf and buf_len + len(piece) > max_chars:
                flush(buf_end)
            if not buf:
                buf_start = idx
            buf_end = idx + 1
            buf.append(piece)
            buf_len += len(piece)
    flush(len(lines))
    return chunks


def _content_text(content) -> str:
    if isinstance(content, str):
        return _strip_trace(content)
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return _strip_trace("\n".join(parts))
    return ""


_TRACE_LINE = re.compile(r"^\s*\[(?:hop\d+ actions|tool[_ ]?results?|STICKER:[^\]]*)\].*$", re.M)


def _strip_trace(text: str) -> str:
    """Drop machine trace lines (tool-call JSON, sticker tags) from model transcripts."""
    return re.sub(r"\n{3,}", "\n\n", _TRACE_LINE.sub("", text or "")).strip()


def chunk_session(path: Path) -> tuple[str, list[dict]]:
    """Pair owner message + assistant reply; returns (title, chunks). Empty list when skipped."""
    with _open_source(path.resolve(strict=True)) as fh:
        return _session_chunks(fh)


def _session_chunks(fh):
    title = ""
    rows = []
    for lineno, line in enumerate(fh, 1):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "router_title":
            title = str(obj.get("title") or "")
            if any(title.startswith(p) for p in SKIP_SESSION_TITLES):
                return title, []
            continue
        if obj.get("type") not in ("user", "assistant"):
            continue
        text = _content_text((obj.get("message") or {}).get("content")).strip()
        if text:
            rows.append((lineno, obj["type"], text, obj.get("timestamp")))
    chunks = []
    i = 0
    while i < len(rows):
        lineno, role, text, stamp = rows[i]
        speaker = "老大" if title.startswith("微信对话") else "会话输入"
        label = speaker if role == "user" else "小r"
        body = label + "：" + redact(text)
        end = lineno
        if role == "user" and i + 1 < len(rows) and rows[i + 1][1] == "assistant":
            body += "\n小r：" + redact(rows[i + 1][2])
            end = rows[i + 1][0]
            i += 1
        for piece in _split_long(body, 1600):
            chunks.append({"title": title, "start": lineno, "end": end, "text": piece, "date": _local_date(stamp)})
        i += 1
    return title, chunks


# ---------------------------------------------------------------- sources

def _paths(home: Path, cfg: dict) -> dict:
    paths = cfg.get("paths") or {}

    def rooted(value):
        return home / Path(os.path.expandvars(str(value))).expanduser()

    shared = (cfg.get("memory_index") or {}).get("shared_dir")
    shared_dirs = [rooted(shared or "router/ctx/claude/projects/-data-agents-router/memory"),
                   rooted(paths.get("memory_dir") or "router/memory")]
    # Only the active installation can include this account's shared repository.
    if home == xc.xiaor_home():
        shared_dirs.append(Path.home() / ".ai-memory")
    return {
        "memory_dir": rooted(paths.get("longterm_dir") or "router/longterm"),
        "profile": home / "router" / "person" / "profile.md",
        "shared": tuple(dict.fromkeys(shared_dirs)),
        "workspace": home / "router" / "workspace",
        "board": home / "board",
        "sessions": rooted(paths.get("session_dir") or "router/sessions"),
    }


def iter_sources(home: Path, cfg: dict, state: Path):
    """Yield (path, source, kind) for every indexable document."""
    p = _paths(home, cfg)
    mem = p["memory_dir"]
    if mem.is_dir():
        for f in sorted(mem.rglob("*.md")):
            rel = f.relative_to(mem).parts
            if f.name == "MEMORY.md" and len(rel) == 1:
                source = "memory"
            elif rel[0] == "daily":
                source = "daily"
            elif rel[0] == "episodes":
                source = "episode"
            elif rel[0] == "topics":
                source = "topic"
            elif rel[0] == "archive":
                source = "archive"
            else:
                source = "dream"  # DREAMS.md, candidates.md and other working files
            yield f, source, "md"
    if p["profile"].is_file():
        yield p["profile"], "profile", "md"
    for directory in p["shared"]:
        if directory.is_dir() and not directory.is_symlink():
            for f in sorted(directory.glob("*.md")):
                yield f, "shared", "md"
    ws = p["workspace"]
    for sub in ("notes", "tracking", "drafts"):
        d = ws / sub
        if d.is_dir():
            for f in sorted(d.rglob("*.md")):
                yield f, "workspace", "md"
    board = p["board"]
    for f in [board / "DAILY-DIGEST.md", *sorted((board / "archive").glob("DAILY-DIGEST-*.md"))]:
        if f.is_file():
            yield f, "digest", "md"
    facts = state / "confirmed-facts"
    if facts.is_dir():
        for f in sorted(facts.glob("F*.md")):
            yield f, "facts", "md"
    if p["sessions"].is_dir():
        for f in sorted(p["sessions"].glob("*.jsonl")):
            yield f, "chat", "session"


# ---------------------------------------------------------------- index storage

def checked_path(path, source, home, cfg, state):
    roots = _paths(home, cfg)
    root = {
        "memory": roots["memory_dir"], "daily": roots["memory_dir"], "topic": roots["memory_dir"],
        "episode": roots["memory_dir"],
        "dream": roots["memory_dir"], "archive": roots["memory_dir"], "profile": roots["profile"].parent,
        "shared": path.parent if path.parent in roots["shared"] else None,
        "workspace": roots["workspace"], "digest": roots["board"],
        "facts": state / "confirmed-facts", "chat": roots["sessions"],
    }.get(source)
    actual = path.resolve(strict=True)
    if root is None or not actual.is_relative_to(root.absolute()) or any(x in str(actual) for x in SKIP_PATH_PARTS):
        raise ValueError("记忆文件越过允许的目录")
    return actual


@contextlib.contextmanager
def _open_source(actual):
    # Pin each resolved directory. A link swapped in after validation cannot redirect open().
    with contextlib.ExitStack() as stack:
        fd = os.open(actual.anchor, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        for part in actual.parts[1:-1]:
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        source = os.open(actual.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        with os.fdopen(source, encoding="utf-8", errors="replace") as stream:
            yield stream


def state_dir(state: Path | None = None, *, home: Path | None = None, cfg: dict | None = None) -> Path:
    """Keep an explicit home self-contained. Services use the normal migration resolver."""
    if state is not None:
        return Path(state)
    return Path(home) / "router" / "state" if home is not None else xc.resolve_state_dir(cfg)


def index_path(state: Path | None = None) -> Path:
    return state_dir(state) / "memory_index.sqlite"


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode=wal")
    conn.executescript("""
    create table if not exists meta(k text primary key, v text);
    create table if not exists docs(path text primary key, source text, mtime real, size integer, sig text);
    create table if not exists chunks(id integer primary key, path text not null, source text not null,
        title text, date text, start_line integer, end_line integer, text text not null, hash text);
    create index if not exists chunks_path on chunks(path);
    create virtual table if not exists chunks_fts using fts5(body, tokenize='unicode61 remove_diacritics 2');
    create table if not exists recall_log(id integer primary key, ts real, origin text, query text,
        chunk_ids text, top_score real, chunk_refs text not null default '[]');
    create table if not exists vec_cache(hash text primary key, dim integer, v blob);
    create table if not exists feedback(id integer primary key, ts real, origin text, text text);
    """)
    if _meta(conn, "schema") != SCHEMA_VERSION:
        with conn:
            conn.execute("begin immediate")
            if _meta(conn, "schema") == SCHEMA_VERSION:
                return conn
            if "chunk_refs" not in {r[1] for r in conn.execute("pragma table_info(recall_log)")}:
                conn.execute("alter table recall_log add column chunk_refs text not null default '[]'")
            conn.execute("delete from chunks")
            conn.execute("delete from chunks_fts")
            conn.execute("delete from docs")
            conn.execute("delete from meta where k='last_refresh'")
            conn.execute("insert or replace into meta values('schema',?)", (SCHEMA_VERSION,))
    return conn


def _meta(conn, key, default=""):
    row = conn.execute("select v from meta where k=?", (key,)).fetchone()
    return row[0] if row else default


def _drop_doc(conn, path: str):
    ids = [r[0] for r in conn.execute("select id from chunks where path=?", (path,))]
    if ids:
        conn.executemany("delete from chunks_fts where rowid=?", [(i,) for i in ids])
        conn.execute("delete from chunks where path=?", (path,))
    conn.execute("delete from docs where path=?", (path,))


def _insert_chunks(conn, path: str, source: str, chunks: list[dict], fallback_date: str):
    for ch in chunks:
        text = redact(ch["text"])
        date = ch.get("date") or (_DATE.search(text).group(1) if _DATE.search(text) else "") or fallback_date
        cur = conn.execute(
            "insert into chunks(path,source,title,date,start_line,end_line,text,hash) values(?,?,?,?,?,?,?,?)",
            (path, source, redact(ch.get("title", "")), date, ch.get("start", 0), ch.get("end", 0), text, _hash(text)),
        )
        conn.execute("insert into chunks_fts(rowid, body) values(?,?)",
                     (cur.lastrowid, segment(redact(ch.get("title") or "") + " " + text)))


def _rules_rows(state: Path):
    db = state / "router.sqlite"
    if not db.is_file():
        return []
    try:
        with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as c:
            return c.execute("select id, rule, quote, updated from memory_notes order by id").fetchall()
    except sqlite3.Error:
        return []


def _selftask_rows(state: Path):
    """Background self-task requests and results (only stored in router.sqlite turns)."""
    db = state / "router.sqlite"
    if not db.is_file():
        return []
    try:
        with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as c:
            return c.execute("select id, sid, role, text from turns where sid like 'self-%' order by id").fetchall()
    except sqlite3.Error:
        return []


@contextlib.contextmanager
def _writer_lock(idx: Path, blocking: bool):
    lock_path = idx.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def refresh(*, home: Path | None = None, cfg: dict | None = None, state: Path | None = None,
            force: bool = False, blocking: bool = True) -> dict:
    cfg = cfg if cfg is not None else xc.load_config()
    state = state_dir(state, home=home, cfg=cfg)
    home = Path(home or xc.xiaor_home())
    idx = index_path(state)
    stats = {"scanned": 0, "updated": 0, "removed": 0, "skipped_lock": False}
    with _writer_lock(idx, blocking) as got:
        if not got:
            stats["skipped_lock"] = True
            return stats
        conn = connect(idx)
        try:
            known = {r["path"]: (r["mtime"], r["size"]) for r in conn.execute("select path,mtime,size from docs")}
            seen = set()
            for path, source, kind in iter_sources(home, cfg, state):
                key = str(path)
                if any(part in key for part in SKIP_PATH_PARTS):
                    continue
                try:
                    actual = checked_path(path, source, home, cfg, state)
                    st = actual.stat()
                except (ValueError, RuntimeError, OSError):
                    continue
                seen.add(key)
                stats["scanned"] += 1
                if not force and known.get(key) == (st.st_mtime, st.st_size):
                    continue
                try:
                    with _open_source(actual) as stream:
                        if kind == "session":
                            _, chunks = _session_chunks(stream)
                        elif source == "episode":
                            # One topic + conclusion + excerpt per hit. A new
                            # entry must not reset the age of an entire month.
                            chunks = chunk_markdown(stream.read(), max_chars=800)
                            for chunk in chunks:
                                if match := _DATE.match(chunk["title"]):
                                    chunk["date"] = match.group(1)
                        else:
                            chunks = chunk_markdown(stream.read())
                except OSError:
                    continue
                fallback = path.stem if (source == "daily" and _DATE.fullmatch(path.stem)) else _local_date(st.st_mtime)
                with conn:
                    _drop_doc(conn, key)
                    _insert_chunks(conn, key, source, chunks, fallback)
                    conn.execute("insert into docs values(?,?,?,?,?)", (key, source, st.st_mtime, st.st_size, ""))
                stats["updated"] += 1
            # Owner rules live in SQLite; index them as one virtual document.
            import person_store
            rules = [row for row in _rules_rows(state) if not person_store.is_vetoed(home, row[1])]
            sig = _hash(json.dumps([list(r) for r in rules], ensure_ascii=False))
            rkey = "db:memory_notes"
            seen.add(rkey)
            row = conn.execute("select sig from docs where path=?", (rkey,)).fetchone()
            if force or not row or row[0] != sig:
                chunks = [{"title": f"M{r[0]}", "start": r[0], "end": r[0],
                           "text": f"长期规则 M{r[0]}：{r[1]}" + (f"（原话：{r[2][:160]}）" if r[2] else ""),
                           "date": _local_date(r[3])} for r in rules]
                with conn:
                    _drop_doc(conn, rkey)
                    _insert_chunks(conn, rkey, "rules", chunks, "")
                    conn.execute("insert into docs values(?,?,?,?,?)", (rkey, "rules", 0, len(rules), sig))
                stats["updated"] += 1
            selfrows = _selftask_rows(state)
            skey = "db:selftasks"
            seen.add(skey)
            ssig = _hash(json.dumps([r[0] for r in selfrows]))
            row = conn.execute("select sig from docs where path=?", (skey,)).fetchone()
            if force or not row or row[0] != ssig:
                pairs, pending = [], {}
                for tid, sid, role, text in selfrows:
                    if role == "user":
                        pending[sid] = (tid, text)
                    elif sid in pending:
                        uid, utext = pending.pop(sid)
                        body = "任务：" + redact(_strip_trace(utext)) + "\n结果：" + redact(_strip_trace(text))
                        for piece in _split_long(body, 1600):
                            pairs.append({"title": f"后台任务 {sid}", "start": uid, "end": tid, "text": piece})
                with conn:
                    _drop_doc(conn, skey)
                    _insert_chunks(conn, skey, "chat", pairs, "")
                    conn.execute("insert into docs values(?,?,?,?,?)", (skey, "chat", 0, len(selfrows), ssig))
                stats["updated"] += 1
            for gone in set(known) - seen:
                with conn:
                    _drop_doc(conn, gone)
                stats["removed"] += 1
            with conn:
                conn.execute("insert or replace into meta values('last_refresh',?)", (str(time.time()),))
        finally:
            conn.close()
    if stats["updated"] or stats["removed"]:
        request_vector_sync()
    return stats


def ensure_fresh(max_age: int = REFRESH_MAX_AGE, **kw) -> None:
    state = state_dir(kw.get("state"), home=kw.get("home"), cfg=kw.get("cfg"))
    idx = index_path(state)
    try:
        if idx.is_file():
            with contextlib.closing(connect(idx)) as conn:
                last = float(_meta(conn, "last_refresh", "0") or 0)
            if time.time() - last < max_age:
                return
        refresh(blocking=not idx.is_file(), **kw)
    except (sqlite3.Error, OSError):
        pass


# ---------------------------------------------------------------- search

def _bigram_set(text: str) -> set[str]:
    return set(segment(text).split())


def _decay(date: str, source: str, today: dt.date, half_life: float = HALF_LIFE_DAYS) -> float:
    if source in NO_DECAY or not date:
        return 1.0
    try:
        age = (today - dt.date.fromisoformat(date[:10])).days
    except ValueError:
        return 1.0
    return 0.5 ** (max(0, age) / half_life) * 0.6 + 0.4


_ROW_SQL = ("select c.id,c.path,c.source,c.title,c.date,c.start_line,c.end_line,c.text,c.hash,{bm} as bm "
            "from {src} where {cond}")


def search(query: str, *, k: int = 6, scope: list[str] | str | None = None, since: str = "",
           origin: str = "", state: Path | None = None, refresh_first: bool = True,
           log: bool = True, use_vectors: bool = True, conf: dict | None = None,
           exclude_sources: set[str] | tuple[str, ...] | None = None, min_score: float = 0.0,
           **kw) -> list[dict]:
    """Hybrid search: BM25 (CJK bigrams) + local vectors, time decay, source weight, near-dup removal.

    Source exclusions apply before normalization. The weighted score floor applies before quotas and logging.
    Returns [{id, path, source, title, lines, date, score, vec, text}].
    """
    state = state_dir(state, home=kw.get("home"), cfg=kw.get("cfg"))
    conf = conf or load_config(kw.get("home"))
    if refresh_first:
        ensure_fresh(state=state, **kw)
    tokens = query_tokens(query)
    idx = index_path(state)
    if not idx.is_file() or not (query or "").strip():
        return []
    neighbors = vector_hits(redact(query), 80, conf=conf) if use_vectors else []
    vhits = {hit[0]: hit[1] for hit in neighbors}
    hashes = {hit[0]: hit[2] for hit in neighbors if len(hit) >= 3}
    if not tokens and not vhits:
        return []
    scopes = [scope] if isinstance(scope, str) else list(scope or [])
    first_limit = None if len(set(scopes)) == 1 else max(2, k // 2)
    filters, fparams = [], []
    if scopes:
        filters.append(f"c.source in ({','.join('?' * len(scopes))})")
        fparams += scopes
    if exclude_sources:
        filters.append(f"c.source not in ({','.join('?' * len(exclude_sources))})")
        fparams.extend(exclude_sources)
    if since:
        filters.append("(c.date='' or c.date>=?)")
        fparams.append(since[:10])
    extra = (" and " + " and ".join(filters)) if filters else ""
    with contextlib.closing(connect(idx)) as conn:
        rows = {}
        if tokens:
            fts = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)
            fts_sql = _ROW_SQL.format(bm="bm25(chunks_fts)", src="chunks_fts join chunks c on c.id=chunks_fts.rowid",
                                      cond="chunks_fts match ?" + extra)

            def add_lexical_hits(limit, clause="", params=()):
                for r in conn.execute(fts_sql + clause + " order by bm limit ?", [fts, *fparams, *params, limit]):
                    rows[r["id"]] = r

            add_lexical_hits(BM25_LIMIT)
            if first_limit is not None and len(rows) == BM25_LIMIT:
                # A saturated BM25 shortlist can hide whole sources before weighting or quotas run.
                sources = [r["source"] for r in rows.values()]
                if sum(src not in QUOTA_SOURCES for src in sources) < k:
                    if not scopes or set(scopes).difference(QUOTA_SOURCES):
                        placeholders = ",".join("?" * len(QUOTA_SOURCES))
                        add_lexical_hits(min(2 * k, BM25_LIMIT), f" and c.source not in ({placeholders})", QUOTA_SOURCES)
                    for source in QUOTA_SOURCES:
                        if (not scopes or source in scopes) and sources.count(source) < first_limit:
                            add_lexical_hits(min(2 * first_limit, BM25_LIMIT), " and c.source=?", (source,))
        missing = [i for i in vhits if i not in rows]
        if missing:
            sql = _ROW_SQL.format(bm="0.0", src="chunks c",
                                  cond=f"c.id in ({','.join('?' * len(missing))})" + extra)
            for r in conn.execute(sql, [*missing, *fparams]):
                rows[r["id"]] = r
        if not rows:
            return []
        vhits = {cid: sim for cid, sim in vhits.items()
                 if cid in rows and hashes.get(cid) == rows[cid]["hash"]}
        best = max((-r["bm"] for r in rows.values()), default=0.0) or 1.0
        today = dt.datetime.now(xc.get_tz()).date()
        qset = set(tokens)
        w_vec = conf["vec_weight"] if vhits else 0.0
        # bge-small-zh cosines are compressed (relevant ~0.55, noise ~0.5), so normalise per query
        # against the median of the returned neighbours instead of using absolute cosine.
        sims = sorted(vhits.values())
        top_sim = sims[-1] if sims else 0.0
        mid_sim = sims[(len(sims) - 1) // 2] if sims else 0.0
        if top_sim < conf["vec_floor"]:
            w_vec = 0.0
        span = max(1e-6, top_sim - mid_sim)
        scored = []
        for r in rows.values():
            body = _bigram_set((r["title"] or "") + " " + r["text"])
            coverage = len(qset & body) / len(qset) if qset else 0.0
            lexical = 0.55 * (-r["bm"] / best) + 0.45 * coverage
            sim = vhits.get(r["id"])
            vec_norm = min(1.0, max(0.0, (sim - mid_sim) / span)) if sim is not None else 0.0
            if sim is not None and top_sim - mid_sim < 1e-4:
                vec_norm = min(1.0, max(0.0, (sim - conf["vec_floor"]) / max(1e-6, conf["vec_span"])))
            # Vectors add recall for paraphrases but never pull down an exact lexical match.
            rel = max(lexical, w_vec * vec_norm + (1 - w_vec) * lexical)
            score = rel * _decay(r["date"] or "", r["source"], today, conf["half_life_days"]) \
                * SOURCE_WEIGHT.get(r["source"], 0.9)
            if r["source"] == "shared" and r["path"].endswith("/MEMORY.md"):
                score *= 0.75  # the shared index is a pointer list; prefer the topic file itself
            if score <= 0 or score < min_score:
                continue
            scored.append((score, r, body, sim))
        scored.sort(key=lambda x: -x[0])
        picked, per_path, deferred = [], {}, []
        per_source = dict.fromkeys(QUOTA_SOURCES, 0)
        # Give other sources a chance, then backfill in score order with the same duplicate checks.
        for candidates, limit in ((scored, first_limit), (deferred, None)):
            for hit in candidates:
                if len(picked) >= k:
                    break
                _, r, body, _ = hit
                source = r["source"]
                if limit is not None and per_source.get(source, 0) >= limit:
                    deferred.append(hit)
                    continue
                if per_path.get(r["path"], 0) >= 2:
                    continue
                if any(len(body & b) / max(1, len(body | b)) > 0.8 for _, _, b, _ in picked):
                    continue
                picked.append(hit)
                per_path[r["path"]] = per_path.get(r["path"], 0) + 1
                if source in per_source:
                    per_source[source] += 1
        picked.sort(key=lambda x: -x[0])
        results = [{
            "id": r["id"], "path": r["path"], "source": r["source"], "title": r["title"] or "",
            "lines": f"{r['start_line']}-{r['end_line']}", "date": r["date"] or "",
            "score": round(score, 4), "vec": round(sim, 3) if sim is not None else None, "text": r["text"][:700],
        } for score, r, _, sim in picked]
        if log and results:
            with conn:
                refs = [[r["path"], r["hash"], r["start_line"], r["end_line"]] for _, r, _, _ in picked]
                conn.execute("insert into recall_log(ts,origin,query,chunk_ids,top_score,chunk_refs) values(?,?,?,?,?,?)",
                             (time.time(), origin, redact(query)[:300], json.dumps([x["id"] for x in results]),
                              results[0]["score"], json.dumps(refs)))
        return results


def _channel_context(query: str) -> str:
    """Include current rules in the planning turn even if the search index is offline."""
    if not channel_keys(query):
        return ""
    import router_memory
    try:
        db = state_dir() / "router.sqlite"
        with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as c:
            c.row_factory = sqlite3.Row
            rules = router_memory.channel_rules(c, query)
            return router_memory.rule_context(rules) if rules else ""
    except sqlite3.Error:
        # The router may not have initialized the casebook yet.
        return ""


def auto_recall(text: str, *, k: int = 4, max_chars: int = 1400, origin: str = "auto",
                context_hint: str = "") -> str:
    """Pre-turn recall block for the chat prompt; empty for greetings, commands or weak matches."""
    t = (text or "").strip()
    if len(t) < 3 or t.startswith(("/", "【")) or re.fullmatch(
            r"(?:好的?|收到|行|嗯+|谢谢|明白|知道了|ok)[\s。！!，,~～.]*", t, re.I):
        return ""
    hint = (context_hint or "").strip()
    if hint and (len(t) < 28 or re.search(r"这个|那个|上次|刚才|之前|那篇|那个组|那个号|按那个|同样|照旧|它|继续|呢", t)):
        query = f"{hint[:160]} {t}"
        context = _channel_context(query)
    elif len(t) >= 6:
        query = t[:300]
        context = _channel_context(t)
    else:
        return ""
    try:
        conf = load_config()
        hits = search(query, k=k, origin=origin, conf=conf, refresh_first=not index_path().exists(),
                      exclude_sources=("dream", "archive"), min_score=conf["auto_recall_threshold"])
    except Exception:
        hits = []
    return "\n".join(filter(None, (context, format_hits(hits, max_chars=max_chars))))[:max_chars]


def record_feedback(text: str, origin: str = "", *, state: Path | None = None) -> None:
    idx = index_path(state)
    with contextlib.suppress(sqlite3.Error, OSError), contextlib.closing(connect(idx)) as conn, conn:
        conn.execute("insert into feedback(ts,origin,text) values(?,?,?)", (time.time(), origin, redact(text)[:500]))


def get(path: str, start: int = 1, end: int | None = None, *, state: Path | None = None) -> dict:
    """Read original lines of an indexed document only (no arbitrary file access)."""
    state = Path(state or xc.resolve_state_dir())
    idx = index_path(state)
    if not idx.is_file():
        raise ValueError("记忆索引尚未建立")
    start = max(1, int(start or 1))
    end = min(int(end) if end else start + 80, start + 160)
    with contextlib.closing(connect(idx)) as conn:
        doc = conn.execute("select path,source from docs where path=?", (path,)).fetchone()
        if not doc:
            raise ValueError("不是已索引的记忆文件，请用 memory_search 返回的 path")
        if path.startswith("db:"):
            rows = conn.execute("select text from chunks where path=? and end_line>=? and start_line<=? order by start_line", (path,start,end)).fetchall()
            return {"path": path, "source": doc["source"], "text": "\n".join(r[0] for r in rows)[:6000]}
    actual = checked_path(Path(path), doc["source"], xc.xiaor_home(), xc.load_config(), state)
    with _open_source(actual) as stream:
        raw = stream.read()
    lines = _PRIVATE_KEY.sub(lambda m: "[已脱敏]" + "\n" * m[0].count("\n"), raw).splitlines()
    if path.endswith(".jsonl"):
        out = []
        owner = False
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("type") == "router_title":
                owner = str(record.get("title", "")).startswith("微信对话")
                break
        for i in range(start - 1, min(end, len(lines))):
            try:
                obj = json.loads(lines[i])
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("type") in ("user", "assistant"):
                who = ("老大" if owner else "会话输入") if obj["type"] == "user" else "小r"
                out.append(f"{i + 1}: [{obj.get('timestamp', '')}] {who}：" +
                           _content_text((obj.get("message") or {}).get("content"))[:1500])
        text = "\n".join(out)
    else:
        text = "\n".join(f"{i + 1}: {lines[i][:500]}" for i in range(start - 1, min(end, len(lines))))
    return {"path": path, "source": doc["source"], "from": start, "to": min(end, len(lines)),
            "total_lines": len(lines), "text": redact(text)}


def stats(*, state: Path | None = None) -> dict:
    idx = index_path(state)
    if not idx.is_file():
        return {"ok": False, "error": "记忆索引尚未建立"}
    with contextlib.closing(connect(idx)) as conn:
        by_source = {r[0]: r[1] for r in conn.execute("select source,count(*) from chunks group by source")}
        docs = conn.execute("select count(*) from docs").fetchone()[0]
        last = float(_meta(conn, "last_refresh", "0") or 0)
        recalls = conn.execute("select count(*) from recall_log where ts>?", (time.time() - 86400,)).fetchone()[0]
        vectors = conn.execute("select count(*) from chunks c join vec_cache v on v.hash=c.hash").fetchone()[0]
    conf = load_config()
    try:
        health = _memvec("/health", None, 1.0, conf["memvec_url"]) if conf.get("memvec_url") else {}
    except Exception:
        health = {}
    return {"ok": True, "docs": docs, "chunks": sum(by_source.values()), "by_source": by_source,
            "last_refresh": dt.datetime.fromtimestamp(last, xc.get_tz()).strftime("%Y-%m-%d %H:%M") if last else "",
            "searches_24h": recalls, "size_mb": round(idx.stat().st_size / 1048576, 2),
            "vectors": vectors, "memvec_online": bool(health.get("ok"))}


def format_hits(hits: list[dict], max_chars: int = 2400) -> str:
    out, used = [], 0
    for h in hits:
        src = Path(h["path"]).name if not h["path"].startswith("db:") else h["path"]
        line = f"· [{h['date'] or '无日期'} · {h['source']} · {src}#L{h['lines']}] {h['text'][:300]}"
        if used + len(line) > max_chars and out:
            break
        out.append(line)
        used += len(line)
    return "\n".join(out)


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] == "stats":
        print(json.dumps(stats(), ensure_ascii=False, indent=2))
    elif args[0] == "refresh":
        t0 = time.time()
        res = refresh(force="--force" in args)
        res["seconds"] = round(time.time() - t0, 2)
        print(json.dumps(res, ensure_ascii=False))
    elif args[0] == "search":
        for h in search(" ".join(args[1:]), log=False):
            print(json.dumps(h, ensure_ascii=False))
    else:
        print(__doc__)
        sys.exit(2)
