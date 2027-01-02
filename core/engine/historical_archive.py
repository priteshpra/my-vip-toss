"""Multi-Year Historical Toss Archive & Unified Loader (2024–2026+).

Combines:
1. Live & recent verified tosses from data/toss_results_log.json (highest priority)
2. Multi-year Cricsheet archive from data/historical_toss_archive.json (2024–2026)
3. Clean non-synthetic records from local toss_analytics.db (when available)

Strictly filters out synthetic test fixtures (team_*), unresolved outcomes (Pending/Skipped/Neutral),
self-matches (team_a == team_b), and exhibition/Sixes formats, while deduplicating across sources.
"""

import io
import json
import os
import re
import sqlite3
import urllib.request
import zipfile
from typing import Any, Dict, List, Optional, Tuple

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data")
ROOT_DIR = os.path.dirname(DATA_DIR)
LOG_FILE = os.path.join(DATA_DIR, "toss_results_log.json")
ARCHIVE_FILE = os.path.join(DATA_DIR, "historical_toss_archive.json")
DB_FILE = os.path.join(ROOT_DIR, "toss_analytics.db")

CRICSHEET_ARCHIVE_URLS: Dict[str, str] = {
    "ipl": "https://cricsheet.org/downloads/ipl_json.zip",
    "wpl": "https://cricsheet.org/downloads/wpl_json.zip",
    "bbl": "https://cricsheet.org/downloads/bbl_json.zip",
    "wbbl": "https://cricsheet.org/downloads/wbbl_json.zip",
    "psl": "https://cricsheet.org/downloads/psl_json.zip",
    "cpl": "https://cricsheet.org/downloads/cpl_json.zip",
    "sat": "https://cricsheet.org/downloads/sat_json.zip",
    "bpl": "https://cricsheet.org/downloads/bpl_json.zip",
    "lpl": "https://cricsheet.org/downloads/lpl_json.zip",
    "ssm": "https://cricsheet.org/downloads/ssm_json.zip",
    "hnd": "https://cricsheet.org/downloads/hnd_json.zip",
    "mlc": "https://cricsheet.org/downloads/mlc_json.zip",
    "ntb": "https://cricsheet.org/downloads/ntb_json.zip",
    "csa": "https://cricsheet.org/downloads/csa_json.zip",
    "t20s": "https://cricsheet.org/downloads/t20s_json.zip",
    "odis": "https://cricsheet.org/downloads/odis_json.zip",
    "ilt": "https://cricsheet.org/downloads/ilt_json.zip",
    "sma": "https://cricsheet.org/downloads/sma_json.zip",
}

_UNRESOLVED_TOKENS = ("pending", "skipped", "neutral", "none", "tbd", "null", "undefined", "unverified")
_EXHIBITION_TOKENS = ("sixes", "6s", "exhibition", "charity")
_MERGED_CACHE: Dict[str, Any] = {"key": None, "data": []}
_BACKTEST_CACHE: Dict[str, Any] = {"key": None, "data": None}
_IMPACT_CACHE: Dict[str, Any] = {"key": None, "index": None}
_VENUE_IMPACT_CACHE: Dict[str, Any] = {"key": None, "index": None}


def _norm_pair_token(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower()).strip()


def _is_unresolved_winner(val: Any) -> bool:
    s = str(val or "").strip().lower()
    if not s or s in ("-", "na", "n/a"):
        return True
    return any(tok in s for tok in _UNRESOLVED_TOKENS)


def _is_valid_historical_record(rec: Dict[str, Any]) -> bool:
    """Validate that a record represents a real, resolved cricket match (no test/dummy/exhibition pollution)."""
    ta = str(rec.get("team_a") or "").strip()
    tb = str(rec.get("team_b") or "").strip()
    winner = str(rec.get("actual_winner") or "").strip()
    tour = str(rec.get("tournament") or "").strip().lower()

    if not ta or not tb or _is_unresolved_winner(winner):
        return False
    if ta.lower().startswith("team_") or tb.lower().startswith("team_"):
        return False
    if _norm_pair_token(ta) == _norm_pair_token(tb):
        return False
    if any(tok in tour for tok in _EXHIBITION_TOKENS):
        return False
    if any(tok in ta.lower() or tok in tb.lower() for tok in ("sixes", " 6s")):
        return False
    try:
        from core.engine.pattern_engine import _parse_team_cached, is_women_context
        if is_women_context(ta) != is_women_context(tb):
            return False
        _, _, _, _, u19_a, u23_a, _ = _parse_team_cached(ta)
        _, _, _, _, u19_b, u23_b, _ = _parse_team_cached(tb)
        if u19_a != u19_b or u23_a != u23_b:
            return False
    except Exception:
        pass
    return True


def _record_dedup_key(rec: Dict[str, Any]) -> Tuple[str, Tuple[str, str]]:
    d = str(rec.get("match_date") or "")[:10].strip()
    na = _norm_pair_token(str(rec.get("team_a") or ""))
    nb = _norm_pair_token(str(rec.get("team_b") or ""))
    pair = (na, nb) if na <= nb else (nb, na)
    return (d, pair)


def _parse_sort_key(rec: Dict[str, Any]) -> str:
    d = str(rec.get("match_date") or "1970-01-01")[:10]
    t = str(rec.get("toss_time_ist") or "").replace(" IST", "").strip()
    if t and ":" in t:
        try:
            from datetime import datetime
            dt = datetime.strptime(f"{d} {t}", "%Y-%m-%d %I:%M %p")
            return dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
    return f"{d} 00:00"


def _load_json_list(path: str) -> List[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _load_clean_db_records(db_path: str) -> List[Dict[str, Any]]:
    if not db_path or not os.path.exists(db_path):
        return []
    out: List[Dict[str, Any]] = []
    try:
        conn = sqlite3.connect(db_path, timeout=3.0)
        try:
            rows = conn.execute(
                "SELECT id, match_date, tournament_name, team_a_name, team_b_name, toss_winner_name, toss_decision, match_format "
                "FROM historical_match_statistics"
            ).fetchall()
        finally:
            conn.close()
        for r_id, m_date, tour, ta, tb, winner, dec, fmt in rows:
            rec = {
                "match_id": str(r_id or ""),
                "match_date": str(m_date or "")[:10],
                "tournament": str(tour or ""),
                "team_a": str(ta or ""),
                "team_b": str(tb or ""),
                "actual_winner": str(winner or ""),
                "toss_decision": str(dec or "Bowl"),
                "match_format": str(fmt or "T20"),
                "source": "historical_db",
            }
            if _is_valid_historical_record(rec):
                out.append(rec)
    except Exception:
        return []
    return out


def load_merged_toss_records(
    log_file: Optional[str] = None,
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Load deduplicated resolved toss records (newest first) across live log, 2024-2026 archive, and DB."""
    use_default_cache = (log_file is None and archive_file is None and db_file is None)
    lf = log_file if log_file is not None else LOG_FILE
    af = archive_file if archive_file is not None else ARCHIVE_FILE
    df = db_file if db_file is not None else DB_FILE

    if use_default_cache:
        cache_key = tuple(
            os.path.getmtime(p) if (p and os.path.exists(p)) else 0
            for p in (lf, af, df)
        )
        if _MERGED_CACHE["key"] == cache_key and _MERGED_CACHE["data"]:
            return list(_MERGED_CACHE["data"])

    def _time_mins(rec: Dict[str, Any]) -> Optional[int]:
        t = str(rec.get("toss_time_ist") or "").replace("IST", "").strip()
        if not t:
            return None
        from datetime import datetime
        for fmt in ("%I:%M %p", "%H:%M"):
            try:
                dt = datetime.strptime(t, fmt)
                return dt.hour * 60 + dt.minute
            except Exception:
                continue
        return None

    merged: List[Dict[str, Any]] = []
    seen_keys = set()
    seen_times_by_key: Dict[Any, List[int]] = {}
    log_recs = _load_json_list(lf)
    log_base_ids = {
        str(r.get("match_id") or "").strip()
        for r in log_recs
        if isinstance(r, dict) and r.get("match_id")
    }

    def _add_records(recs: List[Dict[str, Any]], check_tosslog_shadow: bool = False) -> None:
        for r in recs:
            if not isinstance(r, dict) or not _is_valid_historical_record(r):
                continue
            if check_tosslog_shadow:
                mid = str(r.get("match_id") or "").strip()
                if mid.startswith("tosslog_") and mid[8:] in log_base_ids:
                    continue
            key = _record_dedup_key(r)
            rm = _time_mins(r)
            if key in seen_keys:
                prev_mins = seen_times_by_key.get(key, [])
                # Allow same-day double-headers in live log when toss times are >=90m apart
                if not check_tosslog_shadow and rm is not None and prev_mins and all(abs(rm - pm) >= 90 for pm in prev_mins):
                    seen_times_by_key[key].append(rm)
                    merged.append(r)
                continue
            seen_keys.add(key)
            if rm is not None:
                seen_times_by_key.setdefault(key, []).append(rm)
            merged.append(r)

    # Priority 1: Live/recent verified log
    _add_records(log_recs)
    # Priority 2: Multi-year Cricsheet archive (2024-2026+)
    _add_records(_load_json_list(af), check_tosslog_shadow=True)
    # Priority 3: Local SQLite historical_match_statistics (excluding synthetic/corrupt rows)
    _add_records(_load_clean_db_records(df), check_tosslog_shadow=True)

    merged.sort(key=_parse_sort_key, reverse=True)

    if use_default_cache:
        _MERGED_CACHE["key"] = cache_key
        _MERGED_CACHE["data"] = list(merged)

    return merged


def seed_archive_from_local_sources(
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> int:
    """Export any clean non-synthetic historical records from local DB/cache into historical_toss_archive.json."""
    af = archive_file or ARCHIVE_FILE
    df = db_file or DB_FILE

    existing = _load_json_list(af)
    merged_map: Dict[Tuple[str, Tuple[str, str]], Dict[str, Any]] = {}
    for rec in existing:
        if isinstance(rec, dict) and _is_valid_historical_record(rec):
            merged_map[_record_dedup_key(rec)] = rec

    for rec in _load_clean_db_records(df):
        k = _record_dedup_key(rec)
        if k not in merged_map:
            merged_map[k] = rec

    # Also read any locally cached Cricsheet JSON bundles
    cache_root = os.path.join(DATA_DIR, "cricsheet_cache")
    if os.path.exists(cache_root):
        for root, _, files in os.walk(cache_root):
            for fname in files:
                if not fname.endswith(".json") or fname == "README.txt":
                    continue
                fpath = os.path.join(root, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    parsed = _parse_cricsheet_json(raw, os.path.splitext(fname)[0])
                    if parsed and _is_valid_historical_record(parsed):
                        k = _record_dedup_key(parsed)
                        if k not in merged_map:
                            merged_map[k] = parsed
                except Exception:
                    continue

    out = sorted(merged_map.values(), key=_parse_sort_key, reverse=True)
    os.makedirs(os.path.dirname(af), exist_ok=True)
    with open(af, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    _MERGED_CACHE["key"] = None
    return len(out)


def _parse_cricsheet_json(raw: Dict[str, Any], match_id: str, min_date: str = "2021-01-01") -> Optional[Dict[str, Any]]:
    info = raw.get("info") if isinstance(raw, dict) else None
    if not info:
        return None
    teams = info.get("teams") or []
    if len(teams) < 2:
        return None
    dates = info.get("dates") or []
    d_str = str(dates[0])[:10] if dates else ""
    if not d_str or d_str < min_date:
        return None
    toss = info.get("toss") or {}
    winner = str(toss.get("winner") or "").strip()
    if not winner:
        return None
    event = info.get("event") or {}
    tour = event.get("name") if isinstance(event, dict) else str(event or "")
    gender = str(info.get("gender") or "").lower()
    outcome = info.get("outcome") or {}
    match_winner = str(outcome.get("winner") or "").strip()
    venue = str(info.get("venue") or info.get("city") or "").strip()
    ta = str(teams[0]).strip()
    tb = str(teams[1]).strip()
    if gender == "female":
        if "women" not in ta.lower():
            ta = f"{ta} Women"
        if "women" not in tb.lower():
            tb = f"{tb} Women"
        if "women" not in winner.lower():
            winner = f"{winner} Women"
        if match_winner and "women" not in match_winner.lower():
            match_winner = f"{match_winner} Women"

    rec = {
        "match_id": f"cricsheet_{match_id}",
        "match_date": d_str,
        "tournament": str(tour or info.get("match_type") or "Cricket"),
        "team_a": ta,
        "team_b": tb,
        "actual_winner": winner,
        "toss_decision": str(toss.get("decision") or "bat").capitalize(),
        "match_format": str(info.get("match_type") or "T20").upper(),
        "source": "CRICSHEET",
    }
    if match_winner:
        rec["match_winner"] = match_winner
    if venue:
        rec["venue"] = venue
    return rec


def sync_historical_archive_from_cricsheet(
    min_date: str = "2021-01-01",
    leagues: Optional[List[str]] = None,
    archive_file: Optional[str] = None,
) -> Dict[str, Any]:
    """Download public Cricsheet bundles in parallel and merge 2021-2026+ toss & match-impact outcomes."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    af = archive_file or ARCHIVE_FILE
    target_keys = leagues or list(CRICSHEET_ARCHIVE_URLS.keys())

    existing = _load_json_list(af)
    merged_map: Dict[Tuple[str, Tuple[str, str]], Dict[str, Any]] = {}
    for rec in existing:
        if isinstance(rec, dict) and _is_valid_historical_record(rec):
            merged_map[_record_dedup_key(rec)] = rec

    initial_count = len(merged_map)
    synced_leagues = 0

    def _fetch_bundle(lk: str):
        url = CRICSHEET_ARCHIVE_URLS.get(lk)
        if not url:
            return None
        parsed_list = []
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = resp.read()
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                for name in zf.namelist():
                    if not name.endswith(".json"):
                        continue
                    try:
                        raw = json.loads(zf.read(name).decode("utf-8"))
                        parsed = _parse_cricsheet_json(raw, os.path.splitext(os.path.basename(name))[0], min_date=min_date)
                        if parsed and _is_valid_historical_record(parsed):
                            parsed_list.append(parsed)
                    except Exception:
                        continue
            return parsed_list
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_fetch_bundle, lk) for lk in target_keys]
        for fut in as_completed(futs):
            res_list = fut.result()
            if res_list is None:
                continue
            synced_leagues += 1
            for parsed in res_list:
                k = _record_dedup_key(parsed)
                if k not in merged_map:
                    merged_map[k] = parsed
                else:
                    cur = merged_map[k]
                    if parsed.get("match_winner") and not cur.get("match_winner"):
                        cur["match_winner"] = parsed["match_winner"]
                    if parsed.get("venue") and not cur.get("venue"):
                        cur["venue"] = parsed["venue"]

    out = sorted(merged_map.values(), key=_parse_sort_key, reverse=True)
    os.makedirs(os.path.dirname(af), exist_ok=True)
    with open(af, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    _MERGED_CACHE["key"] = None
    _BACKTEST_CACHE["key"] = None
    _IMPACT_CACHE["key"] = None
    _VENUE_IMPACT_CACHE["key"] = None

    return {
        "total_records": len(out),
        "added_records": max(0, len(out) - initial_count),
        "synced_leagues": synced_leagues,
    }


def run_empirical_rule_backtest(
    log_file: Optional[str] = None,
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> Dict[str, Any]:
    """Chronologically backtest each pattern rule across all merged real matches (zero lookahead)."""
    from collections import defaultdict
    from core.engine.pattern_engine import match_teams
    from core.engine.captain_law13 import _HOME_GROUND_TOKENS

    use_default = (log_file is None and archive_file is None and db_file is None)
    if use_default:
        bt_key = tuple(
            os.path.getmtime(p) if (p and os.path.exists(p)) else 0
            for p in (LOG_FILE, ARCHIVE_FILE, DB_FILE)
        )
        if _BACKTEST_CACHE["key"] == bt_key and _BACKTEST_CACHE["data"] is not None:
            return _BACKTEST_CACHE["data"]

    recs = list(reversed(load_merged_toss_records(log_file=log_file, archive_file=archive_file, db_file=db_file)))
    stats = defaultdict(lambda: [0, 0])
    team_hist: Dict[str, List[int]] = defaultdict(list)
    h2h_hist: Dict[Tuple[str, str], List[str]] = defaultdict(list)

    def _streak(h: List[int]) -> int:
        if len(h) < 3:
            return 0
        last = h[-1]
        c = 0
        for x in reversed(h):
            if x == last:
                c += 1
            else:
                break
        return c if last == 1 else -c

    def _is_home_ven(tm: str, ven_l: str) -> bool:
        if not ven_l:
            return False
        tl = tm.lower()
        for base, cities in _HOME_GROUND_TOKENS.items():
            if base in tl and any(c in ven_l for c in cities):
                return True
        return False

    evaluated = 0
    for r in recs:
        ta = str(r.get("team_a") or "").strip()
        tb = str(r.get("team_b") or "").strip()
        w = str(r.get("actual_winner") or "").strip()
        ven_l = str(r.get("venue") or "").strip().lower()
        if not (match_teams(ta, w) or match_teams(tb, w)):
            continue
        evaluated += 1
        w_is_a = match_teams(ta, w)
        ka, kb = _norm_pair_token(ta), _norm_pair_token(tb)
        ha, hb = team_hist[ka], team_hist[kb]
        pk = (ka, kb) if ka <= kb else (kb, ka)
        hh = [1 if x == ka else 0 for x in h2h_hist[pk]]
        sa, sb = _streak(ha), _streak(hb)

        if len(hh) >= 2 and hh[-1] == hh[-2]:
            pred_a = (hh[-1] == 1)
            stats["H2H_DOMINANCE"][0 if (pred_a == w_is_a) else 1] += 1
        elif len(hh) >= 3 and hh[-1] != hh[-2] and hh[-2] != hh[-3]:
            pred_a = (hh[-1] == 0)
            stats["ZIG_ZAG_ALTERNATION"][0 if (pred_a == w_is_a) else 1] += 1
        elif len(ha) >= 3 and len(hb) >= 3:
            if sa <= -3 and sb > -3:
                stats["STREAK_EXHAUSTION (3L)"][0 if w_is_a else 1] += 1
            elif sb <= -3 and sa > -3:
                stats["STREAK_EXHAUSTION (3L)"][0 if not w_is_a else 1] += 1
            elif sa >= 4 and sb >= -1:
                stats["WIN_STREAK_SNAP (4W+)"][0 if not w_is_a else 1] += 1
            elif sb >= 4 and sa >= -1:
                stats["WIN_STREAK_SNAP (4W+)"][0 if w_is_a else 1] += 1
            elif 2 <= sa <= 3 and -2 <= sb <= 0:
                stats["WINNING_MOMENTUM (2-3W)"][0 if w_is_a else 1] += 1
            elif 2 <= sb <= 3 and -2 <= sa <= 0:
                stats["WINNING_MOMENTUM (2-3W)"][0 if not w_is_a else 1] += 1

        # Fresh v9 proven empirical signals & convergence tracking
        v9_sa = v9_sb = 0.0
        if len(ha) >= 4 and len(hb) >= 4:
            if sa <= -5 and sb > -4:
                v9_sa += 1.0
                stats["V9_EXTREME_5+ (5L/5W)"][0 if w_is_a else 1] += 1
            elif sb <= -5 and sa > -4:
                v9_sb += 1.0
                stats["V9_EXTREME_5+ (5L/5W)"][0 if not w_is_a else 1] += 1
            elif sa >= 5 and sb < 4:
                v9_sb += 1.0
                stats["V9_EXTREME_5+ (5L/5W)"][0 if not w_is_a else 1] += 1
            elif sb >= 5 and sa < 4:
                v9_sa += 1.0
                stats["V9_EXTREME_5+ (5L/5W)"][0 if w_is_a else 1] += 1
            elif sa == -4 and sb > -3:
                v9_sa += 0.6
            elif sb == -4 and sa > -3:
                v9_sb += 0.6
            elif sa == 4 and sb >= -1:
                v9_sb += 0.6
            elif sb == 4 and sa >= -1:
                v9_sa += 0.6

        if ven_l:
            ha_h, hb_h = _is_home_ven(ta, ven_l), _is_home_ven(tb, ven_l)
            if ha_h and not hb_h:
                v9_sb += 0.8
                stats["V9_MCC_LAW13_AWAY_CALLER"][0 if not w_is_a else 1] += 1
            elif hb_h and not ha_h:
                v9_sa += 0.8
                stats["V9_MCC_LAW13_AWAY_CALLER"][0 if w_is_a else 1] += 1

        if len(hh) >= 5:
            ca = sum(hh)
            if ca / float(len(hh)) >= 0.70 and ca > (len(hh) - ca):
                v9_sa += 0.8
                stats["V9_DEEP_H2H (5+ @ 70%)"][0 if w_is_a else 1] += 1
            elif (len(hh) - ca) / float(len(hh)) >= 0.70:
                v9_sb += 0.8
                stats["V9_DEEP_H2H (5+ @ 70%)"][0 if not w_is_a else 1] += 1

        v9_diff = round(abs(v9_sa - v9_sb), 2)
        if v9_diff >= 1.4:
            stats["V9_CONVERGENCE_1.4+ (2+ SIGNALS)"][0 if ((v9_sa > v9_sb) == w_is_a) else 1] += 1

        team_hist[ka].append(1 if w_is_a else 0)
        team_hist[kb].append(0 if w_is_a else 1)
        h2h_hist[pk].append(ka if w_is_a else kb)

    rows = []
    for rule_name, (wins, losses) in sorted(stats.items()):
        tot = wins + losses
        pct = round((wins / tot) * 100.0, 1) if tot > 0 else 0.0
        rows.append({
            "Rule": rule_name,
            "Wins": wins,
            "Losses": losses,
            "Total": tot,
            "Win %": pct,
        })
    res = {"matches_evaluated": evaluated, "rules": rows}
    if use_default:
        _BACKTEST_CACHE["key"] = bt_key
        _BACKTEST_CACHE["data"] = res
    return res


def _canonical_impact_tournament_key(tour: str, is_women: bool) -> Tuple[str, bool, str]:
    """Normalize tournament strings into stable Men/Women-isolated impact buckets."""
    t_raw = (tour or "").strip()
    t_low = re.sub(r"\b20\d{2}(?:-\d{2,4})?\b", "", t_raw.lower()).strip(" ,-")
    alias_labels = (
        (("ipl", "indian premier league"), "Indian Premier League"),
        (("wbbl", "women's big bash", "womens big bash"), "Women's Big Bash League"),
        (("bbl", "big bash league"), "Big Bash League"),
        (("ilt20", "international league t20"), "International League T20"),
        (("wpl", "women's premier league", "womens premier league"), "Women's Premier League"),
        (("psl", "pakistan super league"), "Pakistan Super League"),
        (("cpl", "caribbean premier league"), "Caribbean Premier League"),
        (("bpl", "bangladesh premier league"), "Bangladesh Premier League"),
        (("lpl", "lanka premier league"), "Lanka Premier League"),
        (("sa20", "betway sa20"), "SA20"),
        (("oman d20",), "Oman D20 League"),
        (("emirates d20",), "Emirates D20 League"),
        (("csa pro20", "csa pro t20", "csa t20"), "CSA T20 Challenge"),
        (("syed mushtaq ali",), "Syed Mushtaq Ali Trophy"),
    )
    for toks, label in alias_labels:
        if any(tok in t_low for tok in toks):
            bucket_label = f"{label} Women" if (is_women and "women" not in label.lower()) else label
            return (bucket_label.lower(), is_women, bucket_label)
    if not t_raw:
        t_raw = "General Cricket"
    clean_lbl = re.sub(r"\s+20\d{2}(?:-\d{2,4})?$", "", t_raw).strip() or t_raw
    if is_women and "women" not in clean_lbl.lower():
        clean_lbl = f"{clean_lbl} Women"
    return (clean_lbl.lower(), is_women, clean_lbl)


def _get_impact_index(
    log_file: Optional[str] = None,
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> Dict[Tuple[str, bool], Dict[str, Any]]:
    from core.engine.pattern_engine import is_women_context, match_teams

    use_default = (log_file is None and archive_file is None and db_file is None)
    if use_default:
        ik = tuple(
            os.path.getmtime(p) if (p and os.path.exists(p)) else 0
            for p in (LOG_FILE, ARCHIVE_FILE, DB_FILE)
        )
        if _IMPACT_CACHE["key"] == ik and _IMPACT_CACHE["index"] is not None:
            return _IMPACT_CACHE["index"]

    recs = load_merged_toss_records(log_file=log_file, archive_file=archive_file, db_file=db_file)
    buckets: Dict[Tuple[str, bool], Dict[str, Any]] = {}
    for r in recs:
        tour = str(r.get("tournament") or "").strip()
        ta = str(r.get("team_a") or "").strip()
        tb = str(r.get("team_b") or "").strip()
        tw = str(r.get("actual_winner") or "").strip()
        if not tour or not ta or not tb or not tw:
            continue
        is_w = is_women_context(ta, tb, tour)
        ck, _, label = _canonical_impact_tournament_key(tour, is_w)
        bkey = (ck, is_w)
        if bkey not in buckets:
            buckets[bkey] = {
                "label": label,
                "field_cnt": 0,
                "bat_cnt": 0,
                "outcome_cnt": 0,
                "toss_match_win_cnt": 0,
                "chase_win_cnt": 0,
            }
        entry = buckets[bkey]
        dec = str(r.get("toss_decision") or "").strip().lower()
        if dec in ("field", "bowl", "bowling"):
            entry["field_cnt"] += 1
            chose_field = True
        elif dec in ("bat", "batting"):
            entry["bat_cnt"] += 1
            chose_field = False
        else:
            chose_field = None

        mw = str(r.get("match_winner") or "").strip()
        if mw and chose_field is not None and (match_teams(ta, mw) or match_teams(tb, mw)):
            entry["outcome_cnt"] += 1
            toss_won_match = match_teams(tw, mw)
            if toss_won_match:
                entry["toss_match_win_cnt"] += 1
            chasing_won = toss_won_match if chose_field else (not toss_won_match)
            if chasing_won:
                entry["chase_win_cnt"] += 1

    if use_default:
        _IMPACT_CACHE["key"] = ik
        _IMPACT_CACHE["index"] = buckets
    return buckets


def compute_tournament_toss_impact(
    tournament: str = "",
    team_a: str = "",
    team_b: str = "",
    log_file: Optional[str] = None,
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> Dict[str, Any]:
    """Return tournament-level Toss Decision (Field vs Bat) & Match-Winner Impact analytics."""
    from core.engine.pattern_engine import is_women_context

    empty = {
        "sample": 0,
        "field_pct": 50.0,
        "bat_pct": 50.0,
        "outcome_sample": 0,
        "toss_match_win_pct": None,
        "chase_win_pct": None,
        "bat_first_win_pct": None,
        "summary_badge": "",
    }
    if not (tournament or "").strip():
        return empty

    is_w = is_women_context(team_a, team_b, tournament)
    ck, _, _ = _canonical_impact_tournament_key(tournament, is_w)
    buckets = _get_impact_index(log_file=log_file, archive_file=archive_file, db_file=db_file)
    entry = buckets.get((ck, is_w))
    if not entry:
        for (bk_name, bk_w), val in buckets.items():
            if bk_w == is_w and (ck in bk_name or bk_name in ck) and (val["field_cnt"] + val["bat_cnt"]) >= 5:
                entry = val
                break
    if not entry:
        return empty

    tot = entry["field_cnt"] + entry["bat_cnt"]
    if tot < 5:
        return empty

    field_pct = round(100.0 * entry["field_cnt"] / tot, 1)
    bat_pct = round(100.0 - field_pct, 1)
    oc = entry["outcome_cnt"]
    toss_match_pct = round(100.0 * entry["toss_match_win_cnt"] / oc, 1) if oc >= 10 else None
    chase_pct = round(100.0 * entry["chase_win_cnt"] / oc, 1) if oc >= 10 else None
    bat_first_pct = round(100.0 - chase_pct, 1) if chase_pct is not None else None

    if field_pct >= 60.0:
        pref_txt = f"Bowl/Chase First {field_pct:.0f}% ({tot} matches)"
    elif bat_pct >= 60.0:
        pref_txt = f"Bat First {bat_pct:.0f}% ({tot} matches)"
    else:
        pref_txt = f"Balanced {field_pct:.0f}% Field / {bat_pct:.0f}% Bat ({tot} matches)"

    if chase_pct is not None and toss_match_pct is not None:
        summary_badge = f"{pref_txt} · Chase Win {chase_pct:.0f}% · Toss->Match {toss_match_pct:.0f}%"
    else:
        summary_badge = pref_txt

    return {
        "sample": tot,
        "field_pct": field_pct,
        "bat_pct": bat_pct,
        "outcome_sample": oc,
        "toss_match_win_pct": toss_match_pct,
        "chase_win_pct": chase_pct,
        "bat_first_win_pct": bat_first_pct,
        "summary_badge": summary_badge,
    }


def get_tournament_toss_impact_matrix(
    min_matches: int = 12,
    top_n: int = 25,
    log_file: Optional[str] = None,
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return Tab-2 table rows summarizing Toss-Impact bias across major tournaments."""
    buckets = _get_impact_index(log_file=log_file, archive_file=archive_file, db_file=db_file)
    rows = []
    for entry in buckets.values():
        tot = entry["field_cnt"] + entry["bat_cnt"]
        if tot < min_matches:
            continue
        field_pct = round(100.0 * entry["field_cnt"] / tot, 1)
        bat_pct = round(100.0 - field_pct, 1)
        oc = entry["outcome_cnt"]
        toss_win_str = f"{round(100.0 * entry['toss_match_win_cnt'] / oc, 1):.1f}% ({oc})" if oc >= 10 else "Sync 5Y Cricsheet"
        chase_win_str = f"{round(100.0 * entry['chase_win_cnt'] / oc, 1):.1f}%" if oc >= 10 else "—"
        rows.append({
            "Tournament": entry["label"],
            "Matches": tot,
            "Field First %": field_pct,
            "Bat First %": bat_pct,
            "Toss -> Match Win %": toss_win_str,
            "Chase Win %": chase_win_str,
        })
    rows.sort(key=lambda r: r["Matches"], reverse=True)
    return rows[:top_n]


def _normalize_venue_name(venue: str) -> str:
    """Normalize stadium/city strings into a compact venue lookup key."""
    v = (venue or "").strip().lower()
    if not v or v in ("international ground", "international stadium", "cricket ground", "tbd"):
        return ""
    v = v.split(",")[0].strip()
    v = re.sub(r"[^a-z0-9\s]", " ", v)
    v = re.sub(r"\s+", " ", v).strip()
    return v


def _get_venue_impact_index(
    log_file: Optional[str] = None,
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> Dict[Tuple[str, bool], Dict[str, Any]]:
    from core.engine.pattern_engine import is_women_context, match_teams

    use_default = (log_file is None and archive_file is None and db_file is None)
    if use_default:
        vk = tuple(
            os.path.getmtime(p) if (p and os.path.exists(p)) else 0
            for p in (LOG_FILE, ARCHIVE_FILE, DB_FILE)
        )
        if _VENUE_IMPACT_CACHE["key"] == vk and _VENUE_IMPACT_CACHE["index"] is not None:
            return _VENUE_IMPACT_CACHE["index"]

    recs = load_merged_toss_records(log_file=log_file, archive_file=archive_file, db_file=db_file)
    buckets: Dict[Tuple[str, bool], Dict[str, Any]] = {}
    for r in recs:
        ven_raw = str(r.get("venue") or "").strip()
        ven_key = _normalize_venue_name(ven_raw)
        if not ven_key:
            continue
        ta = str(r.get("team_a") or "").strip()
        tb = str(r.get("team_b") or "").strip()
        tw = str(r.get("actual_winner") or "").strip()
        tour = str(r.get("tournament") or "").strip()
        if not ta or not tb or not tw:
            continue
        is_w = is_women_context(ta, tb, tour)
        bkey = (ven_key, is_w)
        if bkey not in buckets:
            buckets[bkey] = {
                "label": ven_raw.split(",")[0].strip(),
                "field_cnt": 0,
                "bat_cnt": 0,
                "outcome_cnt": 0,
                "toss_match_win_cnt": 0,
                "chase_win_cnt": 0,
            }
        entry = buckets[bkey]
        dec = str(r.get("toss_decision") or "").strip().lower()
        if dec in ("field", "bowl", "bowling"):
            entry["field_cnt"] += 1
            chose_field = True
        elif dec in ("bat", "batting"):
            entry["bat_cnt"] += 1
            chose_field = False
        else:
            chose_field = None

        mw = str(r.get("match_winner") or "").strip()
        if mw and chose_field is not None and (match_teams(ta, mw) or match_teams(tb, mw)):
            entry["outcome_cnt"] += 1
            toss_won_match = match_teams(tw, mw)
            if toss_won_match:
                entry["toss_match_win_cnt"] += 1
            chasing_won = toss_won_match if chose_field else (not toss_won_match)
            if chasing_won:
                entry["chase_win_cnt"] += 1

    if use_default:
        _VENUE_IMPACT_CACHE["key"] = vk
        _VENUE_IMPACT_CACHE["index"] = buckets
    return buckets


def get_venue_toss_impact_matrix(
    min_matches: int = 15,
    top_n: int = 25,
    log_file: Optional[str] = None,
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return Tab-2 table rows summarizing 5-year Toss-Impact & Chase Win% by Venue."""
    buckets = _get_venue_impact_index(log_file=log_file, archive_file=archive_file, db_file=db_file)
    rows = []
    for (vkey, is_w), entry in buckets.items():
        tot = entry["field_cnt"] + entry["bat_cnt"]
        oc = entry["outcome_cnt"]
        if tot < min_matches or oc < 10:
            continue
        field_pct = round(100.0 * entry["field_cnt"] / tot, 1)
        chase_pct = round(100.0 * entry["chase_win_cnt"] / oc, 1)
        defend_pct = round(100.0 - chase_pct, 1)
        bias_lbl = "🔥 Chase Edge" if chase_pct >= 58.0 else ("🔥 Defend Edge" if defend_pct >= 58.0 else "⚖️ Balanced")
        rows.append({
            "Venue": f"{entry['label']} ({'W' if is_w else 'M'})",
            "Matches": oc,
            "Field First %": field_pct,
            "Chase Win %": chase_pct,
            "Defend Win %": defend_pct,
            "Post-Toss Bias": bias_lbl,
        })
    rows.sort(key=lambda r: r["Matches"], reverse=True)
    return rows[:top_n]


def compute_post_toss_match_edge(
    tournament: str = "",
    team_a: str = "",
    team_b: str = "",
    venue: str = "",
    toss_winner: str = "",
    toss_decision: str = "",
    log_file: Optional[str] = None,
    archive_file: Optional[str] = None,
    db_file: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute Option B empirical 5-year Post-Toss Match Edge (Chase vs Defend) from Venue + Tournament data."""
    from core.engine.pattern_engine import is_women_context, match_teams

    tour_imp = compute_tournament_toss_impact(
        tournament=tournament,
        team_a=team_a,
        team_b=team_b,
        log_file=log_file,
        archive_file=archive_file,
        db_file=db_file,
    )

    is_w = is_women_context(team_a, team_b, tournament)
    v_key = _normalize_venue_name(venue)
    v_entry = None
    if v_key:
        v_idx = _get_venue_impact_index(log_file=log_file, archive_file=archive_file, db_file=db_file)
        v_entry = v_idx.get((v_key, is_w))
        if not v_entry:
            for (cand_k, cand_w), val in v_idx.items():
                if cand_w == is_w and (v_key in cand_k or cand_k in v_key) and val["outcome_cnt"] >= 8:
                    v_entry = val
                    break

    v_oc = v_entry["outcome_cnt"] if v_entry else 0
    v_chase = round(100.0 * v_entry["chase_win_cnt"] / v_oc, 1) if v_oc >= 8 else None
    t_oc = int(tour_imp.get("outcome_sample") or 0)
    t_chase = tour_imp.get("chase_win_pct")

    # Weighted blend when both Venue (N>=8) and Tournament (N>=10) exist
    if v_chase is not None and t_chase is not None:
        eff_chase = round(0.60 * float(v_chase) + 0.40 * float(t_chase), 1)
        eff_sample = v_oc + t_oc
        basis_lbl = f"{v_entry['label']} ({v_oc}) + League ({t_oc})"
    elif v_chase is not None:
        eff_chase = float(v_chase)
        eff_sample = v_oc
        basis_lbl = f"Venue {v_entry['label']} (N={v_oc})"
    elif t_chase is not None:
        eff_chase = float(t_chase)
        eff_sample = t_oc
        basis_lbl = f"League (N={t_oc})"
    else:
        eff_chase = None
        eff_sample = 0
        basis_lbl = ""

    eff_defend = round(100.0 - eff_chase, 1) if eff_chase is not None else None
    preferred_side = "NEUTRAL"
    edge_pct = None
    edge_tier = "⚖️ BALANCED"

    if eff_chase is not None and eff_defend is not None:
        if eff_chase >= 56.0:
            preferred_side = "CHASE"
            edge_pct = eff_chase
            edge_tier = "🔥 STRONG CHASE EDGE" if (eff_chase >= 61.0 and eff_sample >= 15) else "⚡ CHASE EDGE"
        elif eff_defend >= 56.0:
            preferred_side = "DEFEND"
            edge_pct = eff_defend
            edge_tier = "🔥 STRONG DEFEND EDGE" if (eff_defend >= 61.0 and eff_sample >= 15) else "⚡ DEFEND EDGE"
        else:
            edge_pct = max(eff_chase, eff_defend)

    post_toss_team = None
    post_toss_role = ""
    tw_clean = (toss_winner or "").strip()
    dec_clean = (toss_decision or "").strip().lower()
    if tw_clean and "pending" not in tw_clean.lower() and team_a and team_b:
        tw_is_a = match_teams(team_a, tw_clean)
        tw_is_b = (not tw_is_a) and match_teams(team_b, tw_clean)
        if tw_is_a or tw_is_b:
            win_team = team_a if tw_is_a else team_b
            lose_team = team_b if tw_is_a else team_a
            chose_field = dec_clean in ("field", "bowl", "bowling", "fielded first")
            chasing_team = win_team if chose_field else lose_team
            defending_team = lose_team if chose_field else win_team
            if preferred_side == "CHASE":
                post_toss_team = chasing_team
                post_toss_role = "Chasing Side"
            elif preferred_side == "DEFEND":
                post_toss_team = defending_team
                post_toss_role = "Defending (Bat 1st) Side"

    if preferred_side == "CHASE" and edge_pct is not None:
        compact = f"{'🔥' if edge_pct >= 61 else '⚡'} Chase {edge_pct:.0f}% ({basis_lbl})"
        pre_hint = f"{edge_tier}: Chasing team wins {edge_pct:.1f}% ({basis_lbl}) — Post-Toss Chase side par focus rakhein."
    elif preferred_side == "DEFEND" and edge_pct is not None:
        compact = f"{'🔥' if edge_pct >= 61 else '⚡'} Defend {edge_pct:.0f}% ({basis_lbl})"
        pre_hint = f"{edge_tier}: Bat-1st team wins {edge_pct:.1f}% ({basis_lbl}) — Post-Toss Defending side par focus rakhein."
    elif eff_chase is not None:
        compact = f"⚖️ {eff_chase:.0f}% Chase / {eff_defend:.0f}% Bat1 ({eff_sample})"
        pre_hint = f"Balanced Surface: {eff_chase:.1f}% Chase vs {eff_defend:.1f}% Bat-1st ({basis_lbl})."
    else:
        compact = str(tour_imp.get("summary_badge") or "—")
        pre_hint = str(tour_imp.get("summary_badge") or "")

    post_call = ""
    if post_toss_team and edge_pct is not None:
        post_call = f"{edge_tier}: {post_toss_team.upper()} ({post_toss_role} · {edge_pct:.1f}% 5Y Win Rate · {basis_lbl})"
        compact = f"{'🔥' if edge_pct >= 61 else '⚡'} {post_toss_team} ({post_toss_role.split()[0]} {edge_pct:.0f}%)"

    return {
        "preferred_side": preferred_side,
        "edge_tier": edge_tier,
        "edge_pct": edge_pct,
        "chase_win_pct": eff_chase,
        "defend_win_pct": eff_defend,
        "sample": eff_sample,
        "basis_label": basis_lbl,
        "post_toss_team": post_toss_team,
        "post_toss_role": post_toss_role,
        "pre_toss_hint": pre_hint,
        "post_toss_call": post_call,
        "summary_compact": compact,
        "tournament_impact": tour_imp,
    }

