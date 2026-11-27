"""Offline split, de-identification and sealed evaluation for course calibration.

Teacher labels live in the private manifest only, never in scoring inputs.
This module does not add Word support to the production importer.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import ZipFile, is_zipfile

from paper_reviewer.domain.document import ABSTRACT_HEADING_PATTERN

EXEMPLAR_IDS = (6, 10, 32, 2, 20, 26, 11, 28, 60, 123, 148, 137)
SPLIT_QUOTAS = {
    "60–69": (1, 1, 3),
    "70–79": (2, 5, 12),
    "80–84": (3, 12, 29),
    "85–89": (3, 15, 35),
    "90–94": (2, 6, 11),
    "95–100": (1, 1, 1),
}
SPLIT_SEED = 20261118
_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def score_band(score: float) -> str:
    for minimum, label in (
        (95, "95–100"),
        (90, "90–94"),
        (85, "85–89"),
        (80, "80–84"),
        (70, "70–79"),
        (60, "60–69"),
    ):
        if score >= minimum:
            return label
    return "低于60"


def fingerprint(text: str) -> str:
    value = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text)).casefold()
    return hashlib.sha256(value.encode()).hexdigest()


def student_identity(raw: str, filename: str, name: str) -> str:
    """Prefer labelled IDs; a valid calendar timestamp is not an identity."""
    labelled = re.search(r"学\s*号\s*[:：]?\s*(20\d{10,11})(?!\d)", raw)
    candidates = ([labelled.group(1)] if labelled else []) + re.findall(
        r"(?<!\d)(20\d{10,11})(?!\d)", filename
    )
    for candidate in candidates:
        if len(candidate) == 12:
            try:
                datetime.strptime(candidate, "%Y%m%d%H%M")
            except ValueError:
                pass
            else:
                continue
        return candidate
    return name


def anonymous_text(raw: str, *, name: str, comment: str) -> tuple[str, list[str]]:
    text = unicodedata.normalize("NFKC", raw).replace("\r", "")
    text = re.sub(r"(?m)^word/(?:document|header\d*|footer\d*)\.xml\s*$", "", text)
    abstract = next(
        (
            match
            for match in re.finditer(r"(?m)^\s*\S[^\n]*", text)
            if ABSTRACT_HEADING_PATTERN.match(match.group().lstrip())
        ),
        None,
    )
    warnings: list[str] = []
    if abstract:
        # A detached score can sit between the teacher comment and student
        # title. Match the known cover comment only to locate its end; never
        # pass its content or a trailing standalone score into inference.
        positions = [i for i, char in enumerate(text[: abstract.start()]) if not char.isspace()]
        compact_text = "".join(text[i] for i in positions)
        compact_comment = re.sub(r"\s+", "", unicodedata.normalize("NFKC", comment))
        comment_index = compact_text.find(compact_comment) if compact_comment else -1
        floor = positions[comment_index + len(compact_comment) - 1] + 1 if comment_index >= 0 else 0
        before = text[floor : abstract.start()].rstrip().splitlines()
        titles: list[str] = []
        for line in reversed(before):
            clean = line.strip()
            if re.fullmatch(r"\d{1,4}", clean):
                continue
            if not clean:
                if titles:
                    break
                continue
            if len(clean) > 120 or re.search(
                r"[。；]|评语|得分|姓名|要求|班级|课程试题|考核方法|任课教师", clean
            ):
                break
            titles.insert(0, clean)
            if len(titles) >= 3:
                break
        text = "\n".join(titles) + "\n" + text[abstract.start() :].lstrip()
    else:
        # A known comment can locate the end of the cover, but its contents
        # never become a fact label or a scoring feature.
        normalized_comment = unicodedata.normalize("NFKC", comment).strip()
        if normalized_comment and normalized_comment in text:
            text = text.split(normalized_comment, 1)[1].lstrip()
        else:
            raise ValueError("cannot safely separate student body from teacher cover")
        warnings.append("无独立摘要边界，已依据已核对评语的结束位置分离正文，需核对区段。")
    # A repeated empty review box after the bibliography is still not student work.
    text = re.split(r"(?m)^\s*(?:教师评语|评语)\s*[:：]", text, maxsplit=1)[0]
    if name:
        text = text.replace(name, "[匿名作者]")
    text = re.sub(r"(?<!\d)20\d{10,12}(?!\d)", "[已隐藏编号]", text)
    if re.search(r"教师评语|得分\s*[:：]|任课教师|考核方法|课程试题", text):
        raise ValueError("teacher/cover labels remain in anonymous scoring input")
    if len(text.strip()) < 200:
        raise ValueError("anonymous body is unexpectedly short")
    return text.strip(), warnings


def supplemental_notes(path: Path) -> tuple[list[str], int]:
    """Recover notes omitted by the earlier investigation text extractor."""
    if path.suffix.casefold() == ".pdf":
        import pymupdf

        with pymupdf.open(path) as document:  # type: ignore[no-untyped-call]
            # Count image occurrences and pages containing vector paths. This
            # is an extraction limitation indicator, not a verified chart count.
            images = sum(len(page.get_images()) for page in document)
            vector_pages = sum(bool(page.get_drawings()) for page in document)
        return [], images + vector_pages
    if path.suffix.casefold() != ".docx" or not is_zipfile(path):
        return [], 0
    notes: list[str] = []
    with ZipFile(path) as archive:
        media_count = sum(name.startswith("word/media/") for name in archive.namelist())
        for filename, tag in (("word/endnotes.xml", "endnote"), ("word/footnotes.xml", "footnote")):
            if filename not in archive.namelist():
                continue
            tree = ET.fromstring(archive.read(filename))
            for node in tree.findall(f"w:{tag}", _NS):
                # Word may number a genuine first note as zero and use large
                # positive IDs for separator records. The type is authoritative.
                note_type = node.get(f"{{{_NS['w']}}}type")
                if note_type in {"separator", "continuationSeparator", "continuationNotice"}:
                    continue
                value = "".join(child.text or "" for child in node.findall(".//w:t", _NS))
                if value.strip():
                    notes.append(value.strip())
    return notes, media_count


def prepare_manifest(data_path: Path, text_dir: Path, output: Path) -> dict[str, Any]:
    if (output / "manifest.json").exists():
        raise FileExistsError("frozen split already exists; choose a new dataset directory")
    records = json.loads(data_path.read_text(encoding="utf-8"))
    output.mkdir(parents=True, exist_ok=True)
    input_dir = output / "inputs"
    input_dir.mkdir(exist_ok=True)
    eligible: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for record in records:
        index = int(record["id"])
        if record["score"] is None or index in {67, 85}:
            excluded.append(
                {
                    "id": index,
                    "reason": "missing_score"
                    if record["score"] is None
                    else "conflicting_versions",
                    "score": record["score"],
                }
            )
            continue
        raw = (text_dir / f"{index:03}.txt").read_text(encoding="utf-8")
        body, warnings = anonymous_text(raw, name=record["name"], comment=record["comment"])
        source = Path(record["path"])
        notes, media_count = supplemental_notes(source)
        normalized_body = re.sub(r"\s+", "", unicodedata.normalize("NFKC", body))
        additions = [
            note
            for note in notes
            if re.sub(r"\s+", "", unicodedata.normalize("NFKC", note)) not in normalized_body
        ]
        if additions:
            body += "\n\n原稿脚注或尾注（离线提取补充）\n" + "\n".join(additions)
        if source.suffix.casefold() == ".pdf":
            warnings.append(
                f"原PDF有{media_count}项图片或含矢量绘制的页面记录（非图表数）；"
                "本次离线仅评提取文本，图片、矢量图表及版面未输入模型，"
                "不得据此认定学生缺少图表或图表内容错误，需对原稿复核。"
            )
        elif media_count:
            warnings.append(
                f"原稿有{media_count}个嵌入媒体，纯文本评测不包含这些图片；不得据此认定图表缺失。"
            )
        identity = student_identity(raw, record["file"], record["name"])
        item = {
            "id": index,
            "score": record["score"],
            "band": score_band(record["score"]),
            "identity_hash": fingerprint(identity),
            "body_fingerprint": fingerprint(body),
            "input_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "input_path": f"inputs/{index:03}.txt",
            "warnings": warnings,
            "supplemental_notes": len(additions),
            "media_count": media_count,
        }
        (input_dir / f"{index:03}.txt").write_text(body, encoding="utf-8")
        eligible.append(item)
    # Connected components enforce both identity and normalized body grouping.
    parents = {item["id"]: item["id"] for item in eligible}

    def find(key: int) -> int:
        while parents[key] != key:
            key = parents[key]
        return key

    for field in ("identity_hash", "body_fingerprint"):
        seen: dict[str, int] = {}
        for item in eligible:
            if item[field] in seen:
                parents[find(item["id"])] = find(seen[item[field]])
            seen[item[field]] = item["id"]
    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in eligible:
        groups[find(item["id"])].append(item)
    rng = random.Random(SPLIT_SEED)
    for band, quotas in SPLIT_QUOTAS.items():
        band_groups = [g for g in groups.values() if g[0]["band"] == band]
        if any(len({r["band"] for r in g}) != 1 for g in band_groups):
            raise ValueError("a duplicate group spans bands; numerical labels need review")
        representatives = [g for g in band_groups if any(r["id"] in EXEMPLAR_IDS for r in g)]
        remainder = [g for g in band_groups if g not in representatives]
        rng.shuffle(remainder)
        if sum(map(len, representatives)) != quotas[0]:
            raise ValueError("exemplar quota conflicts with duplicate grouping")
        dev: list[list[dict[str, Any]]] = []
        # Exact grouped subset sum (small data); don't split a duplicate group.
        states: dict[int, list[int]] = {0: []}
        for i, group in enumerate(remainder):
            for size, selected in list(states.items())[::-1]:
                if size + len(group) <= quotas[1]:
                    states.setdefault(size + len(group), [*selected, i])
        if quotas[1] not in states:
            raise ValueError("grouped development quota is impossible")
        dev = [remainder[i] for i in states[quotas[1]]]
        blind = [group for group in remainder if group not in dev]
        if sum(map(len, blind)) != quotas[2]:
            raise ValueError("blind quota does not match eligible corpus")
        for split, selected_groups in (
            ("exemplar", representatives),
            ("development", dev),
            ("blind", blind),
        ):
            for group in selected_groups:
                for row in group:
                    row["split"] = split
                    row["group_id"] = find(row["id"])
    if len(eligible) != 143 or any("split" not in row for row in eligible):
        raise ValueError("expected exactly 143 eligible labelled records")
    manifest = {
        "version": "ai-intro-corpus-2-anonymous-cleanup",
        "seed": SPLIT_SEED,
        "records": eligible,
        "excluded": excluded,
        "counts": dict(Counter(row["split"] for row in eligible)),
    }
    encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2)
    (output / "manifest.json").write_text(encoded, encoding="utf-8")
    (output / "manifest.sha256").write_text(hashlib.sha256(encoded.encode()).hexdigest())
    return manifest


def load_manifest(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    expected = path.with_suffix(".sha256").read_text().strip()
    if hashlib.sha256(text.encode()).hexdigest() != expected:
        raise ValueError("frozen manifest checksum mismatch")
    value: dict[str, Any] = json.loads(text)
    for row in value["records"]:
        raw = (path.parent / row["input_path"]).read_text(encoding="utf-8").encode("utf-8")
        if hashlib.sha256(raw).hexdigest() != row["input_sha256"]:
            raise ValueError(f"anonymous input changed: {row['id']}")
    return value


def claim_blind_access(dataset: Path, corpus: dict[str, Any], version: dict[str, Any]) -> None:
    """Keep a cohort used even after correcting its anonymous input text."""
    inputs = sorted(
        (row["id"], row["input_sha256"]) for row in corpus["records"] if row["split"] == "blind"
    )
    digest = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
    marker = dataset / "blind-access.json"
    registry = dataset.parent / ".blind-access" / f"{digest}.json"
    cohort = sorted(
        (row["id"], row.get("identity_hash", row["id"]))
        for row in corpus["records"]
        if row["split"] == "blind"
    )
    cohort_digest = hashlib.sha256(json.dumps(cohort).encode()).hexdigest()
    cohort_registry = dataset.parent / ".blind-access" / f"cohort-{cohort_digest}.json"
    for existing in (marker, registry, cohort_registry):
        if existing.exists():
            previous = json.loads(existing.read_text(encoding="utf-8"))
            if previous["version"] != version:
                raise ValueError("blind inputs already used by another version; no longer unseen")
    record = {
        "version": version,
        "blind_inputs_sha256": digest,
        "blind_cohort_sha256": cohort_digest,
        "state": "opened; no longer unseen",
    }
    registry.parent.mkdir(parents=True, exist_ok=True)
    for destination in (registry, cohort_registry):
        try:
            with destination.open("x", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False, indent=2)
        except FileExistsError:
            if json.loads(destination.read_text(encoding="utf-8"))["version"] != version:
                raise ValueError("blind inputs concurrently claimed by another version") from None
    if not marker.exists():
        marker.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def evaluation_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [row for row in rows if row.get("suggested_score") is not None]
    errors = [float(row["suggested_score"]) - float(row["teacher_score"]) for row in valid]
    if not errors:
        return {"count": 0, "pending": len(rows), "passed": False}
    n = len(errors)
    mae = sum(abs(e) for e in errors) / n
    bias = sum(errors) / n
    within = sum(abs(e) <= 5 for e in errors) / n
    covered = (
        sum(
            row.get("reference_lower") is not None
            and row["reference_lower"] <= row["teacher_score"] <= row["reference_upper"]
            for row in valid
        )
        / n
    )
    return {
        "count": n,
        "pending": len(rows) - n,
        "mae": mae,
        "signed_bias": bias,
        "within_5": within,
        "interval_coverage": covered,
        "over_10_ids": [r["id"] for r, e in zip(valid, errors, strict=True) if abs(e) > 10],
        "passed": n == len(rows) and mae <= 5 and abs(bias) <= 2 and within >= 0.75,
    }


def stability_sample(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fixed stratified twelve from development, never peek at blind predictions."""
    quotas = dict(zip(SPLIT_QUOTAS, (1, 3, 2, 3, 2, 1), strict=True))
    selected = []
    for band, count in quotas.items():
        candidates = sorted(
            (r for r in records if r["split"] == "development" and r["band"] == band),
            key=lambda r: r["id"],
        )
        if len(candidates) < count:
            raise ValueError("insufficient development records for stability sample")
        selected.extend(candidates[:count])
    return selected


def interval_half_width(rows: list[dict[str, Any]]) -> int:
    if len(rows) < 30 or any(row.get("suggested_score") is None for row in rows):
        raise ValueError("at least 30 complete development scores are required")
    errors = sorted(abs(row["suggested_score"] - row["teacher_score"]) for row in rows)
    # Nearest-rank empirical 80th percentile, specified and versioned.
    return int(max(3, math.ceil(errors[math.ceil(0.8 * len(errors)) - 1])))
