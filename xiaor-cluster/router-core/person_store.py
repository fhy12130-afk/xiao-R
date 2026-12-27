"""Evidence-backed, owner-vetoable profile stored under XIAOR_HOME/router/person."""
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime
import fcntl
from functools import lru_cache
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
_OWNER_SOURCES = {"wechat", "terminal", "mac", "workbench", "interview", "mail", "sqlite_preferences", "seed_profile"}
_EXPLICIT_SOURCES = {"sqlite_preferences", "seed_profile"}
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


def development_report_style(text):
    """Recognize explicit owner instructions, never copy free text into a prompt."""
    text = _plain_claim(text)
    if not re.search(r"后台开发|开发过程|开发进度|后台任务|测试.{0,8}上线", text):
        return None
    if re.search(r"(?:恢复|重新|需要详细)汇报(?:后台)?开发(?:过程|进度)|(?:不要|不能|别|不再)只(?:汇)?报", text):
        return "default"
    if re.search(r"(?:不|不要|不用|无需|不必|没必要|别|禁止)(?:再)?(?:跟我|向我)?汇报(?:后台)?开发(?:过程|进度)"
                 r"|(?:后台)?开发(?:的)?(?:过程|进度).{0,12}(?:不用|不要|无需|不必|没必要|别)(?:再)?(?:跟我|向我)?汇报"
                 r"|只(?:需|要)?(?:汇报|报|看).{0,20}(?:最终)?结果"
                 r"|最终结果.{0,16}上线.{0,8}统一汇报", text):
        return "results_only"
    return None


def read_development_report_style(home):
    """Use owner evidence even when the prompt profile has been truncated."""
    try:
        directory = _person(home)
        stat = (directory / "observations.jsonl").lstat()
        revision = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        return _stored_report_style(directory, revision, tuple(_veto_keys(home)))
    except (OSError, ValueError):
        return None


@lru_cache(maxsize=4)
def _stored_report_style(directory, revision, vetoes):
    """Revisit the journal only on append, replacement or a change to vetoes."""
    style = None
    for row in _rows(directory):
        # Live memory_notes are resolved separately, including revisions/deletions.
        if row["source"] not in _OWNER_SOURCES or row["source"] == "sqlite_preferences":
            continue
        value = row.get("development_report_style")
        if value is None and not row.get("input_hash") and _is_explicit_row(row):
            value = development_report_style(row["observation"])
        if value in ("results_only", "default") and not (
                _matches(vetoes, row["observation"]) or _matches(vetoes, _subject(row["subject"]))):
            style = value
    return style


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
                       date_str=None, subject_key="", respect_blind=True, event_id="", source_text="",
                       explicit=False) -> dict:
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
    if explicit:
        row["explicit"] = True
    if source in _OWNER_SOURCES and source != "sqlite_preferences":
        style = development_report_style(row["observation"])
        confirmed = development_report_style(_line(source_text)) == style if source_text else explicit
        if style and confirmed:
            row["development_report_style"] = style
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


def _is_explicit_row(row):
    source = _source(row.get("source", ""))
    if source in _EXPLICIT_SOURCES:
        return True
    try:
        conf = float(row.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0.0
    return bool(row.get("explicit")) and conf >= 0.85


def _merge_map(merge_fn, rows, vetoes):
    """Optional LLM subject consolidation over existing on-disk observations only."""
    if not merge_fn:
        return {}
    samples = {}
    for row in rows:
        source = _source(row["source"])
        if not source:
            continue
        subj_key = _subject(row["subject"])
        if _matches(vetoes, row["observation"]) or _matches(vetoes, subj_key):
            continue
        topic = (row["category"], subj_key)
        if topic not in samples:
            samples[topic] = {"category": row["category"], "subject": row["subject"], "observation": row["observation"]}
    if len(samples) < 2:
        return {}
    from memory_index import redact
    payload = {
        "topics": [{k: redact(v) for k, v in sample.items()} for sample in samples.values()],
        "instruction": (
            "在同一维度（category）内对照 observation 判断含义。表达相同核心分工、汇报习惯、巡检口径"
            "或其他同一偏好的同义 subject 必须归并，即使一个是旧 SQLite 长句标题，另一个是新蒸馏短标题。"
            "例如都要求后台开发只报最终结果时，将「开发协作与汇报方式」和「后台开发与改造任务不再汇报中间过程」"
            "统一为「开发汇报方式」。仅在含义或约束条件确实不同时保留拆分。"
            "返回 merges 数组 [{category, from_subject, to_subject}]，逐一列出需改名的原标题，"
            "同组直接指向同一个简短规范 subject（2–12 字），不要链式改名。"
        ),
    }
    try:
        res = merge_fn(payload)
    except Exception:
        return {}
    if not isinstance(res, dict) or not isinstance(res.get("merges"), list):
        return {}
    mapping = {}
    for item in res["merges"]:
        if not isinstance(item, dict):
            continue
        cat = item.get("category")
        src = _line(item.get("from_subject", ""))
        dst = _line(item.get("to_subject", "")).replace("【", "(").replace("】", ")")
        if cat in DIMENSIONS and _key(src) and _key(dst) and len(dst) <= 48:
            mapping[(cat, _subject(src))] = dst
    return mapping


def _eligible(home, directory, minimum, *, promote_explicit=False, subject_merges=None):
    groups = defaultdict(lambda: defaultdict(list))
    vetoes = _veto_keys(home)
    rejected = 0
    seen = set()
    merges = subject_merges or {}
    for row in _rows(directory):
        source = _source(row["source"])
        if not source:
            continue
        raw_subject = row["subject"]
        subject = _subject(raw_subject)
        if _matches(vetoes, row["observation"]) or _matches(vetoes, subject):
            rejected += 1
            continue
        keys = set(_dedup_keys(row))
        if not seen.isdisjoint(keys):
            continue
        seen.update(keys)
        canonical_display = merges.get((row["category"], subject), raw_subject)
        merged_subject = _subject(canonical_display)
        if _matches(vetoes, merged_subject):
            rejected += 1
            continue
        # A shared subject may have contradictory observations. Each distinct claim
        # has to qualify on its own before it can replace the previous one.
        topic = row["category"], merged_subject
        claim_bucket = _claim_key(row["observation"])
        # When subject_merges collapsed explicit/implicit phrasing on the same topic,
        # group identical polarity/explicit statements by merged topic unless contradictory.
        groups[topic][claim_bucket].append(
            dict(row, subject=canonical_display, subject_key=merged_subject, source=source)
        )
    eligible = {}
    insufficient = 0
    for topic, variants in groups.items():
        candidates = []
        supported_claims = set()
        for claim, rows in variants.items():
            independent = {(r["date"], _line(r["source"]).casefold()) for r in rows}
            required = 1 if (promote_explicit and any(_is_explicit_row(r) for r in rows)) else minimum
            if len(independent) < required:
                insufficient += 1
                continue
            supported_claims.add(claim)
            ordered = sorted(rows, key=lambda r: (r["date"], r.get("ts", "")))
            last_seen = {(r["date"], _line(r["source"]).casefold()): (r["date"], r.get("ts", ""))
                         for r in ordered}
            # A single recurrence of a superseded claim cannot outweigh a newer
            # pattern supported by a full fresh set of independent observations.
            rank = sorted(last_seen.values())[-required]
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


def _short_subject(subject, text=""):
    short_subj = _line(subject)
    if len(short_subj) > 24 or (text and _key(short_subj) == _key(text)):
        m_colon = re.match(r"^([^：:；;，,。]{2,20})[：:；;，,。]", short_subj)
        if m_colon:
            short_subj = m_colon.group(1)
        if not m_colon or (text and _key(short_subj) == _key(text)):
            end = 18
            for word in re.finditer(r"[A-Za-z0-9]+", short_subj):
                if word.start() < end < word.end():
                    end = word.end() if word.end() <= 24 else word.start()
                    break
            while end < min(24, len(short_subj)) and short_subj[end] in ")）":
                end += 1
            short_subj = short_subj[:end]
    # Drop a partial parenthetical, including any complete pairs nested inside it.
    opened = []
    for pos, char in enumerate(short_subj):
        if char in "(（":
            opened.append(pos)
        elif char in ")）" and opened:
            opened.pop()
    if opened:
        short_subj = short_subj[:opened[0]]
    return short_subj.rstrip("，,、：:；; ")


def _apply_profile(home, directory, eligible, choices, day):
    path = directory / "profile.md"
    original = _read(path)
    lines = (original or "# 主人稳定画像\n").splitlines()
    vetoes = _veto_keys(home)
    topic_entries = []
    short_key_counts = defaultdict(int)
    for topic, (rows, count, supported_claims) in eligible.items():
        category, subject_key = topic
        row = rows[-1]
        subject = _line(row["subject"])
        choice = choices.get(topic)
        text = choice if choice in {r["observation"] for r in rows} else _line(row["observation"])
        if _matches(vetoes, text):
            continue
        short_subj = _short_subject(subject, text)
        short_key = _subject(short_subj) if short_subj else ""
        all_claims = supported_claims | {_claim_key(r["observation"]) for r in rows}
        topic_entries.append({
            "category": category,
            "subject_key": subject_key,
            "short_subj": short_subj,
            "short_key": short_key,
            "row": row,
            "count": count,
            "supported_claims": supported_claims,
            "all_claims": all_claims,
            "text": text,
        })
        if short_key:
            short_key_counts[(category, short_key)] += 1

    def _matches_topic(section_name, line_text, entry):
        if section_name != entry["category"] or not _BULLET.match(line_text):
            return False
        item = _PROFILE_ITEM.match(line_text)
        claim_text = _claim(line_text)
        claim_subj = _subject(claim_text)
        subject_key = entry["subject_key"]
        if item:
            item_key = _subject(item[1])
            if item_key == subject_key:
                # A longer subject can back up to this exact title at a word boundary.
                return (short_key_counts[(section_name, item_key)] <= 1
                        or _claim_key(claim_text) in entry["all_claims"])
            if item_key != entry["short_key"]:
                return False
        elif entry["short_key"] or not _EVIDENCE.search(line_text):
            return claim_subj == subject_key
        # A shortened or omitted display label cannot establish the topic, even if
        # unique in this batch. Require the full subject or a supported claim.
        return claim_subj == subject_key or _claim_key(claim_text) in entry["all_claims"]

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
            if _EVIDENCE.search(line) and not any(_matches_topic(section, line, entry) for entry in topic_entries):
                item = _PROFILE_ITEM.match(line)
                label = _line(item[1]) if item else _short_subject(_claim(line))
                changes.append(f"删除 · 【{label}】当前独立证据不足" if label else "删除 · 当前独立证据不足")
                continue
        kept.append(line)
    lines = kept
    promoted, updated = [], []
    for entry in topic_entries:
        category = entry["category"]
        row = entry["row"]
        count = entry["count"]
        supported_claims = entry["supported_claims"]
        text = entry["text"]
        short_subj = entry["short_subj"]
        heading = "## " + category
        if heading not in lines:
            lines.extend(["", heading])
        start = lines.index(heading) + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith("#")), len(lines))
        matches = [i for i in range(start, end) if _matches_topic(category, lines[i], entry)]
        prefix = f"- 【{short_subj}】{text}" if short_subj and _key(short_subj) != _key(text) else f"- {text}"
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


def distill_observations(home, *, llm_fn=None, min_evidence=3, today=None,
                         promote_explicit=False, merge_fn=None) -> dict:
    directory = _person(home)
    day = _day(today or _now())
    minimum = max(3, int(min_evidence))
    subject_merges = {}
    if merge_fn:
        with _locked(directory):
            vetoes = _veto_keys(home)
            snapshot = list(_rows(directory))
        subject_merges = _merge_map(merge_fn, snapshot, vetoes)
    choices = {}
    if llm_fn:
        with _locked(directory):
            eligible, _, _ = _eligible(home, directory, minimum,
                                       promote_explicit=promote_explicit,
                                       subject_merges=subject_merges)
        choices = _refinements(llm_fn, eligible)
    # Vetoes and observations may have changed while the optional model was running.
    with _locked(directory):
        if merge_fn and (snapshot != list(_rows(directory)) or vetoes != _veto_keys(home)):
            subject_merges = {}
        eligible, insufficient, rejected = _eligible(home, directory, minimum,
                                                     promote_explicit=promote_explicit,
                                                     subject_merges=subject_merges)
        promoted, updated, diff = _apply_profile(home, directory, eligible, choices, day)
    return {"ok": True, "promoted": promoted, "updated": updated, "skipped_insufficient": insufficient,
            "skipped_vetoed": rejected, "diff_path": diff}


_SECTION_TO_DIM = (
    (("基本", "身份"), "身份"),
    (("作息", "时间"), "作息"),
    (("科研", "工作", "工程", "背景", "笔记", "主线", "副线"), "工作习惯"),
    (("决策",), "决策方式"),
    (("表达", "沟通", "写作"), "表达习惯"),
    (("雷区", "红线", "底线", "严谨"), "雷区"),
    (("情绪",), "情绪信号"),
)


def _infer_seed_dim(heading, text):
    for keys, dim in _SECTION_TO_DIM:
        if any(k in text for k in keys) and dim == "雷区":
            return dim
    for keys, dim in _SECTION_TO_DIM:
        if any(k in heading for k in keys):
            return dim
    return "偏好"


def seed_from_user_profile(home, profile_md_path, *, default_date=None) -> dict:
    """Idempotently seed baseline observations from an owner-maintained user-profile.md."""
    src = Path(profile_md_path)
    if not src.is_file():
        return {"ok": True, "seeded": 0, "skipped": 0}
    text = src.read_text(encoding="utf-8", errors="replace")
    # Strip optional YAML frontmatter
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        try:
            end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
            lines = lines[end + 1:]
        except StopIteration:
            pass
    heading = ""
    fallback_day = _day(default_date or _now())
    seeded = skipped = 0
    for raw in lines:
        s = raw.strip()
        if s.startswith("## "):
            heading = s[3:].strip()
            continue
        if not _BULLET.match(s):
            continue
        body = _BULLET.sub("", s).strip()
        m_date = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(.+)$", body)
        entry_day = m_date.group(1) if m_date else fallback_day
        entry = (m_date.group(2) if m_date else body).strip()
        entry = entry.replace("**", "")
        if not _key(entry):
            continue
        # Extract concise subject before first Chinese/English colon when present
        m_subj = re.match(r"^([^：:]{2,26})[：:]\s*(.+)$", entry)
        subj = m_subj.group(1).strip() if m_subj else entry[:24]
        dim = _infer_seed_dim(heading, entry)
        digest = hashlib.sha256(f"{dim}|{entry}".encode("utf-8")).hexdigest()[:16]
        res = record_observation(
            home, "seed_profile", entry,
            category=dim, confidence=0.95, date_str=entry_day,
            subject_key=subj, respect_blind=False,
            event_id=f"seed:{digest}", explicit=True,
        )
        if res.get("ok") and not res.get("skipped"):
            seeded += 1
        else:
            skipped += 1
    return {"ok": True, "seeded": seeded, "skipped": skipped}


def _norm_quote(text):
    return "".join(ch for ch in unicodedata.normalize("NFKC", text or "").casefold() if ch.isalnum())


def extract_observations_from_turns(conn, home, *, extract_fn, max_turns=80, today=None) -> dict:
    """Mine new owner chat turns for grounded observations, advancing cursor only on success."""
    directory = _person(home)
    cursor_path = directory / ".distill_cursor.json"
    saved = json.loads(_read(cursor_path) or "{}")
    last_id = int(saved.get("last_turn_id", 0) or 0)
    if last_id == 0:
        rows = list(reversed(conn.execute(
            "select id, sid, role, text from turns where sid not like 'self-%' order by id desc limit ?",
            (int(max_turns),),
        ).fetchall()))
    else:
        rows = conn.execute(
            "select id, sid, role, text from turns where id > ? and sid not like 'self-%' order by id asc limit ?",
            (last_id, int(max_turns)),
        ).fetchall()
    if not rows:
        return {"ok": True, "turns": 0, "recorded": 0, "rejected_ungrounded": 0, "last_turn_id": last_id}

    max_id = rows[-1][0]
    user_texts = [str(r[3] or "") for r in rows if r[2] == "user" and not str(r[3] or "").strip().startswith("/")]
    if not user_texts:
        _replace(cursor_path, json.dumps({"last_turn_id": max_id, "updated": _now().isoformat()}, ensure_ascii=False) + "\n")
        return {"ok": True, "turns": len(rows), "recorded": 0, "rejected_ungrounded": 0, "last_turn_id": max_id}

    from memory_index import redact
    norm_corpus = "\n".join(_norm_quote(redact(t)) for t in user_texts)
    existing_subjects = sorted({r["subject"] for r in _rows(directory)})[:80]
    transcript = [
        {"id": r[0], "role": r[2], "text": redact(str(r[3] or ""))[:1200]}
        for r in rows
        if not (r[2] == "user" and str(r[3] or "").strip().startswith("/"))
    ]
    payload = {
        "existing_profile": redact(read_profile_for_prompt(home, max_chars=1800)),
        "existing_subjects": [redact(s) for s in existing_subjects],
        "turns": transcript,
    }
    res = extract_fn(payload)
    if not isinstance(res, dict) or not isinstance(res.get("observations"), list):
        return {"ok": False, "error": "extract_fn returned invalid payload", "turns": len(rows),
                "recorded": 0, "rejected_ungrounded": 0, "last_turn_id": last_id}

    day = _day(today or _now())
    recorded = rejected_ungrounded = skipped = 0
    for idx, item in enumerate(res["observations"][:12]):
        if not isinstance(item, dict):
            continue
        cat = item.get("category")
        subj = _line(item.get("subject", ""))[:40]
        obs = _line(item.get("observation", ""))
        quote = _line(item.get("quote", ""))
        explicit = bool(item.get("explicit", False))
        try:
            conf = float(item.get("confidence", 0.8))
        except (TypeError, ValueError):
            conf = 0.8
        nq = _norm_quote(quote)
        if cat not in DIMENSIONS or not subj or not obs or len(nq) < 4 or nq not in norm_corpus:
            rejected_ungrounded += 1
            continue
        out = record_observation(
            home, "wechat", obs,
            category=cat, confidence=min(1.0, max(0.0, conf)), date_str=day,
            subject_key=subj, respect_blind=False,
            event_id=f"dream-turn:{max_id}:{idx}", source_text=quote,
            explicit=explicit,
        )
        if out.get("ok") and not out.get("skipped"):
            recorded += 1
        else:
            skipped += 1

    _replace(cursor_path, json.dumps({"last_turn_id": max_id, "updated": _now().isoformat()}, ensure_ascii=False) + "\n")
    return {"ok": True, "turns": len(rows), "recorded": recorded, "skipped": skipped,
            "rejected_ungrounded": rejected_ungrounded, "last_turn_id": max_id}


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
