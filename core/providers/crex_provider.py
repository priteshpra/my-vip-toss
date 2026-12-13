"""
CREX Live Automated Bhav & Win Probability Provider
Fetches live fixtures and real-time market odds from crex.com SSR state.
No external API keys required.
"""

import os
import re
import html
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict, Optional, Any

CACHE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "crex_live_cache.json")
CACHE_TTL_SECONDS = 180  # Cache for 3 minutes so UI filters stay network-free (Sync uses force_refresh=True)

_MEM_CACHE: Dict[str, Any] = {
    "timestamp": 0,
    "fixtures": []
}
_SERIES_SYNC_CACHE: Dict[str, Any] = {"ts": 0.0, "val": 0}
_SKIPPED_SERIES_MIDS: set = set()

def _word_match(w1: str, w2: str) -> bool:
    if w1 == w2:
        return True
    if len(w1) >= 4 and len(w2) >= 4:
        if w1 in w2 or w2 in w1 or w1[:4] == w2[:4]:
            return True
    return False

def _team_match(t_src: str, t_target: str) -> bool:
    """Match two team names using strict category/tier/state isolation via match_teams_fuzzy."""
    if not t_src or not t_target:
        return False
    try:
        from core.providers.toss_load_provider import match_teams_fuzzy
        return bool(match_teams_fuzzy(t_src, t_target))
    except Exception:
        try:
            from core.engine.pattern_engine import match_teams
            return bool(match_teams(t_src, t_target))
        except Exception:
            return False

def is_match_pair(ta: str, tb: str, c1: str, c2: str) -> bool:
    dir_match = _team_match(ta, c1) and _team_match(tb, c2)
    rev_match = _team_match(ta, c2) and _team_match(tb, c1)
    return dir_match or rev_match


MW_LOCK_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "mw_predictions_locked.json")

def load_locked_mw_predictions() -> Dict[str, Any]:
    if os.path.exists(MW_LOCK_FILE):
        try:
            with open(MW_LOCK_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_locked_mw_prediction(t_a: str, t_b: str, data: Dict[str, Any]):
    """
    IMMUTABLE VAULT RULE FOR MATCH WINNER:
    Once a match is locked with an actionable favorite team (SUPER_LOCK or VALUE_PLAY),
    no in-play live scoreboard momentum, wicket fall, boundary cluster, or server restart
    can EVER overwrite or flip the prediction to the opposing team!
    """
    locks = load_locked_mw_predictions()
    clean_a = re.sub(r'[^a-zA-Z0-9]', '', (t_a or "").lower())
    clean_b = re.sub(r'[^a-zA-Z0-9]', '', (t_b or "").lower())
    pkey = f"{min(clean_a, clean_b)}__{max(clean_a, clean_b)}"
    pair_str = f"{(t_a or '').strip().lower()}__vs__{(t_b or '').strip().lower()}"

    existing = locks.get(pkey) or locks.get(pair_str)
    if existing and existing.get("fav_team"):
        # Vault Protection: Prevent flipping party mid-match!
        return existing

    locks[pkey] = data
    locks[pair_str] = data
    try:
        os.makedirs(os.path.dirname(MW_LOCK_FILE), exist_ok=True)
        with open(MW_LOCK_FILE, "w", encoding="utf-8") as f:
            json.dump(locks, f, indent=2, ensure_ascii=False)
    except Exception:
        pass
    return data

def get_locked_mw_prediction(t_a: str, t_b: str) -> Optional[Dict[str, Any]]:
    locks = load_locked_mw_predictions()
    clean_a = re.sub(r'[^a-zA-Z0-9]', '', (t_a or "").lower())
    clean_b = re.sub(r'[^a-zA-Z0-9]', '', (t_b or "").lower())
    pkey = f"{min(clean_a, clean_b)}__{max(clean_a, clean_b)}"
    if pkey in locks:
        return locks[pkey]
    pair_str = f"{(t_a or '').strip().lower()}__vs__{(t_b or '').strip().lower()}"
    if pair_str in locks:
        return locks[pair_str]
    for k, v in locks.items():
        if "__vs__" in k:
            parts = k.split("__vs__")
            if is_match_pair(t_a, t_b, parts[0], parts[1]):
                return v

    # Fallback to mw_results_log.json if already recorded in audit history
    try:
        mw_res_file = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "mw_results_log.json")
        if os.path.exists(mw_res_file):
            with open(mw_res_file, "r", encoding="utf-8") as f:
                mw_results = json.load(f)
            for r in mw_results:
                if is_match_pair(t_a, t_b, r.get("team_a", ""), r.get("team_b", "")):
                    pw = r.get("predicted_winner")
                    if pw and "pending" not in pw.lower():
                        fav = pw
                        v_code = r.get("verdict_code", "VALUE_PLAY")
                        v_badge = r.get("verdict_badge", "🔥 VALUE PLAY")
                        act_txt = f"🟢 PLAY MATCH WINNER: {fav.upper()}"
                        prob = int(r.get("win_prob") or 60)
                        r_desc = "LOW RISK (FAVORED TEAM)" if v_code == "VALUE_PLAY" else "VERY LOW RISK"
                        recovered = {
                            "fav_team": fav,
                            "win_prob": prob,
                            "verdict_code": v_code,
                            "verdict_badge": v_badge,
                            "action_text": act_txt,
                            "risk_desc": r_desc,
                            "original_bhav": r.get("bhav_entry", "")
                        }
                        save_locked_mw_prediction(t_a, t_b, recovered)
                        return recovered
    except Exception:
        pass

    return None


def load_crex_cache_from_disk() -> List[Dict]:
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data.get("fixtures", [])
                elif isinstance(data, list):
                    return data
        except Exception:
            pass
    return []


def save_crex_cache_to_disk(fixtures: List[Dict]) -> None:
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "timestamp": time.time(),
                "fixtures": fixtures
            }, f, indent=2)
    except Exception:
        pass


def fetch_crex_fixtures(force_refresh: bool = False) -> List[Dict]:
    """
    Scrapes live fixtures from crex.com/fixtures/match-list
    Returns list of fixture dicts with live odds & team names.
    """
    global _MEM_CACHE
    now = time.time()

    if not force_refresh and _MEM_CACHE["timestamp"] > 0 and (now - _MEM_CACHE["timestamp"]) < CACHE_TTL_SECONDS:
        return _MEM_CACHE["fixtures"]

    url = "https://crex.com/fixtures/match-list"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })

    def _fallback_cache():
        cached = load_crex_cache_from_disk()
        _MEM_CACHE["fixtures"] = cached or []
        # Negative-cache failed/empty CREX responses for 60s so card loops don't hammer timeouts
        _MEM_CACHE["timestamp"] = now if cached else (now - CACHE_TTL_SECONDS + 60)
        return _MEM_CACHE["fixtures"]

    try:
        resp = urllib.request.urlopen(req, timeout=6)
        content = resp.read().decode("utf-8", errors="ignore")

        m = re.search(r'<script id="app-root-state" type="application/json">(.*?)</script>', content, re.DOTALL)
        if not m:
            return _fallback_cache()

        raw_json = html.unescape(m.group(1).strip().replace("&q;", '"'))
        data = json.loads(raw_json)

        fixtures_keys = [k for k in data.keys() if "getFixture" in k]
        if not fixtures_keys:
            return _fallback_cache()
            
        raw_fixtures = data[fixtures_keys[0]]
        
        mapping_keys = [k for k in data.keys() if "getHomeMapDatadatewise" in k]
        mapping = data[mapping_keys[0]] if mapping_keys else {}
        teams_dict = {t["f_key"]: t for t in mapping.get("t", []) if "f_key" in t}
        series_dict = {s["f_key"]: s for s in mapping.get("s", []) if "f_key" in s}

        fixtures = []
        for f in raw_fixtures:
            t1_obj = teams_dict.get(f.get("t1f"), {})
            t2_obj = teams_dict.get(f.get("t2f"), {})
            s_obj = series_dict.get(f.get("sf"), {})
            
            t1_name = t1_obj.get("n", f.get("team1") or f.get("t1f") or "")
            t2_name = t2_obj.get("n", f.get("team2") or f.get("t2f") or "")
            t1_sn = t1_obj.get("sn", f.get("t1SName") or "")
            t2_sn = t2_obj.get("sn", f.get("t2SName") or "")
            series_name = s_obj.get("n", f.get("seriesShortName") or f.get("n") or "")
            
            # Parse odds string if present
            odds_raw = f.get("odds")
            odds_dict = {}
            if isinstance(odds_raw, str) and odds_raw.startswith("{"):
                try:
                    odds_dict = json.loads(odds_raw)
                except Exception:
                    pass
            
            g_num = f.get("global_num") or {}
            
            rate_b = odds_dict.get("rate")
            rate_l = odds_dict.get("rate2")
            fav_team = g_num.get("fr") or ""
            
            back = None
            lay = None
            
            if rate_b is not None and rate_b > 0:
                back = int(rate_b)
            elif g_num.get("b"):
                b_dec = float(g_num["b"])
                if b_dec >= 1.0:
                    back = int(round((b_dec - 1.0) * 100))
                    
            if rate_l is not None and rate_l > 0:
                lay = int(rate_l)
            elif g_num.get("l"):
                l_dec = float(g_num["l"])
                if l_dec >= 1.0:
                    lay = int(round((l_dec - 1.0) * 100))

            # Calculate implied win prob
            win_prob = 50
            if back and back > 0:
                win_prob = int(round(100.0 / (1.0 + (back / 100.0))))
            elif g_num.get("b") and float(g_num["b"]) > 1.0:
                win_prob = int(round(100.0 / float(g_num["b"])))

            # Convert CREX epoch timestamp to exact IST time and ISO date
            t_ms = f.get("t")
            c_time_str = f.get("startTimeText", "")
            c_date_str = f.get("date", "")
            c_timestamp = 0
            if t_ms:
                try:
                    from datetime import datetime, timezone, timedelta
                    dt_utc = datetime.fromtimestamp(t_ms / 1000.0, tz=timezone.utc)
                    dt_ist = dt_utc + timedelta(hours=5, minutes=30)
                    c_time_str = dt_ist.strftime("%I:%M %p IST")
                    c_date_str = dt_ist.strftime("%Y-%m-%d")
                    c_timestamp = int(t_ms / 1000.0)
                except Exception:
                    pass

            fixtures.append({
                "t1_name": t1_name,
                "t2_name": t2_name,
                "t1_sn": t1_sn,
                "t2_sn": t2_sn,
                "series": series_name,
                "sf": f.get("sf", ""),
                "fav_team": fav_team,
                "back": back,
                "lay": lay,
                "win_prob": win_prob,
                "status_text": f.get("statusText", ""),
                "result": f.get("result", ""),
                "winning_team": f.get("winningTeam", ""),
                "t1_key": f.get("team1fkey") or f.get("t1f", ""),
                "t2_key": f.get("team2fkey") or f.get("t2f", ""),
                "status": f.get("status", 0),
                "timestamp": c_timestamp,
                "date": c_date_str,
                "time": c_time_str
            })

        _MEM_CACHE["fixtures"] = fixtures
        _MEM_CACHE["timestamp"] = now
        save_crex_cache_to_disk(fixtures)
        return fixtures

    except Exception:
        return _fallback_cache()


def get_crex_live_bhav(team_a: str, team_b: str, match_id: Optional[str] = None, force_refresh: bool = False) -> Optional[Dict[str, Any]]:
    """
    Finds matching live fixture in CREX and returns Bhav rates and Favorite team.
    Returns None if no matching live odds are found.
    """
    fixtures = fetch_crex_fixtures(force_refresh=force_refresh)
    if not fixtures:
        return None

    try:
        from datetime import timedelta
        from core.timezone import now_ist, format_ist
        cutoff_live_iso = format_ist(now_ist() - timedelta(days=1), "%Y-%m-%d")
    except Exception:
        cutoff_live_iso = ""

    for cf in fixtures:
        cf_date = str(cf.get("date") or "")[:10].strip()
        if cutoff_live_iso and cf_date and cf_date < cutoff_live_iso:
            continue
        c1 = cf["t1_name"]
        c2 = cf["t2_name"]
        if is_match_pair(team_a, team_b, c1, c2):
            back = cf.get("back")
            lay = cf.get("lay")
            fav = cf.get("fav_team") or ""
            
            # If rate is found on CREX
            if back is not None and lay is not None and back > 0 and lay > 0:
                # Determine short name of favorite team
                fav_short = ""
                if _team_match(fav, c1):
                    fav_short = cf.get("t1_sn") or fav[:3].upper()
                elif _team_match(fav, c2):
                    fav_short = cf.get("t2_sn") or fav[:3].upper()
                else:
                    fav_short = fav[:3].upper()

                return {
                    "matched": True,
                    "back": back,
                    "lay": lay,
                    "fav_team": fav,
                    "fav_short": fav_short,
                    "win_prob": cf.get("win_prob", 50),
                    "crex_t1": c1,
                    "crex_t2": c2,
                    "series": cf.get("series", ""),
                    "source": "CREX Live (Automated)"
                }
    return None


def sync_active_series_history_from_crex(max_series: int = 20, force: bool = False) -> int:
    """
    Harvests ground-truth toss history for ongoing tournament series on CREX in parallel.
    Ensures toss streaks, form, and H2H records are complete without redundant sequential scraping.
    """
    now_ts = time.time()
    if not force and (now_ts - float(_SERIES_SYNC_CACHE.get("ts", 0.0))) < 90.0:
        return int(_SERIES_SYNC_CACHE.get("val", 0))

    fixtures = fetch_crex_fixtures()
    if not fixtures:
        return 0

    log_file = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "toss_results_log.json")
    existing_ids = set()
    existing_records = []
    if os.path.exists(log_file):
        try:
            with open(log_file, "r", encoding="utf-8") as f:
                existing_records = json.load(f)
                existing_ids = {str(r.get("match_id")) for r in existing_records}
        except Exception:
            pass

    active_series: Dict[str, str] = {}
    series_latest_date: Dict[str, str] = {}
    for f in fixtures:
        sf = f.get("sf")
        ser = f.get("series")
        f_date = str(f.get("date") or "")[:10].strip()
        if sf and ser:
            if sf not in active_series:
                active_series[sf] = ser
            if f_date > series_latest_date.get(sf, ""):
                series_latest_date[sf] = f_date

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    ordered_series = sorted(active_series.items(), key=lambda it: series_latest_date.get(it[0], ""), reverse=True)
    series_items = ordered_series[:max_series]

    def _fetch_series_candidates(item):
        sf, ser_name = item
        out = []
        try:
            s_url = f"https://crex.com/series/{sf}/matches"
            req = urllib.request.Request(s_url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                content = resp.read().decode("utf-8", errors="ignore")

            m = re.search(r'<script id="app-root-state" type="application/json">(.*?)</script>', content, re.DOTALL)
            if not m:
                return out

            raw_json = html.unescape(m.group(1).strip().replace('&q;', '"'))
            data = json.loads(raw_json)

            map_key = next((k for k in data.keys() if "getHomeMapData" in k), None)
            if not map_key:
                return out
            mapping = data[map_key]
            teams = {t["f_key"]: t for t in mapping.get("t", []) if "f_key" in t}

            so_key = next((k for k in data.keys() if "getSeriesOverview" in k), None)
            s_matches = []
            if so_key:
                so = data[so_key]
                s_matches = so.get("i2", []) + so.get("i5", [])
            else:
                fix_key = next((k for k in data.keys() if "getMatches" in k), None)
                if fix_key:
                    s_matches = data[fix_key]

            completed = [sm for sm in s_matches if sm.get("status") in (1, 2) or sm.get("result")]
            for cm in completed:
                mn = cm.get("mn")
                mid = f"crex_{sf}_m{mn}"
                if mid in existing_ids or mid in _SKIPPED_SERIES_MIDS:
                    continue
                mf = cm.get("mf")
                if not mf:
                    continue
                from core.engine.pattern_engine import normalize_gender_team_name
                t1_name = normalize_gender_team_name(teams.get(cm.get("t1f"), {}).get("n", cm.get("t1f")), ser_name)
                t2_name = normalize_gender_team_name(teams.get(cm.get("t2f"), {}).get("n", cm.get("t2f")), ser_name)
                m_date = cm.get("date", "")
                parts = m_date.split("/")
                iso_date = f"{parts[2]}-{int(parts[0]):02d}-{int(parts[1]):02d}" if len(parts) == 3 else m_date
                out.append((sf, ser_name, mn, mid, mf, teams, t1_name, t2_name, iso_date))
        except Exception:
            pass
        return out

    candidates = []
    if series_items:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_fetch_series_candidates, item) for item in series_items]
            for fut in as_completed(futs):
                try:
                    candidates.extend(fut.result())
                except Exception:
                    pass

    def _fetch_match_toss(cand):
        sf, ser_name, mn, mid, mf, teams, t1_name, t2_name, iso_date = cand
        toss_winner = None
        toss_dec = "Bowl"
        try:
            m_url = f"https://crex.com/cricket-live-score/match-{mf}"
            m_req = urllib.request.Request(m_url, headers=headers)
            with urllib.request.urlopen(m_req, timeout=5) as m_resp:
                m_html = m_resp.read().decode("utf-8", errors="ignore")
            mm = re.search(r'<script id="app-root-state" type="application/json">(.*?)</script>', m_html, re.DOTALL)
            if mm:
                m_data = json.loads(html.unescape(mm.group(1).strip().replace('&q;', '"')))
                post_key = next((k for k in m_data.keys() if "getPostMatchData" in k), None)
                if post_key and post_key in m_data:
                    p_data = m_data[post_key]
                    toss_fkey = p_data.get("toss_team")
                    chose_to_val = p_data.get("chose_to")
                    toss_dec = "Bat" if chose_to_val == 0 else "Bowl"
                    toss_winner = teams.get(toss_fkey, {}).get("n", toss_fkey)
                if not toss_winner:
                    sv3 = m_data.get("https://api.goscorer.com/api/v3/getSV3")
                    if isinstance(sv3, dict):
                        b_txt = sv3.get("B", "")
                        f_team = sv3.get("F", "").replace("^", "")
                        if any(w in b_txt.lower() for w in ["opt to bowl", "opt to bat", "won toss"]):
                            toss_winner = teams.get(f_team, {}).get("n", f_team)
                            toss_dec = "Bat" if "bat" in b_txt.lower() else "Bowl"
        except Exception:
            pass
        if not toss_winner:
            _SKIPPED_SERIES_MIDS.add(mid)
            return None
        return (ser_name, mn, mid, t1_name, t2_name, iso_date, toss_winner, toss_dec)

    active_fixture_teams = {
        str(fx.get(k) or "").strip().lower()
        for fx in fixtures
        for k in ("t1_name", "t2_name")
        if fx.get(k)
    }

    def _candidate_sort_key(cand):
        t1_l = str(cand[6] or "").strip().lower()
        t2_l = str(cand[7] or "").strip().lower()
        match_priority = int(t1_l in active_fixture_teams) + int(t2_l in active_fixture_teams)
        return (match_priority, str(cand[8] or ""))

    # Prioritize active fixture teams & direct H2H matchups first, then newest dates, so recent H2H never drops past the cap
    candidates.sort(key=_candidate_sort_key, reverse=True)

    resolved_items = []
    if candidates:
        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(_fetch_match_toss, c) for c in candidates[:80]]
            for fut in as_completed(futs):
                try:
                    res = fut.result()
                    if res:
                        resolved_items.append(res)
                except Exception:
                    pass

    total_new = 0
    new_records = []
    updated_records = []
    for ser_name, mn, mid, t1_name, t2_name, iso_date, toss_winner, toss_dec in resolved_items:
        if mid in existing_ids:
            continue
        updated_pending = False
        for er in existing_records:
            if (
                str(er.get("match_date") or "")[:10] == iso_date
                and "pending" in str(er.get("actual_winner") or "").lower()
                and is_match_pair(t1_name, t2_name, er.get("team_a", ""), er.get("team_b", ""))
            ):
                er["actual_winner"] = toss_winner
                er["toss_decision"] = toss_dec
                rec = er.get("recommended_team")
                if rec:
                    is_won = _team_match(rec, toss_winner)
                    er["outcome"] = "PASS" if is_won else "FAIL"
                    er["outcome_label"] = "✅ PASS (WON)" if is_won else "❌ FAIL (MISSED)"
                else:
                    er["outcome"] = "SKIPPED"
                    er["outcome_label"] = "🟡 SKIPPED (50-50 NEUTRAL)"
                updated_pending = True
                updated_records.append(er)
                total_new += 1
                break

        if not updated_pending:
            rec_obj = {
                "match_id": mid,
                "match_name": f"{t1_name} vs {t2_name}, {ser_name} Match {mn}",
                "tournament": ser_name,
                "toss_time_ist": "12:30 PM IST",
                "match_date": iso_date,
                "team_a": t1_name,
                "team_b": t2_name,
                "predicted_winner": None,
                "recommended_team": None,
                "stake_rating": "HISTORICAL",
                "actual_winner": toss_winner,
                "toss_decision": toss_dec,
                "outcome": "SKIPPED",
                "is_manual": False
            }
            new_records.append(rec_obj)
            updated_records.append(rec_obj)
            total_new += 1
        existing_ids.add(mid)

    if new_records or total_new > 0:
        try:
            combined = new_records + existing_records
            with open(log_file, "w", encoding="utf-8") as f:
                json.dump(combined, f, indent=2)
            try:
                from core.engine import toss_results_manager as _trm
                _trm._TOSS_RESULTS_CACHE["mtime"] = 0
                _trm._TOSS_RESULTS_CACHE["cloud_ts"] = 0.0
                if _trm._cloud_sync_active() and updated_records:
                    _trm.cloud_upsert_many_results(updated_records)
            except Exception:
                pass
        except Exception:
            pass

    _SERIES_SYNC_CACHE["ts"] = time.time()
    _SERIES_SYNC_CACHE["val"] = total_new
    return total_new

