#!/usr/bin/env python3
"""Read AA Intelligence Index v5 records into one compact JSON payload.

The models leaderboard embeds only the configurations AA currently features (285 on
2026-11-09). Plan rows map many configurations it no longer embeds, so each of those is read
from its own model page. Both sources are reduced to the same compact record: identity,
prices, flags and a "benchmarks" map keyed by AA evaluation slug. That map is what
aa_v5_reconstruct.py needs, so a snapshot built from this payload is self-contained.

Usage:
  python scripts/fetch_aa_v5_payload.py --out _build/aa-v5/payload.json [--slugs extra-slug ...]

The slugs read from model pages are every AA slug the persisted configuration map (plus
MAP_ADDITIONS) and older measured snapshots name, every proxy anchor in proxy_estimates.py,
and any --slugs given. Requests are sequential with a one-second pause. A page that cannot be
read after three tries fails the run rather than producing a payload with a gap; a 404 is
recorded in modelPagesWithoutRecord.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from compute import SCORE_FILES  # noqa: E402
from proxy_estimates import SAME_WEIGHTS  # noqa: E402
from build_aa_v5_snapshot import configuration_map, prior_snapshot  # noqa: E402

LEADERBOARD = "https://artificialanalysis.ai/leaderboards/models"
MODEL_PAGE = "https://artificialanalysis.ai/models/{}"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) real-api-pricing/1.0"
PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
VERSION_RE = re.compile(r"Intelligence Index v(\d+(?:\.\d+)*)")
DECODER = json.JSONDecoder()

# Model-page field -> AA evaluation slug (the leaderboard's "scores" keys). Matched by value
# on configurations present in both sources on 2026-11-09.
PAGE_FIELDS = {
    "automationBenchPartialScore": "automationbench-aa", "terminalBench40": "terminalbench-4-0",
    "terminalBench41": "terminalbench-4-1",
    "frontierCode20": "frontiercode-2-0", "omniscience": "omniscience", "gdpPdfAllPass": "gdp-pdf",
    "hleDiamond": "hle-diamond", "critptAgenticHard": "critpt-v2-hard", "terminalBenchScience": "terminal-bench-science",
    "analystAgent": "aa-analyst-agent", "apexAgents": "apex-agents-aa",
    "lcr": "artificial-analysis-long-context-reasoning", "critpt": "critpt", "enterpriseOpsGym": "enterprise-ops-gym-aa",
    "frontierCode": "frontiercode", "gdpval": "gdpval-aa-normalized", "gpqa": "gpqa-diamond",
    "hle": "humanitys-last-exam", "ifbench": "ifbench", "mlcrOverall": "mlcr-aa", "mmmuPro": "mmmu-pro",
    "scicode": "scicode", "tau2": "tau2-bench", "tauBanking": "tau3-banking", "terminalBench21": "terminalbench-2-1",
    "terminalbenchHard": "terminalbench-hard",
    # Read from model pages since the leaderboard stopped embedding these models (2026-11-23);
    # values checked equal to the leaderboard's slug-keyed scores in the prior v5 snapshot.
    "omniscienceAccuracy": "omniscience-accuracy", "harveyLab": "harvey-lab-aa",
    "healthbench": "healthbench", "healthbenchProfessional": "healthbench-professional",
    "vials": "vials-aa", "vialsScore": "vials-aa",  # renamed vialsScore -> vials by 2026-12-12
    "aa3dElo": "aa-3d", "code2videoElo": "code2video-aa", "itBenchSre": "itbench-aa",
}
IDENTITY = ("slug", "name", "shortName", "intelligenceIndex", "intelligenceIndexIsEstimated", "isReasoning",
            "isOpenWeights", "deprecated", "modelCreatorName", "price1mInputTokens", "price1mOutputTokens",
            "cacheHitPrice", "contextWindowTokens")


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class _FollowPermanentRedirects(urllib.request.HTTPRedirectHandler):
    """Follow 308 like 307. Python before 3.11 refuses 308, and Artificial Analysis now answers
    per-effort model URLs (claude-opus-5-high) with a 308 to the model's shared page, which
    still carries every effort's record under its own slug (2026-11-23)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code == 308:
            code = 307
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302


_OPENER = urllib.request.build_opener(_FollowPermanentRedirects)


def read(url: str) -> tuple[str, str]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    with _OPENER.open(request, timeout=90) as response:
        html = response.read().decode("utf-8", errors="replace")
    body = "".join(json.loads('"' + piece + '"') for piece in PUSH_RE.findall(html))
    return html, body


def version_of(html: str) -> str | None:
    found = VERSION_RE.findall(html)
    return max(found, key=lambda v: tuple(int(p) for p in v.split("."))) if found else None


_EFFORT_SUFFIXES = {
    "high": "-high", "low": "-low", "medium": "-medium", "xhigh": "-xhigh",
    "non-reasoning": "-non-reasoning", "reasoning": "-reasoning",
}


def leaderboard_slug(m: dict) -> str | None:
    """Configuration slug for a leaderboard row, or None when it cannot be told apart.

    The leaderboard no longer carries a configuration ``slug`` (checked 2026-12-21: every
    row's top-level ``slug`` is absent). Each row names its release (``release.slug``) and
    an effort ``suffix``. A model page's slug is the release slug for the default (max)
    effort and ``<release>-<effort>`` otherwise, with ``Max``/``None`` meaning the default.
    Suffixes that are not a plain effort (``Medium, Default Fallback``, ``64K Context``)
    cannot be mapped confidently, so those rows yield None rather than a guessed slug.
    """
    release = (m.get("release") or {}).get("slug")
    if not release:
        return None
    suffix = (m.get("suffix") or "").strip()
    if suffix in ("", "Max"):
        return release
    key = suffix.lower()
    if key in _EFFORT_SUFFIXES:
        return release + _EFFORT_SUFFIXES[key]
    return None


def leaderboard_record(m: dict) -> dict:
    benchmarks = {k: v for k, v in (m.get("scores") or {}).items() if number(v) is not None}
    # The headline ``omniscience`` score is a top-level field, not a scores entry, on both
    # the leaderboard and model pages. Without it the v5 component reads as missing.
    if number(m.get("omniscience")) is not None:
        benchmarks["omniscience"] = m["omniscience"]
    record = {k: m.get(k) for k in IDENTITY}
    record["slug"] = leaderboard_slug(m)
    record.update({"modelCreatorName": m.get("modelCreatorName"), "benchmarks": benchmarks, "readFrom": "leaderboard"})
    return record


def _best_page_object(body: str, slug: str) -> dict | None:
    """Pick the richest object on the page whose own slug is slug."""
    best = None
    for match in re.finditer(r'"slug":"%s"' % re.escape(slug), body):
        depth, i = 0, match.start()
        while i > 0:
            i -= 1
            if body[i] == "}":
                depth += 1
            elif body[i] == "{":
                if depth == 0:
                    break
                depth -= 1
        try:
            obj, _ = DECODER.raw_decode(body[i:])
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("slug") == slug and "intelligenceIndex" in obj:
            if best is None or len(obj) > len(best):
                best = obj
    return best


def _reduce_page_object(best: dict) -> dict:
    benchmarks = {s: best[f] for f, s in PAGE_FIELDS.items() if number(best.get(f)) is not None}
    # The leaderboard publishes the complement of the page's hallucination rate.
    if number(best.get("omniscienceHallucinationRate")) is not None:
        benchmarks["omniscience-non-hallucination"] = 1 - best["omniscienceHallucinationRate"]
    elo = ((best.get("briefcaseBreakdown") or {}).get("overall") or {}).get("elo")
    if number(elo) is not None:
        benchmarks["aa-briefcase"] = elo
    record = {k: best.get(k) for k in IDENTITY}
    creator = best.get("creator") if isinstance(best.get("creator"), dict) else {}
    record.update({"modelCreatorName": best.get("modelCreatorName") or creator.get("name"),
                   "benchmarks": benchmarks, "readFrom": "model-page"})
    return record


def page_record_and_raw(body: str, slug: str) -> tuple[dict, dict] | None:
    """Reduce a model page, keeping the raw page object for rename detection."""
    best = _best_page_object(body, slug)
    return (_reduce_page_object(best), best) if best is not None else None


def page_record(body: str, slug: str) -> dict | None:
    """Pick the richest object on the page whose own slug is slug, and reduce it."""
    pair = page_record_and_raw(body, slug)
    return pair[0] if pair is not None else None


def prior_benchmarks() -> dict[str, dict]:
    """Benchmark values by model slug from the prior v5 snapshot."""
    _, prior = prior_snapshot()
    return {r["slug"]: dict(r.get("benchmarks") or {}) for r in prior["rawRecords"]["aa_intelligence_index"]}


MIN_RENAME_RECORDS = 2


def adopt_renamed_fields(observations, prior: dict[str, dict]) -> list[dict]:
    """Adopt a renamed page field only on a single, consistent value match.

    observations is a list of (reduced record, raw page object) pairs. For each benchmark slug
    the prior snapshot had for that model but the reduced record lacks, scan the raw object's
    top-level numeric fields that PAGE_FIELDS does not already map. A slug is adopted only when
    every record with a match points to the same single field and no record matches more than
    one field, and at least MIN_RENAME_RECORDS records agree. Adopted values are written into the reduced records; PAGE_FIELDS is not changed.
    Returns [{"slug": ..., "field": ..., "records": N}].
    """
    observations = list(observations)
    fields_by_slug: dict[str, set[str]] = {}
    blocked: set[str] = set()
    counts: dict[tuple[str, str], int] = {}
    for record, raw in observations:
        if not isinstance(raw, dict):
            continue
        for bench_slug, prior_value in (prior.get(record.get("slug")) or {}).items():
            if bench_slug in (record.get("benchmarks") or {}) or number(prior_value) is None:
                continue
            matches = [f for f, v in raw.items()
                       if f not in PAGE_FIELDS and number(v) is not None and abs(v - prior_value) < 1e-9]
            if len(matches) > 1:
                blocked.add(bench_slug)
            elif len(matches) == 1:
                fields_by_slug.setdefault(bench_slug, set()).add(matches[0])
                counts[(bench_slug, matches[0])] = counts.get((bench_slug, matches[0]), 0) + 1
    adopted = {}
    renames = []
    for bench_slug in sorted(fields_by_slug):
        if bench_slug in blocked or len(fields_by_slug[bench_slug]) != 1:
            continue
        field = next(iter(fields_by_slug[bench_slug]))
        if counts[(bench_slug, field)] < MIN_RENAME_RECORDS:
            continue  # one match can be a coincidence (two fields both 0 or 50.0)
        adopted[bench_slug] = field
        renames.append({"slug": bench_slug, "field": field, "records": counts[(bench_slug, field)]})
    for record, raw in observations:
        if not isinstance(raw, dict):
            continue
        for bench_slug, field in adopted.items():
            prior_value = (prior.get(record.get("slug")) or {}).get(bench_slug)
            if prior_value is None or bench_slug in (record.get("benchmarks") or {}):
                continue
            if number(raw.get(field)) is not None and abs(raw[field] - prior_value) < 1e-9:
                record.setdefault("benchmarks", {})[bench_slug] = raw[field]
    return renames


def mapped_slugs() -> set[str]:
    """Every configuration the next build maps: the persisted map plus MAP_ADDITIONS, and older measured rows."""
    slugs = {e["slug"] for e in configuration_map(prior_snapshot()[1])}
    for name in SCORE_FILES:
        archive = json.loads((ROOT / "data/research" / name).read_text(encoding="utf-8"))
        for row in archive.get("scores", []):
            sec = row.get("secondary") or {}
            if row.get("boardId") == "aa_intelligence_index" and sec.get("slug") and not sec.get("proxy"):
                slugs.add(sec["slug"])
    return slugs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True)
    parser.add_argument("--slugs", nargs="*", default=[])
    args = parser.parse_args()

    html, body = read(LEADERBOARD)
    key = body.find('"initialModels"')
    if key < 0:
        raise SystemExit("leaderboard has no initialModels payload")
    models, _ = DECODER.raw_decode(body[body.index("[", key):])
    records = {}
    for m in models:
        record = leaderboard_record(m)
        if record.get("slug"):
            records[record["slug"]] = record
    wanted = sorted(mapped_slugs() | {e["anchor"] for e in SAME_WEIGHTS} | set(args.slugs))
    missing, failed, page_observations = [], [], []
    for n, slug in enumerate(wanted, 1):
        page = None
        for attempt in range(3):
            try:
                _, page = read(MODEL_PAGE.format(slug))
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    # AA has no page for this slug: a real absence, recorded below. The builder still
                    # refuses the payload if the prior v5 snapshot had data for it.
                    page = ""
                    break
                print(f"{slug}: attempt {attempt + 1}: {exc}", file=sys.stderr)
                time.sleep(5.0)
            except OSError as exc:
                print(f"{slug}: attempt {attempt + 1}: {exc}", file=sys.stderr)
                time.sleep(5.0)
        if page is None:
            failed.append(slug)
            continue
        pair = page_record_and_raw(page, slug) if page else None
        record = pair[0] if pair is not None else None
        if record is None:
            missing.append(slug)
        else:
            page_observations.append((slug, record, pair[1]))
            if slug not in records or len(record["benchmarks"]) > len(records[slug]["benchmarks"]):
                # Model pages carry the full evaluation set; prefer them when richer.
                records[slug] = record
        print(f"[{n}/{len(wanted)}] {slug}", file=sys.stderr)
        time.sleep(1.0)

    if failed:
        # A page that could not be read is not evidence that AA dropped the configuration.
        raise SystemExit(f"could not read {len(failed)} model page(s): {', '.join(failed)}")

    field_renames = adopt_renamed_fields(
        [(record, raw) for _slug, record, raw in page_observations], prior_benchmarks())
    for rename in field_renames:
        print(f"AA field rename adopted: {rename['field']} -> {rename['slug']} "
              f"({rename['records']} record(s))", file=sys.stderr)
    # Carry an adopted value into the kept record when the leaderboard record won on richness.
    for slug, record, _raw in page_observations:
        kept = records.get(slug)
        if kept is not None and kept is not record:
            for rename in field_renames:
                bench = rename["slug"]
                if bench in record.get("benchmarks", {}) and bench not in kept.get("benchmarks", {}):
                    kept.setdefault("benchmarks", {})[bench] = record["benchmarks"][bench]
    out = {
        "readAt": time.strftime("%Y-%m-%d"),
        "indexVersion": version_of(html),
        "leaderboardConfigurations": len(models),
        "modelPagesRead": len(wanted),
        "modelPagesWithoutRecord": missing,
        "fieldRenames": field_renames,
        "records": sorted(records.values(), key=lambda r: r["slug"]),
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {args.out}: {len(records)} records, index v{out['indexVersion']}, "
          f"{len(missing)} page(s) without a record", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
