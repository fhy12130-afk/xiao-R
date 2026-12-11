"""Evidence-backed, owner-vetoable profile stored under XIAOR_HOME/router/person."""
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import unicodedata
import uuid

import evolve_client
import xiaor_config as xc

DIMENSIONS = ["身份", "作息", "工作习惯", "决策方式", "表达习惯", "偏好", "情绪信号", "雷区"]
_SENSOR = ("sensor", "device", "activitywatch", "health", "camera", "audio", "screen")
_OWNER_SOURCES = {"wechat", "terminal", "mac", "workbench", "interview", "mail", "sqlite_preferences"}
_DEGREE = r"(?:非常|十分|特别|比较|相当|尤其|更加|有些|有点|更|很|最|太|怎么|大)"
_PREFERENCE = re.compile(
    rf"(?:我)?{_DEGREE}{{0,2}}(?:(?P<neg>并不|并非|不是|从不|不再|不){_DEGREE}{{0,2}})?"
    r"(?P<verb>偏好|喜欢|喜爱|偏爱|倾向于|倾向|讨厌|反感|厌恶)(?=.)"
)
_EVIDENCE = re.compile(r"\s*\[证据\d+次\s*·\s*最近\d{4}-\d{2}-\d{2}\]\s*$")
_PROFILE_ITEM = re.compile(r"^- 【([^】]+)】(.+)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+")
_BULLET = re.compile(r"^\s*[-*+]\s+")


def _line(text):
    return " ".join(text.split()) if isinstance(text, str) else ""


def _key(text):
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).casefold() if ch.isalnum())


def _plain_claim(text):
    text = unicodedata.normalize("NFKC", text).casefold().strip()
    text = re.sub(r"^(?:观察到|观察发现)?(?:主人|用户)?", "", text)
    return "".join(text.rstrip("。.!！").split())


def _claim_key(text):
    def canonical(match):
        if match["verb"] in {"讨厌", "反感", "厌恶"}:
            return "不讨厌" if match["neg"] else "不喜欢"
        return "不喜欢" if match["neg"] else "喜欢"
    return _PREFERENCE.sub(canonical, _plain_claim(text))


def _subject(text):
    # Keep the preference's object stable when its polarity or intensity changes.
    claim = _claim_key(text)
    return re.sub(r"^(?:不?喜欢|不讨厌)", "", claim) or claim


def _source(value):
    key = unicodedata.normalize("NFKC", _line(value)).casefold()
    if key in _OWNER_SOURCES:
        return key
    # Device-specific suffixes describe a device, not a new independent source.
    for source in _SENSOR:
        if key.startswith(source):
            return source
    return ""


def _person(home):
    directory = Path(home).resolve() / "router" / "person"
    if directory.resolve() != directory:
        raise ValueError("画像目录指向其他位置")
    return directory


def _read(path):
    if path.is_symlink():
        raise ValueError("画像数据文件不能为软链")
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _replace(path, text):
    if path.parent.resolve() != path.parent:
        raise ValueError("画像目录指向其他位置")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


@contextmanager
def _locked(directory):
    # Directory flock survives atomic replacement of any of its data files.
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _now():
    return datetime.now(xc.get_tz())


def _day(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    return date.fromisoformat(str(value)).isoformat()


def is_blind(home) -> bool:
    try:
        return evolve_client.read_flags(home)["blind"] is not False
    except (OSError, ValueError):
        return True


def _claim(line):
    line = _DATE.sub("", _BULLET.sub("", line)).strip()
    item = _PROFILE_ITEM.match("- " + line)
    if item:
        line = item[2]
    return _EVIDENCE.sub("", line).partition("（替代旧项：")[0].strip()


def load_vetoed(home) -> list[str]:
    lines = _read(_person(home) / "vetoed.md").splitlines()
    return [text for line in lines if _BULLET.match(line) and (text := _claim(line))]


def _veto_keys(home):
    return [_claim_key(v) for v in load_vetoed(home)]


def _matches(vetoes, text):
    claim = _claim_key(_claim(text))
    for phrase in vetoes:
        if phrase and re.search(r"(?<!不)(?<!没)(?<!非)(?<!无)" + re.escape(phrase), claim):
            return True
    return False


def is_vetoed(home, text) -> bool:
    vetoes = _veto_keys(home)
    old = text.partition("（替代旧项：")[2].partition("）")[0]
    return _matches(vetoes, text) or (bool(old) and _matches(vetoes, old))


def _screen_profile_line(line, vetoes):
    """A veto of a historical claim removes its annotation, preserving the current claim."""
    item = _PROFILE_ITEM.match(line)
    if _matches(vetoes, line) or (item and _matches(vetoes, _subject(item[1]))):
        return None
    before, sep, rest = line.partition("（替代旧项：")
    if sep:
        old, end, suffix = rest.rpartition("）")
        if end and _matches(vetoes, old):
            return before + suffix
    return line


def _observation(source, observation, category, confidence, date_str, subject_key, identifier, event_id=""):
    now = _now()
    text = _line(observation)
    source = _source(source)
    subject = (_line(subject_key) or _subject(text)).replace("【", "(").replace("】", ")")
    if not source or not text or not _key(subject) or category not in DIMENSIONS:
        raise ValueError("观察需提供来源、内容与标准维度")
    confidence = float(confidence)
    if not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("置信度应为 0 至 1")
    return {"id": identifier, "event_id": event_id, "date": _day(date_str or now), "ts": now.isoformat(),
            "source": source, "category": category, "subject": subject,
            "observation": text, "confidence": confidence}


def _append(directory, row):
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    fd = os.open(directory / "observations.jsonl", flags, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def record_observation(home, source, observation, *, category="偏好", confidence=0.7,
                       date_str=None, subject_key="", respect_blind=True, event_id="", source_text="") -> dict:
    source = _source(source)
    if not source:
        return {"ok": False, "skipped": "unknown_source"}
    if not isinstance(event_id, str):
        return {"ok": False, "error": "观察事件编号须为字符串"}
    try:
        row = _observation(source, observation, category, confidence, date_str, subject_key, uuid.uuid4().hex,
                           event_id.strip())
    except (ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}
    if source_text:
        # Keep a fingerprint of the actual message, not another copy of its private text.
        row["input_hash"] = hashlib.sha256(_line(source_text).encode("utf-8")).hexdigest()
    if respect_blind and source in _SENSOR:
        with evolve_client.sensing_allowed(home) as allowed:
            if allowed:
                return _record(home, row)
            return {"ok": False, "skipped": "blind_mode"}
    return _record(home, row)


def _dedup_keys(row):
    day, subject = row["date"], _subject(row["subject"])
    yield ("observation", day, subject, _plain_claim(row["observation"]))
    if event := _line(row.get("event_id")):
        yield ("event", event)
    if digest := _line(row.get("input_hash")):
        yield ("message", day, subject, digest)


def _record(home, row):
    directory = _person(home)
    with _locked(directory):
        vetoes = _veto_keys(home)
        if _matches(vetoes, row["observation"]) or _matches(vetoes, _subject(row["subject"])):
            return {"ok": False, "skipped": "vetoed"}
        keys = set(_dedup_keys(row))
        for existing in _rows(directory):
            if not keys.isdisjoint(_dedup_keys(existing)):
                return {"ok": True, "skipped": "duplicate", "id": existing.get("id", "")}
        _append(directory, row)
    return {"ok": True, **row}


def _write_diff(directory, day, changes):
    path = directory / "diffs" / f"{day}.md"
    if changes:
        existing = _read(path) or f"# 画像变更 {day}\n"
        _replace(path, existing.rstrip() + "\n" + "\n".join("- " + s for s in changes) + "\n")
    return str(path) if path.is_file() else ""


def veto_entry(home, entry_text) -> dict:
    text = _claim(_line(entry_text))
    key = _claim_key(text)
    if not _key(key):
        return {"ok": False, "error": "请提供要否决的画像条目"}
    directory = _person(home)
    day = _now().date().isoformat()
    with _locked(directory):
        veto_path = directory / "vetoed.md"
        if key not in _veto_keys(home):
            existing = _read(veto_path) or "# 已否决条目\n"
            _replace(veto_path, existing.rstrip() + f"\n- {day} {text}\n")
        profile = directory / "profile.md"
        lines = _read(profile).splitlines()
        screened = (_screen_profile_line(line, [key]) if _BULLET.match(line) else line for line in lines)
        kept = [line for line in screened if line is not None]
        removed = len(lines) - len(kept)
        if kept != lines:
            _replace(profile, "\n".join(kept) + "\n")
            _write_diff(directory, day, [f"删除 · 清理否决记录，移除 {removed} 项当前规律"])
    return {"ok": True, "removed": removed, "message": f"已否决该条目，移除 {removed} 项画像规律。"}


def _decode_row(line):
    try:
        row = json.loads(line)
        return row if isinstance(row, dict) else {}
    except ValueError:
        return {}


def _sqlite_id(row):
    if row.get("source") == "sqlite_preferences":
        # Original imports used the database row key as the observation ID.
        key = row.get("source_id", row.get("id"))
        if isinstance(key, str) and key.startswith("sqlite:"):
            return key
    return None


def _sqlite_heads(rows):
    """Last live version of each database row, or None after its withdrawal."""
    heads = {}
    for index, row in enumerate(rows):
        withdrawn = row.get("retracted_source_id")
        if isinstance(withdrawn, str) and withdrawn.startswith("sqlite:"):
            heads[withdrawn] = None
        elif (source_id := _sqlite_id(row)) is not None:
            heads[source_id] = None if row.get("superseded") else index
    return heads


def _rows(directory):
    rows = [_decode_row(line) for line in _read(directory / "observations.jsonl").splitlines()]
    heads = _sqlite_heads(rows)
    for index, row in enumerate(rows):
        key = _sqlite_id(row)
        if row.get("superseded") or row.get("retracted_source_id") or (key and heads[key] != index):
            continue
        try:
            if (row["category"] in DIMENSIONS and _line(row["observation"]) and
                    _line(row["subject"]) and _line(row["source"]) and _day(row["date"])):
                yield row
        except (KeyError, TypeError, ValueError):
            continue


def _eligible(home, directory, minimum):
    groups = defaultdict(lambda: defaultdict(list))
    vetoes = _veto_keys(home)
    rejected = 0
    seen = set()
    for row in _rows(directory):
        source = _source(row["source"])
        if not source:
            continue
        subject = _subject(row["subject"])
        if _matches(vetoes, row["observation"]) or _matches(vetoes, subject):
            rejected += 1
            continue
        keys = set(_dedup_keys(row))
        if not seen.isdisjoint(keys):
            continue
        seen.update(keys)
        # A shared subject may have contradictory observations. Each distinct claim
        # has to qualify on its own before it can replace the previous one.
        topic = row["category"], subject
        groups[topic][_claim_key(row["observation"])].append(dict(row, subject=subject, source=source))
    eligible = {}
    insufficient = 0
    for topic, variants in groups.items():
        candidates = []
        supported_claims = set()
        for claim, rows in variants.items():
            independent = {(r["date"], _line(r["source"]).casefold()) for r in rows}
            if len(independent) < minimum:
                insufficient += 1
                continue
            supported_claims.add(claim)
            ordered = sorted(rows, key=lambda r: (r["date"], r.get("ts", "")))
            last_seen = {(r["date"], _line(r["source"]).casefold()): (r["date"], r.get("ts", ""))
                         for r in ordered}
            # A single recurrence of a superseded claim cannot outweigh a newer
            # pattern supported by a full fresh set of independent observations.
            rank = sorted(last_seen.values())[-minimum]
            candidates.append((rank, ordered, len(independent)))
        if candidates:
            _, rows, count = max(candidates, key=lambda item: item[0])
            eligible[topic] = rows, count, supported_claims
    return eligible, insufficient, rejected


def _refinements(llm_fn, eligible):
    # Extractive refinement: choose a grounded phrasing among equivalent observations.
    # Neither a model-supplied count nor a model-generated assertion is evidence.
    if not llm_fn or not eligible:
        return {}
    payload = {"groups": [{"category": category, "subject": rows[-1]["subject"],
                            "observations": [r.copy() for r in rows]}
                           for (category, _), (rows, _, _) in eligible.items()],
               "instruction": "返回 entries 数组，每项含 category、subject、observation。选取组中最清楚的一条原话。"}
    result = llm_fn(payload)
    if not isinstance(result, dict) or not isinstance(result.get("entries"), list):
        return {}
    return {(entry.get("category"), _subject(_line(entry.get("subject")))): _line(entry.get("observation"))
            for entry in result["entries"] if isinstance(entry, dict) and isinstance(entry.get("category"), str)}


def _apply_profile(home, directory, eligible, choices, day):
    path = directory / "profile.md"
    original = _read(path)
    lines = (original or "# 主人稳定画像\n").splitlines()
    vetoes = _veto_keys(home)
    kept, changes = [], []
    section = ""
    for line in lines:
        if line.startswith("## "):
            section = line[3:].strip()
        if _BULLET.match(line):
            clean = _screen_profile_line(line, vetoes)
            if clean is None:
                changes.append("删除 · 已否决的规律")
                continue
            if clean != line:
                changes.append("修改 · 清理已否决的历史标注")
                line = clean
            item = _PROFILE_ITEM.match(line)
            subject = _subject(item[1] if item else _claim(line))
            if _EVIDENCE.search(line) and (section, subject) not in eligible:
                changes.append("删除 · 当前独立证据不足")
                continue
        kept.append(line)
    lines = kept
    promoted, updated = [], []
    for topic, (rows, count, supported_claims) in eligible.items():
        category, subject_key = topic
        row = rows[-1]
        subject = _line(row["subject"])
        choice = choices.get(topic)
        text = choice if choice in {r["observation"] for r in rows} else _line(row["observation"])
        if _matches(vetoes, text):
            continue
        heading = "## " + category
        if heading not in lines:
            lines.extend(["", heading])
        start = lines.index(heading) + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith("#")), len(lines))
        matches = []
        for i in range(start, end):
            item = _PROFILE_ITEM.match(lines[i])
            legacy_subject = _subject(_claim(lines[i]))
            if ((item and _subject(item[1]) == subject_key) or
                    (not item and _BULLET.match(lines[i]) and legacy_subject == subject_key)):
                matches.append(i)
        prefix = f"- 【{subject}】{text}"
        evidence = f" [证据{count}次 · 最近{row['date']}]"
        if matches:
            index = matches[0]
            old_line = lines[index]
            old = _claim(old_line)
            replaced = _claim_key(old) != _claim_key(text)
            replacement = "替代" if replaced else "修改"
            annotation = old if replaced else _EVIDENCE.sub("", old_line).partition("（替代旧项：")[2].removesuffix("）")
            if annotation and _claim_key(annotation) in supported_claims:
                prefix += f"（替代旧项：{annotation}）"
            new_line = prefix + evidence
            if old_line != new_line or len(matches) > 1:
                lines[index] = new_line
                for duplicate in reversed(matches[1:]):
                    del lines[duplicate]
                updated.append(text)
                changes.append(f"{replacement} · {new_line[2:]}")
        else:
            lines.insert(end, prefix + evidence)
            promoted.append(text)
            changes.append("新增 · " + (prefix + evidence)[2:])
    if changes or not original:
        _replace(path, "\n".join(lines).rstrip() + "\n")
    return promoted, updated, _write_diff(directory, day, changes)


def distill_observations(home, *, llm_fn=None, min_evidence=3, today=None) -> dict:
    directory = _person(home)
    day = _day(today or _now())
    minimum = max(3, int(min_evidence))
    choices = {}
    if llm_fn:
        with _locked(directory):
            eligible, _, _ = _eligible(home, directory, minimum)
        choices = _refinements(llm_fn, eligible)
    # Vetoes and observations may have changed while the optional model was running.
    with _locked(directory):
        eligible, insufficient, rejected = _eligible(home, directory, minimum)
        promoted, updated, diff = _apply_profile(home, directory, eligible, choices, day)
    return {"ok": True, "promoted": promoted, "updated": updated, "skipped_insufficient": insufficient,
            "skipped_vetoed": rejected, "diff_path": diff}


def _sqlite_day(stamp):
    try:
        if isinstance(stamp, (int, float)) and stamp > 0:
            return datetime.fromtimestamp(stamp, xc.get_tz()).date()
        if isinstance(stamp, str):
            return date.fromisoformat(stamp[:10])
    except (OSError, OverflowError, ValueError):
        pass
    return None


def _preference_snapshot(conn):
    """Only reconcile tables for which a supported schema was actually read."""
    active = {}
    tables = set()
    for table in ("notes", "memory_notes"):
        columns = {r[1] for r in conn.execute(f"pragma table_info({table})")}
        field = next((k for k in ("rule", "text", "content", "note", "body", "value", "preference")
                      if k in columns), None)
        if not field:
            continue
        identity = "id" if "id" in columns else "rowid"
        stamp = next((k for k in ("updated", "updated_at", "date", "created", "created_at") if k in columns), "null")
        where = "where status='active'" if "status" in columns else ""
        for num, text, when in conn.execute(f"select {identity},{field},{stamp} from {table} {where}"):
            active[f"sqlite:{table}:{num}"] = (_line(text), when)
        tables.add(table)
    return tables, active


def _content_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def migrate_from_sqlite(conn, home) -> dict:
    """Mirror live SQLite preferences into versioned observations without modifying the DB."""
    directory = _person(home)
    marker = directory / ".migrated_sqlite_ids.json"
    journal = directory / "observations.jsonl"
    migrated = retracted = 0
    with _locked(directory):
        tables, active = _preference_snapshot(conn)
        saved = json.loads(_read(marker) or "{}")
        if not isinstance(saved, (dict, list)):
            raise ValueError("SQLite 迁移标记格式错误")
        hashes = dict.fromkeys(saved, "") if isinstance(saved, list) else saved.copy()
        # Unqualified legacy row numbers are ambiguous across tables. Rebuild
        # them from the actual observation IDs and the current database rows.
        hashes = {k: v for k, v in hashes.items() if isinstance(k, str) and k.startswith("sqlite:")}
        # Preserve non-SQLite and malformed lines verbatim when marking older versions.
        lines = _read(journal).splitlines()
        rows = [_decode_row(line) for line in lines]
        heads = _sqlite_heads(rows)
        vetoes = _veto_keys(home)
        for source_id in sorted(hashes.keys() | heads.keys() | active.keys()):
            if source_id.split(":", 2)[1] not in tables:
                continue
            index = heads.get(source_id)
            old = rows[index] if index is not None else None
            live = active.get(source_id)
            text, when = live if live is not None else ("", None)
            if live is not None:
                hashes[source_id] = _content_hash(text)
            else:
                hashes.pop(source_id, None)
            acceptable = bool(_key(text)) and not _matches(vetoes, text)
            if acceptable and old and _line(old.get("observation")) == text:
                continue
            if old:
                old["superseded"] = True
                lines[index] = json.dumps(old, ensure_ascii=False)
            if acceptable:
                row = _observation("sqlite_preferences", text, "偏好", 0.9, _sqlite_day(when), "",
                                   uuid.uuid4().hex)
                row.update(source_id=source_id, content_hash=hashes[source_id])
                migrated += 1
            elif old or (live is None and source_id not in heads):
                row = {"source": "sqlite_preferences", "retracted_source_id": source_id, "ts": _now().isoformat()}
                retracted += 1
            else:
                continue
            lines.append(json.dumps(row, ensure_ascii=False))

        # Publish invalidations and their replacements together. If the marker update
        # is interrupted, the live journal heads make the next run idempotent.
        if migrated or retracted:
            _replace(journal, "\n".join(lines) + "\n")
        if hashes != saved:
            _replace(marker, json.dumps(hashes, ensure_ascii=False, sort_keys=True) + "\n")
    return {"ok": True, "migrated": migrated, "retracted": retracted}


def read_profile_for_prompt(home, max_chars=2400) -> str:
    try:
        lines = _read(_person(home) / "profile.md").splitlines()
        vetoes = _veto_keys(home)
        lines = [clean for line in lines if (clean := _screen_profile_line(line, vetoes)) is not None]
        placeholders = {"", "无", "暂无", "暂无记录", "暂无内容", "暂无稳定画像", "暂无画像",
                        "暂无条目", "待观察", "待补充", "待蒸馏", *DIMENSIONS}
        if not any(_key(_claim(line)) not in placeholders for line in lines
                   if not line.lstrip().startswith(("#", "<!--", ">"))):
            return ""
        return "\n".join(lines).strip()[:max_chars]
    except (OSError, ValueError):
        return ""


def latest_diff_summary(home, max_chars=800) -> str:
    try:
        paths = sorted((_person(home) / "diffs").glob("????-??-??.md"), reverse=True)
        if paths:
            vetoes = _veto_keys(home)
            lines = [s for s in _read(paths[0]).splitlines() if not _matches(vetoes, s)
                     and not _matches(vetoes, s.partition("（替代旧项：")[2])]
            if any(_BULLET.match(s) for s in lines):
                return "\n".join(lines).strip()[:max_chars]
    except (OSError, ValueError):
        pass
    return ""
