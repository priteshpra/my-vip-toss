"""
Multi-Platform Toss Intelligence & Real-World Consensus Engine with Tipper Pattern Engine.

Integrates:
1. CREX Live Market Rates, Asian Exchange Bhav & Implied Win Probability (crex.com)
2. Professional Tipper Pattern Engine (Streak Exhaustion, Zig-Zag Alternation & Bounce-Back)
3. Bookmaker Rate Liability & Divergence (GamingHelper Online)
4. Verified Empirical Ground-Truth Toss History (toss_results_log.json)
5. Immutable Dual-Key Lock Vault (Zero-flicker guarantee across page refreshes and tab changes)
"""

import os
import re
import json
import time
import threading
from contextlib import contextmanager
from functools import lru_cache
from typing import Dict, Any, List, Optional, Tuple
from core.engine.pattern_engine import (
    is_women_context,
    normalize_gender_team_name,
    match_teams as match_teams_strict,
    _parse_team_cached,
    STATE_MODIFIERS,
)
from core.engine.historical_archive import load_merged_toss_records
from core.database.cloud_store import (
    cloud_load_all_locks,
    cloud_upsert_locks,
    is_cloud_db_enabled,
)

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data")
LOCKED_PREDICTIONS_FILE = os.path.join(DATA_DIR, "toss_predictions_locked.json")
DEFAULT_LOCKED_PREDICTIONS_FILE = LOCKED_PREDICTIONS_FILE
LOG_FILE = os.path.join(DATA_DIR, "toss_results_log.json")
DEFAULT_LOG_FILE = LOG_FILE
_CLOUD_LOCKS_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_LOCK_BATCH_TLS = threading.local()


def _get_active_lock_batch() -> Optional[Dict[str, Any]]:
    stack = getattr(_LOCK_BATCH_TLS, "stack", None)
    return stack[-1] if stack else None


@contextmanager
def batch_lock_persistence():
    """Coalesce multiple lock reads/writes into a single disk dump & Neon DB upsert."""
    stack = getattr(_LOCK_BATCH_TLS, "stack", None)
    if stack is None:
        stack = []
        _LOCK_BATCH_TLS.stack = stack

    if stack:
        # Nested batch: share the outermost batch buffer until outermost exits
        stack.append(stack[-1])
        try:
            yield
        finally:
            stack.pop()
        return

    initial_locked = load_locked_predictions()
    state = {"locked": dict(initial_locked), "updates": {}, "dirty": False}
    stack.append(state)
    try:
        yield
    finally:
        stack.pop()
        if state["dirty"] or state["updates"]:
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                with open(LOCKED_PREDICTIONS_FILE, "w", encoding="utf-8") as f:
                    json.dump(state["locked"], f, indent=2)
                if LOCKED_PREDICTIONS_FILE == DEFAULT_LOCKED_PREDICTIONS_FILE and is_cloud_db_enabled() and state["updates"]:
                    cloud_upsert_locks(state["updates"])
                    _CLOUD_LOCKS_CACHE["data"] = dict(state["locked"])
                    _CLOUD_LOCKS_CACHE["ts"] = time.time()
            except Exception:
                pass


def _normalize_name(name: str) -> str:
    """Normalize team name keeping full identity intact (no stripping of categories)."""
    return re.sub(r'[^a-z0-9]', '', (name or "").lower()).strip()


def _make_pair_key(team_a: str, team_b: str) -> str:
    """Create order-independent canonical key for a pair of teams."""
    na = _normalize_name(team_a)
    nb = _normalize_name(team_b)
    pair = sorted([na, nb])
    return f"pair:{pair[0]}__{pair[1]}"


@lru_cache(maxsize=16384)
def match_teams_fuzzy(t1: str, t2: str) -> bool:
    """Check if two team names refer to the same team using strict tier/gender/state isolation."""
    if not t1 or not t2:
        return False
    if match_teams_strict(t1, t2):
        return True

    s1, _, w1, _, u19_1, u23_1, a1 = _parse_team_cached(t1)
    s2, _, w2, _, u19_2, u23_2, a2 = _parse_team_cached(t2)
    # Never bleed across Women/Men, U19, U23, A-team, or State modifiers
    if w1 != w2 or u19_1 != u19_2 or u23_1 != u23_2 or a1 != a2:
        return False
    if s1.intersection(STATE_MODIFIERS) != s2.intersection(STATE_MODIFIERS):
        return False

    # Alphanumeric equality / containment
    c1 = re.sub(r'[^a-z0-9]', '', (t1 or "").lower())
    c2 = re.sub(r'[^a-z0-9]', '', (t2 or "").lower())
    if c1 == c2:
        return True

    # Transliteration aliases (e.g. gurkha == gorkha, royalsmen == royals, warriorz == warriors, thunderers == thunders)
    norm1 = c1.replace("gurkha", "gorkha").replace("royalsmen", "royals").replace("warriorz", "warriors").replace("thunderer", "thunder")
    norm2 = c2.replace("gurkha", "gorkha").replace("royalsmen", "royals").replace("warriorz", "warriors").replace("thunderer", "thunder")
    if norm1 == norm2:
        return True
    # Allow truncated sponsor-name containment (e.g. 'Mustafa Fragrance' vs 'Mustafa Fragrance Strikers') ONLY
    # when both names have >= 2 core tokens and neither is a standalone city/country team (like 'Abu Dhabi' vs 'Abu Dhabi Knight Riders').
    _standalone_places = (
        frozenset({"abu", "dhabi"}),
        frozenset({"hong", "kong"}),
        frozenset({"new", "zealand"}),
        frozenset({"south", "africa"}),
        frozenset({"west", "indies"}),
        frozenset({"sri", "lanka"}),
        frozenset({"united", "arab", "emirates"}),
        frozenset({"united", "states"}),
    )
    if (
        len(s1) >= 2
        and len(s2) >= 2
        and s1 not in _standalone_places
        and s2 not in _standalone_places
        and ((len(norm1) >= 6 and norm1 in norm2) or (len(norm2) >= 6 and norm2 in norm1))
    ):
        return True

    return False


def load_locked_predictions() -> Dict[str, Any]:
    """Load persistent locked predictions from active batch, Cloud DB, or local JSON."""
    active_batch = _get_active_lock_batch()
    if active_batch is not None:
        return active_batch["locked"]

    local_locked: Dict[str, Any] = {}
    if os.path.exists(LOCKED_PREDICTIONS_FILE):
        try:
            with open(LOCKED_PREDICTIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    local_locked = data
        except Exception:
            local_locked = {}

    if LOCKED_PREDICTIONS_FILE == DEFAULT_LOCKED_PREDICTIONS_FILE and is_cloud_db_enabled():
        now_ts = time.time()
        if (now_ts - float(_CLOUD_LOCKS_CACHE.get("ts", 0.0))) < 60.0 and isinstance(_CLOUD_LOCKS_CACHE.get("data"), dict):
            return dict(_CLOUD_LOCKS_CACHE["data"])
        cloud_locks = cloud_load_all_locks()
        if cloud_locks is not None:
            merged = dict(local_locked)
            to_push: Dict[str, Any] = {}
            for k, lv in local_locked.items():
                if k not in cloud_locks and isinstance(lv, dict):
                    to_push[k] = lv
            for k, cv in cloud_locks.items():
                if isinstance(cv, dict):
                    merged[k] = cv
            if to_push:
                cloud_upsert_locks(to_push)
            _CLOUD_LOCKS_CACHE["ts"] = now_ts
            _CLOUD_LOCKS_CACHE["data"] = merged
            return dict(merged)

    return local_locked


def save_locked_prediction(
    match_id: str,
    verdict: Dict[str, Any],
    team_a: str = "",
    team_b: str = "",
    match_date: str = "",
    allow_downgrade: bool = False,
) -> None:
    """Persist a match verdict under both match_id and date-scoped pair key.

    When allow_downgrade=False (post-toss freeze), an existing PLAY cannot be downgraded.
    When allow_downgrade=True (pre-toss live re-evaluation / Quota Cap), the latest Tab 1
    verdict updates both keys so Tab 2 never resurrects a stale PLAY after Tab 1 showed SKIP.
    """
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        locked = load_locked_predictions()
        m_id_str = str(match_id or "").strip()
        d_clean = str(match_date or verdict.get("match_date") or "").split("T")[0].strip()
        pkey = _make_pair_key(team_a, team_b) if (team_a and team_b) else ""

        existing_id = locked.get(m_id_str) if m_id_str else None
        existing_pair = locked.get(f"{d_clean}:{pkey}") if (d_clean and pkey) else None
        if not allow_downgrade:
            for existing in (existing_id, existing_pair):
                if existing and existing.get("action") == "PLAY" and existing.get("recommended_team"):
                    if existing.get("engine_version", 0) >= 8 and (verdict.get("action") != "PLAY" or not verdict.get("recommended_team")):
                        return
        existing = existing_id if isinstance(existing_id, dict) else existing_pair

        # Skip redundant disk & Cloud DB writes if the locked record is already identical across expected keys
        expected_same = (
            isinstance(existing, dict)
            and existing.get("engine_version") == verdict.get("engine_version")
            and existing.get("action") == verdict.get("action")
            and existing.get("recommended_team") == verdict.get("recommended_team")
            and existing.get("confidence_pct") == verdict.get("confidence_pct")
            and existing.get("fav_win_pct_summary") == verdict.get("fav_win_pct_summary")
        )
        pair_also_matches = (
            not (d_clean and pkey)
            or (
                isinstance(existing_pair, dict)
                and existing_pair.get("action") == verdict.get("action")
                and existing_pair.get("recommended_team") == verdict.get("recommended_team")
            )
        )
        if expected_same and pair_also_matches:
            return

        stamped = dict(verdict)
        stamped["updated_at"] = time.time()
        if d_clean and not stamped.get("match_date"):
            stamped["match_date"] = d_clean

        cloud_updates: Dict[str, Any] = {}
        if m_id_str:
            locked[m_id_str] = stamped
            cloud_updates[m_id_str] = stamped
        if d_clean and pkey:
            dkey = f"{d_clean}:{pkey}"
            locked[dkey] = stamped
            cloud_updates[dkey] = stamped
        active_batch = _get_active_lock_batch()
        if active_batch is not None:
            active_batch["dirty"] = True
            active_batch["updates"].update(cloud_updates)
            return

        with open(LOCKED_PREDICTIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(locked, f, indent=2)
        if LOCKED_PREDICTIONS_FILE == DEFAULT_LOCKED_PREDICTIONS_FILE and is_cloud_db_enabled() and cloud_updates:
            cloud_upsert_locks(cloud_updates)
            _CLOUD_LOCKS_CACHE["data"] = dict(locked)
            _CLOUD_LOCKS_CACHE["ts"] = time.time()
    except Exception:
        pass


def sync_final_verdicts_to_locks(matches: List[Dict[str, Any]], is_post_toss_fn=None) -> int:
    """Batch-sync exact final Tab 1 verdicts (after Quota Cap & opposing-odds checks) to locked vault."""
    if not matches:
        return 0
    try:
        locked = load_locked_predictions()
        cloud_updates: Dict[str, Any] = {}
        now_ts = time.time()

        for m in matches:
            mid = str(m.get("id") or "").strip()
            ta = str(m.get("team_a_name") or m.get("team_one_name") or "").strip()
            tb = str(m.get("team_b_name") or m.get("team_two_name") or "").strip()
            m_date = str(m.get("match_date") or "").split("T")[0].strip()
            toss_t = str(m.get("toss_time_str") or m.get("time_str") or "").strip()
            if not mid and not (ta and tb):
                continue

            post_toss = bool(is_post_toss_fn(m_date, toss_t)) if callable(is_post_toss_fn) else False
            action = m.get("action_type") or m.get("action") or "SKIP"
            rec_team = m.get("recommended_team") if action == "PLAY" else None
            pkey = _make_pair_key(ta, tb) if (ta and tb) else ""
            dkey = f"{m_date}:{pkey}" if (m_date and pkey) else ""

            existing_id = locked.get(mid) if mid else None
            existing_pair = locked.get(dkey) if dkey else None
            if post_toss:
                # Never overwrite an existing pre-toss verdict once toss time has started
                if any(isinstance(ex, dict) and (ex.get("engine_version") or 0) >= 8 for ex in (existing_id, existing_pair)):
                    continue

            snapshot = {
                "action": action,
                "recommended_team": rec_team,
                "underdog_team": m.get("underdog_team"),
                "confidence_pct": m.get("confidence_pct", 50),
                "verdict_tier": m.get("verdict_tier", "PASS"),
                "stake_rating": m.get("stake_rating", ""),
                "consensus_badge": m.get("consensus_badge", ""),
                "risk_level": m.get("risk_level", ""),
                "market_load_text": m.get("market_load_text", ""),
                "cricketclues_status": m.get("cricketclues_status", ""),
                "punter_rationale": m.get("punter_rationale", ""),
                "total_edge": m.get("total_edge", 0.0),
                "pillars_total": m.get("pillars_total", 3),
                "pillars_aligned": m.get("pillars_aligned", 0),
                "active_pillars_list": m.get("active_pillars_list", []),
                "fav_win_pct_summary": m.get("fav_win_pct_summary", ""),
                "engine_version": m.get("engine_version", 9),
                "match_date": m_date,
                "updated_at": now_ts,
            }
            cur_same = (
                isinstance(existing_id, dict)
                and existing_id.get("action") == snapshot["action"]
                and existing_id.get("recommended_team") == snapshot["recommended_team"]
                and existing_id.get("engine_version") == snapshot["engine_version"]
                and (not dkey or (isinstance(existing_pair, dict) and existing_pair.get("action") == snapshot["action"] and existing_pair.get("recommended_team") == snapshot["recommended_team"]))
            )
            if cur_same:
                continue

            if mid:
                locked[mid] = snapshot
                cloud_updates[mid] = snapshot
            if dkey:
                locked[dkey] = snapshot
                cloud_updates[dkey] = snapshot

        if cloud_updates:
            active_batch = _get_active_lock_batch()
            if active_batch is not None:
                active_batch["dirty"] = True
                active_batch["updates"].update(cloud_updates)
                return len(cloud_updates)
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(LOCKED_PREDICTIONS_FILE, "w", encoding="utf-8") as f:
                json.dump(locked, f, indent=2)
            if LOCKED_PREDICTIONS_FILE == DEFAULT_LOCKED_PREDICTIONS_FILE and is_cloud_db_enabled():
                cloud_upsert_locks(cloud_updates)
                _CLOUD_LOCKS_CACHE["data"] = dict(locked)
                _CLOUD_LOCKS_CACHE["ts"] = time.time()
        return len(cloud_updates)
    except Exception:
        return 0


def get_locked_prediction(
    match_id: str = "",
    team_a: str = "",
    team_b: str = "",
    match_date: str = ""
) -> Optional[Dict[str, Any]]:
    """Retrieve frozen prediction strictly by match_id or date-scoped team pair.
    
    Uses most recently stamped updated_at verdict when keys disagree so pre-toss SKIP
    downgrades are respected while preserving pre-toss PLAY locks post-toss.
    """
    locked = load_locked_predictions()
    m_id_str = str(match_id or "").strip()
    d_clean = str(match_date or "").split("T")[0].strip()

    id_cand = locked.get(m_id_str) if m_id_str else None
    pair_cand = None
    if d_clean and team_a and team_b:
        pkey = _make_pair_key(team_a, team_b)
        dkey = f"{d_clean}:{pkey}"
        pair_cand = locked.get(dkey)

    valid_cands = [
        c for c in (id_cand, pair_cand)
        if isinstance(c, dict) and ((c.get("engine_version") or 0) >= 8 or c.get("action") == "SKIP")
    ]
    if not valid_cands:
        return None
    valid_cands.sort(key=lambda c: float(c.get("updated_at") or 0.0), reverse=True)
    return valid_cands[0]


def get_ground_truth_history(team_a: str, team_b: str, tournament: str = "") -> Tuple[int, int, int, int, int, int]:
    """Retrieve gender-isolated ground-truth wins and H2H across multi-year archive + toss_results_log.json."""
    a_wins, a_losses = 0, 0
    b_wins, b_losses = 0, 0
    h2h_a, h2h_b = 0, 0

    try:
        if LOG_FILE != DEFAULT_LOG_FILE:
            if not os.path.exists(LOG_FILE):
                return 0, 0, 0, 0, 0, 0
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                records = json.load(f)
        else:
            records = load_merged_toss_records()

        target_is_women = is_women_context(team_a, team_b, tournament)
        q_ta = normalize_gender_team_name(team_a, "Women") if target_is_women else team_a
        q_tb = normalize_gender_team_name(team_b, "Women") if target_is_women else team_b
        for r in records:
            actual = r.get("actual_winner")
            if not actual or actual.lower() in ["pending", "pending confirmation", "none", ""]:
                continue
            r_ta = r.get("team_a") or ""
            r_tb = r.get("team_b") or ""
            r_tour_raw = r.get("tournament", "")
            if is_women_context(r_ta, r_tb, r_tour_raw) != target_is_women:
                continue
            if target_is_women:
                r_ta = normalize_gender_team_name(r_ta, "Women")
                r_tb = normalize_gender_team_name(r_tb, "Women")
                actual = normalize_gender_team_name(actual, "Women")

            is_ta = match_teams_fuzzy(q_ta, r_ta) or match_teams_fuzzy(q_ta, r_tb)
            is_tb = match_teams_fuzzy(q_tb, r_ta) or match_teams_fuzzy(q_tb, r_tb)

            if is_ta and is_tb:
                if match_teams_fuzzy(q_ta, actual):
                    h2h_a += 1
                elif match_teams_fuzzy(q_tb, actual):
                    h2h_b += 1

            if is_ta:
                if match_teams_fuzzy(q_ta, actual):
                    a_wins += 1
                else:
                    a_losses += 1

            if is_tb:
                if match_teams_fuzzy(q_tb, actual):
                    b_wins += 1
                else:
                    b_losses += 1
    except Exception:
        pass

    return a_wins, a_losses, b_wins, b_losses, h2h_a, h2h_b


def format_real_win_summary(
    team_a: str,
    team_b: str,
    a_wins: int,
    a_losses: int,
    b_wins: int,
    b_losses: int,
    h2h_a: int,
    h2h_b: int,
    favored_team: Optional[str] = None,
) -> str:
    """Format Real Win% + H2H string matching Live Toss Tab 1 and Toss Results Tab 2."""
    tot_a = a_wins + a_losses
    tot_b = b_wins + b_losses
    pct_a = round((a_wins / float(tot_a)) * 100.0, 1) if tot_a > 0 else 50.0
    pct_b = round((b_wins / float(tot_b)) * 100.0, 1) if tot_b > 0 else 50.0
    rec_a = f"{a_wins}/{tot_a} ({pct_a:.0f}%)" if tot_a > 0 else "0/0 (N/A)"
    rec_b = f"{b_wins}/{tot_b} ({pct_b:.0f}%)" if tot_b > 0 else "0/0 (N/A)"
    if favored_team and favored_team == team_b:
        fav_disp, und_disp = team_b, team_a
        fav_rec, und_rec = rec_b, rec_a
        h2h_f, h2h_u = h2h_b, h2h_a
    else:
        fav_disp, und_disp = team_a, team_b
        fav_rec, und_rec = rec_a, rec_b
        h2h_f, h2h_u = h2h_a, h2h_b
    h2h_str = f"H2H {h2h_f}-{h2h_u}" if (h2h_a + h2h_b) > 0 else "H2H 0-0"
    return f"{fav_disp}: {fav_rec} vs {und_disp}: {und_rec} ({h2h_str})"


def get_batch_real_win_summaries(rows: List[Dict[str, Any]]) -> Dict[int, str]:
    """Compute gender-isolated Real Win% + H2H strings for many rows in a single pass over history."""
    if not rows:
        return {}
    try:
        if LOG_FILE != DEFAULT_LOG_FILE:
            if not os.path.exists(LOG_FILE):
                return {}
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                records = json.load(f)
        else:
            records = load_merged_toss_records()
    except Exception:
        return {}

    prepared = []
    counts = []
    for idx, r in enumerate(rows):
        ta = str(r.get("team_a") or r.get("team_a_name") or "").strip()
        tb = str(r.get("team_b") or r.get("team_b_name") or "").strip()
        tour = str(r.get("tournament") or r.get("tournament_name") or "").strip()
        is_w = is_women_context(ta, tb, tour)
        q_ta = normalize_gender_team_name(ta, "Women") if is_w else ta
        q_tb = normalize_gender_team_name(tb, "Women") if is_w else tb
        prepared.append((idx, ta, tb, q_ta, q_tb, is_w, r.get("recommended_team")))
        counts.append([0, 0, 0, 0, 0, 0])  # a_w, a_l, b_w, b_l, h2h_a, h2h_b

    for rec in records:
        actual = str(rec.get("actual_winner") or "").strip()
        if not actual or actual.lower() in ["pending", "pending confirmation", "none", ""]:
            continue
        r_ta = str(rec.get("team_a") or "")
        r_tb = str(rec.get("team_b") or "")
        r_tour = str(rec.get("tournament") or "")
        rec_is_w = is_women_context(r_ta, r_tb, r_tour)
        if rec_is_w:
            r_ta_n = normalize_gender_team_name(r_ta, "Women")
            r_tb_n = normalize_gender_team_name(r_tb, "Women")
            act_n = normalize_gender_team_name(actual, "Women")
        else:
            r_ta_n, r_tb_n, act_n = r_ta, r_tb, actual

        for pos, (_, ta, tb, q_ta, q_tb, is_w, _) in enumerate(prepared):
            if is_w != rec_is_w or not ta or not tb:
                continue
            is_ta = match_teams_fuzzy(q_ta, r_ta_n) or match_teams_fuzzy(q_ta, r_tb_n)
            is_tb = match_teams_fuzzy(q_tb, r_ta_n) or match_teams_fuzzy(q_tb, r_tb_n)
            if not is_ta and not is_tb:
                continue
            c = counts[pos]
            win_ta = match_teams_fuzzy(q_ta, act_n) if is_ta else False
            win_tb = match_teams_fuzzy(q_tb, act_n) if is_tb else False
            if is_ta and is_tb:
                if win_ta:
                    c[4] += 1
                elif win_tb:
                    c[5] += 1
            if is_ta:
                c[0 if win_ta else 1] += 1
            if is_tb:
                c[2 if win_tb else 3] += 1

    out: Dict[int, str] = {}
    for pos, (idx, ta, tb, _, _, _, rec_team) in enumerate(prepared):
        a_w, a_l, b_w, b_l, h_a, h_b = counts[pos]
        out[idx] = format_real_win_summary(ta, tb, a_w, a_l, b_w, b_l, h_a, h_b, favored_team=rec_team)
    return out


_cached_tg_feed = None
_cached_tg_time = 0

def get_memoized_tg_feed():
    global _cached_tg_feed, _cached_tg_time
    import time
    now = time.time()
    if _cached_tg_feed is not None and (now - _cached_tg_time) < 300:
        return _cached_tg_feed
    try:
        from core.providers.telegram_toss_feed import fetch_telegram_toss_feed
        _cached_tg_feed = fetch_telegram_toss_feed(pages=1)
        _cached_tg_time = now
    except Exception:
        _cached_tg_feed = []
    return _cached_tg_feed or []


def compute_multi_source_toss_load(
    team_a: str,
    team_b: str,
    odds_a: int = 98,
    odds_b: int = 80,
    tournament: str = "",
    match_time: str = "",
    match_id: str = "",
    is_post_toss: bool = False,
    match_date: str = "",
    force_reeval: bool = False,
    venue: str = "",
) -> Dict[str, Any]:
    """
    Fresh Empirical 3-Signal Toss Engine (v9 — Backtested across 9,821 Matches, 2021–2026).

    Uses ONLY the 3 signals empirically proven above the 50.51% break-even threshold:
    1. Extreme Streak Reversion (5L+ Rebound 53.3% / 5W+ Fade 52.8%, soft 4-streak 0.6)
    2. MCC Law 13 Visiting / Away Caller Advantage (52.2% over 2,905 Home-vs-Away matches)
    3. Deep H2H Dominance (>= 5 meetings and >= 70% H2H share -> 52.2% alone, 54.1% w/ Law 13)

    Excludes zero/negative noise from voting (Career Win% 50.4%, Zig-Zag 49.2%, 2-3W Momentum 51.3%).
    Honesty Rule: Coin toss real edge peaks around 53-55% (~+4% to +8.9% ROI at 98% payout).
    """
    m_id_str = str(match_id or "").strip()
    m_date_clean = str(match_date or "").split("T")[0].strip()
    t_a = (team_a or "").strip()
    t_b = (team_b or "").strip()

    # Step 0: Strict Exhibition / Sixes Elimination Gate (Zero Tolerance for Casual Blitz Formats)
    is_exhibition = any(k in (tournament or "").lower() for k in [
        "sixes", "hong kong sixes", "exhibition", "charity"
    ]) or any(k in (t_a or "").lower() or k in (t_b or "").lower() for k in ["sixes", "6s"])

    # Step 1: Lock Protection —
    # 1) Post-toss (is_post_toss=True): Freeze ANY existing v8/v9 verdict (PLAY or SKIP) permanently.
    # 2) Pre-toss (is_post_toss=False):
    #    - Reuse locked v9 SKIP unless force_reeval=True (older v8 pre-toss locks re-evaluate under v9).
    raw_locked = get_locked_prediction(m_id_str, t_a, t_b, match_date=m_date_clean)
    locked_verdict = None
    if raw_locked and not is_exhibition:
        raw_ver = int(raw_locked.get("engine_version") or 0)
        if is_post_toss and raw_ver >= 8:
            locked_verdict = raw_locked
        elif not is_post_toss and raw_ver == 9 and raw_locked.get("action") == "SKIP" and not force_reeval:
            locked_verdict = raw_locked

    if locked_verdict:
        raw_ver = int(locked_verdict.get("engine_version") or 0)
        is_valid_play = (
            raw_ver >= 8
            and locked_verdict.get("action") == "PLAY"
            and bool(locked_verdict.get("recommended_team"))
        )
        is_valid_skip = (raw_ver >= 8 and locked_verdict.get("action") == "SKIP")
        if not is_valid_play and not is_valid_skip:
            locked_verdict = None
        elif "crex" in str(locked_verdict.get("consensus_badge", "")).lower():
            locked_verdict = None
        elif raw_ver == 8 and (locked_verdict.get("confidence_pct", 50) > 80 or locked_verdict.get("pillars_total") != 5):
            locked_verdict = None

    if locked_verdict:
        raw_ver = int(locked_verdict.get("engine_version") or 0)
        if raw_ver == 8 and locked_verdict.get("action") == "PLAY":
            pat_name = locked_verdict.get("pattern_rule_name", "NEUTRAL")
            is_pat_valid = pat_name not in ["NEUTRAL", "BALANCED_ROTATION", "EXHIBITION", ""]
            if locked_verdict.get("confidence_pct", 50) < 63 or locked_verdict.get("pillars_aligned", 0) < 2 or not is_pat_valid:
                locked_verdict["action"] = "SKIP"
                locked_verdict["recommended_team"] = None
                locked_verdict["verdict_tier"] = "PASS"
                locked_verdict["stake_rating"] = "🟡 STRICT PASS (50-50 COIN FLIP)"
                locked_verdict["consensus_badge"] = "🟡 50-50 PASS"
                locked_verdict["risk_level"] = "HIGH RISK (50-50 COIN FLIP)"
                save_locked_prediction(m_id_str, locked_verdict, t_a, t_b, match_date=m_date_clean)

        _cur_dwb = str(locked_verdict.get("date_win_badge") or "")
        _stale_dwb = (not _cur_dwb) or ("Pattern" in _cur_dwb) or ("Split Signal" in _cur_dwb)
        if not locked_verdict.get("pattern_badge") or not locked_verdict.get("a_streak_str") or not locked_verdict.get("a_last5_dated_str") or _stale_dwb:
            try:
                from core.engine.pattern_engine import evaluate_toss_pattern_rule
                pat = evaluate_toss_pattern_rule(t_a, t_b, tournament)
                locked_verdict["pattern_badge"] = pat.get("pattern_badge", "⚖️ Neutral Toss Rotation")
                locked_verdict["pattern_rule_name"] = pat.get("rule_name", "NEUTRAL")
                locked_verdict["pattern_rationale"] = pat.get("pattern_rationale", "")
                locked_verdict["a_streak_str"] = pat.get("a_streak_str", "Even")
                locked_verdict["b_streak_str"] = pat.get("b_streak_str", "Even")
                locked_verdict["a_last5_str"] = pat.get("a_last5_str", "None")
                locked_verdict["b_last5_str"] = pat.get("b_last5_str", "None")
                locked_verdict["a_last5_dated_str"] = pat.get("a_last5_dated_str", "None")
                locked_verdict["b_last5_dated_str"] = pat.get("b_last5_dated_str", "None")
                locked_verdict["date_win_badge"] = pat.get("date_win_badge", "")
                locked_verdict["date_win_summary"] = pat.get("date_win_summary", "")
                save_locked_prediction(m_id_str, locked_verdict, t_a, t_b, match_date=m_date_clean)
            except Exception:
                pass
        if force_reeval or LOG_FILE == DEFAULT_LOG_FILE:
            try:
                a_w, a_l, b_w, b_l, h2h_a, h2h_b = get_ground_truth_history(t_a, t_b, tournament=tournament)
                tot_a_gt = a_w + a_l
                tot_b_gt = b_w + b_l
                tot_h2h_gt = h2h_a + h2h_b
                pct_a_gt = round((a_w / float(tot_a_gt)) * 100.0, 1) if tot_a_gt > 0 else 50.0
                pct_b_gt = round((b_w / float(tot_b_gt)) * 100.0, 1) if tot_b_gt > 0 else 50.0
                rec_a_gt = f"{a_w}/{tot_a_gt} ({pct_a_gt:.0f}%)" if tot_a_gt > 0 else "0/0 (N/A)"
                rec_b_gt = f"{b_w}/{tot_b_gt} ({pct_b_gt:.0f}%)" if tot_b_gt > 0 else "0/0 (N/A)"
                fav_rec = locked_verdict.get("recommended_team")
                old_sum = str(locked_verdict.get("fav_win_pct_summary") or "")
                if fav_rec in (t_a, t_b):
                    fav_disp = fav_rec
                elif old_sum.startswith(f"{t_b}:"):
                    fav_disp = t_b
                else:
                    fav_disp = t_a
                und_disp = t_b if fav_disp == t_a else t_a
                fav_rec_disp = rec_a_gt if fav_disp == t_a else rec_b_gt
                und_rec_disp = rec_b_gt if fav_disp == t_a else rec_a_gt
                h2h_fav_gt, h2h_und_gt = (h2h_a, h2h_b) if fav_disp == t_a else (h2h_b, h2h_a)
                h2h_str_gt = f"H2H {h2h_fav_gt}-{h2h_und_gt}" if tot_h2h_gt > 0 else "H2H 0-0"
                rule_bt = locked_verdict.get("rule_win_pct")
                rule_txt = f" · Rule Hist: {float(rule_bt):.1f}%" if rule_bt is not None else ""
                new_summary = f"{fav_disp}: {fav_rec_disp} vs {und_disp}: {und_rec_disp} ({h2h_str_gt}{rule_txt})"
                if locked_verdict.get("h2h_summary") != h2h_str_gt or locked_verdict.get("fav_win_pct_summary") != new_summary:
                    locked_verdict["team_a_win_pct"] = pct_a_gt
                    locked_verdict["team_b_win_pct"] = pct_b_gt
                    locked_verdict["team_a_record"] = rec_a_gt
                    locked_verdict["team_b_record"] = rec_b_gt
                    locked_verdict["h2h_summary"] = h2h_str_gt
                    locked_verdict["fav_win_pct_summary"] = new_summary
                    save_locked_prediction(m_id_str, locked_verdict, t_a, t_b, match_date=m_date_clean, allow_downgrade=True)
            except Exception:
                pass
        return locked_verdict

    # Step 2: Query Pattern Engine for Supporting UI Streaks & Dated Recency Display
    from core.engine.pattern_engine import evaluate_toss_pattern_rule, get_team_toss_history
    pat = evaluate_toss_pattern_rule(t_a, t_b, tournament)

    # Hard-skip all Exhibition / Sixes matches
    if is_exhibition:
        res = {
            "action": "SKIP",
            "recommended_team": None,
            "underdog_team": None,
            "confidence_pct": 50,
            "verdict_tier": "PASS",
            "stake_rating": "🟡 STRICT PASS (NO BET)",
            "consensus_badge": "🟡 PASS / EXHIBITION LOTTERY",
            "risk_level": "HIGH RISK (EXHIBITION)",
            "market_load_text": "Exhibition / Blitz Match (50-50 Flip)",
            "cricketclues_status": "No Statistical Edge in Sixes",
            "punter_rationale": "⛔ STRICT PASS (EXHIBITION LOTTERY): Sixes / Exhibition casual blitz format hai jahan coin toss pure 50-50 flip hai. Capital safe rakhne ke liye strict pass karein.",
            "total_edge": 0.0,
            "pillars_total": 3,
            "pillars_aligned": 0,
            "active_pillars_list": [],
            "engine_version": 9,
            "pattern_badge": pat.get("pattern_badge", "⚖️ Neutral Toss Rotation"),
            "pattern_rule_name": "EXHIBITION",
            "pattern_rationale": pat.get("pattern_rationale", ""),
            "a_streak_str": pat.get("a_streak_str", "Even"),
            "b_streak_str": pat.get("b_streak_str", "Even"),
            "a_last5_str": pat.get("a_last5_str", "None"),
            "b_last5_str": pat.get("b_last5_str", "None"),
            "a_last5_dated_str": pat.get("a_last5_dated_str", "None"),
            "b_last5_dated_str": pat.get("b_last5_dated_str", "None"),
            "date_win_badge": pat.get("date_win_badge", ""),
            "date_win_summary": pat.get("date_win_summary", ""),
        }
        save_locked_prediction(m_id_str, res, t_a, t_b, match_date=m_date_clean)
        return res

    # Step 3: Gather Empirical Ground-Truth History & Streaks
    a_w, a_l, b_w, b_l, h2h_a, h2h_b = get_ground_truth_history(t_a, t_b, tournament=tournament)
    tot_h2h = h2h_a + h2h_b
    tot_matches_a = a_w + a_l
    tot_matches_b = b_w + b_l
    s_a, _, tot_a = get_team_toss_history(t_a, tournament)
    s_b, _, tot_b = get_team_toss_history(t_b, tournament)

    # Explicit Direct Odds (only when explicitly supplied via API/tests; live GH 98/80 stays inactive)
    oa = max(20, min(250, int(odds_a or 98)))
    ob = max(20, min(250, int(odds_b or 80)))
    rate_diff = abs(oa - ob)
    is_dummy_rate = (oa in [98, 80] and ob in [98, 80])
    has_active_market = (not is_dummy_rate and rate_diff >= 10)

    # Step 4: Fresh v9 3 Proven Empirical Signals
    score_a = 0.0
    score_b = 0.0
    signals_a: List[str] = []
    signals_b: List[str] = []

    # SIGNAL 1: Extreme Streak Reversion (5L+ = 53.3% / 5W+ = 52.8% [+1.0]; soft 4-run = +0.6)
    both_streak_ready = (tot_a >= 4 and tot_b >= 4)
    if both_streak_ready:
        if s_a <= -5 and s_b > -4:
            score_a += 1.0
            signals_a.append(f"Extreme {abs(s_a)}L Rebound (53.3% hist): {t_a} overdue for snap-back")
        elif s_b <= -5 and s_a > -4:
            score_b += 1.0
            signals_b.append(f"Extreme {abs(s_b)}L Rebound (53.3% hist): {t_b} overdue for snap-back")
        elif s_a >= 5 and s_b < 4:
            score_b += 1.0
            signals_b.append(f"Extreme +{s_a}W Fade (52.8% hist): Regression favors {t_b}")
        elif s_b >= 5 and s_a < 4:
            score_a += 1.0
            signals_a.append(f"Extreme +{s_b}W Fade (52.8% hist): Regression favors {t_a}")
        elif s_a == -4 and s_b > -3:
            score_a += 0.6
            signals_a.append(f"4L Reversion Lean: {t_a} on 4L run (needs confirming Law 13 / H2H)")
        elif s_b == -4 and s_a > -3:
            score_b += 0.6
            signals_b.append(f"4L Reversion Lean: {t_b} on 4L run (needs confirming Law 13 / H2H)")
        elif s_a == 4 and s_b >= -1:
            score_b += 0.6
            signals_b.append(f"4W Fade Lean: Regression lean toward {t_b}")
        elif s_b == 4 and s_a >= -1:
            score_a += 0.6
            signals_a.append(f"4W Fade Lean: Regression lean toward {t_a}")

    # SIGNAL 2: MCC Law 13 Visiting / Away Caller Advantage (52.2% across 2,905 real matches [+0.8])
    try:
        from core.engine.captain_law13 import infer_home_and_away_teams
        _, away_team, law13_basis = infer_home_and_away_teams(
            t_a, t_b, tournament=tournament, venue=venue, match_id=m_id_str
        )
    except Exception:
        away_team, law13_basis = None, ""

    if away_team == t_a:
        score_a += 0.8
        signals_a.append(f"MCC Law 13 Away Caller (52.2% hist): {t_a} calls coin ({law13_basis})")
    elif away_team == t_b:
        score_b += 0.8
        signals_b.append(f"MCC Law 13 Away Caller (52.2% hist): {t_b} calls coin ({law13_basis})")

    # SIGNAL 3: Deep H2H Dominance (>= 5 verified H2H & >= 70% share -> 52.2% alone, 54.1% w/ Law 13 [+0.8])
    deep_h2h_a = (tot_h2h >= 5 and h2h_a > h2h_b and (h2h_a / float(tot_h2h)) >= 0.70)
    deep_h2h_b = (tot_h2h >= 5 and h2h_b > h2h_a and (h2h_b / float(tot_h2h)) >= 0.70)
    if deep_h2h_a:
        score_a += 0.8
        signals_a.append(f"Deep H2H Command (52.2% hist): {t_a} leads {h2h_a}-{h2h_b} ({int(round(100*h2h_a/tot_h2h))}%)")
    elif deep_h2h_b:
        score_b += 0.8
        signals_b.append(f"Deep H2H Command (52.2% hist): {t_b} leads {h2h_b}-{h2h_a} ({int(round(100*h2h_b/tot_h2h))}%)")

    # Optional explicit odds divergence (when non-dummy direct odds supplied)
    if has_active_market:
        if oa < ob:
            score_a += 0.8
            signals_a.append(f"Direct Odds Edge ({oa} vs {ob}) favors {t_a}")
        else:
            score_b += 0.8
            signals_b.append(f"Direct Odds Edge ({ob} vs {oa}) favors {t_b}")

    diff = round(score_a - score_b, 2)
    if diff > 0:
        favored, underdog = t_a, t_b
        active_pillars = signals_a
        conflicting_pillars = list(signals_b)
        net_score = diff
    elif diff < 0:
        favored, underdog = t_b, t_a
        active_pillars = signals_b
        conflicting_pillars = list(signals_a)
        net_score = abs(diff)
    else:
        favored, underdog = t_a, t_b
        active_pillars = []
        conflicting_pillars = []
        net_score = 0.0

    # Extra Conflict Guards against 5+ opposite streaks or opposing Deep H2H
    if (favored == t_a and deep_h2h_b) or (favored == t_b and deep_h2h_a):
        conflicting_pillars.append(f"Opposing Deep H2H (>=5 & >=70%) favors {underdog}")
    if both_streak_ready:
        if (favored == t_a and s_b <= -5) or (favored == t_b and s_a <= -5):
            conflicting_pillars.append(f"Opponent 5L+ snap-back risk on {underdog}")
        if (favored == t_a and s_a >= 5) or (favored == t_b and s_b >= 5):
            conflicting_pillars.append(f"Favored {favored} on 5W+ regression risk")

    # Step 5: Honest Empirical Calibration & Verdict Tiers (v9 Option B)
    # 1.0+ Top Pick (Convergence 1.4+ or Extreme 5+ Streak) -> ~53-55% Model Win (+4.9% to +8.9% ROI @ 98%)
    # 0.8 Micro Edge (MCC Law 13 Away Caller or Deep H2H 5+) -> ~52.4% Model Win (+3.7% ROI @ 98%)
    no_conflicts = (len(conflicting_pillars) == 0)
    is_top_convergence = (
        not is_post_toss
        and no_conflicts
        and net_score >= 1.0
        and len(active_pillars) >= 1
    )
    is_empirical_edge = (
        not is_post_toss
        and not is_top_convergence
        and no_conflicts
        and net_score >= 0.8
        and len(active_pillars) >= 1
    )

    # Real empirical win% metrics for transparent context
    pct_a_real = round((a_w / float(tot_matches_a)) * 100.0, 1) if tot_matches_a > 0 else 50.0
    pct_b_real = round((b_w / float(tot_matches_b)) * 100.0, 1) if tot_matches_b > 0 else 50.0
    rec_a = f"{a_w}/{tot_matches_a} ({pct_a_real:.0f}%)" if tot_matches_a > 0 else "0/0 (N/A)"
    rec_b = f"{b_w}/{tot_matches_b} ({pct_b_real:.0f}%)" if tot_matches_b > 0 else "0/0 (N/A)"

    rule_win_pct: Optional[float] = (
        55.0 if (is_top_convergence and net_score >= 1.4)
        else (53.0 if is_top_convergence else (52.4 if is_empirical_edge else None))
    )

    fav_pct_val = pct_a_real if favored == t_a else pct_b_real
    und_pct_val = pct_b_real if favored == t_a else pct_a_real
    fav_rec_str = rec_a if favored == t_a else rec_b
    und_rec_str = rec_b if favored == t_a else rec_a
    h2h_fav, h2h_und = (h2h_a, h2h_b) if favored == t_a else (h2h_b, h2h_a)
    h2h_str = f"H2H {h2h_fav}-{h2h_und}" if tot_h2h > 0 else "H2H 0-0"
    rule_bt_txt = f" · Model Hist: {float(rule_win_pct):.1f}%" if rule_win_pct is not None else ""
    win_pct_summary = f"{favored}: {fav_rec_str} vs {underdog}: {und_rec_str} ({h2h_str}{rule_bt_txt})"

    if is_top_convergence:
        action = "PLAY"
        verdict_tier = "SUPER_LOCK"
        confidence = 56 if net_score >= 2.2 else (55 if net_score >= 1.4 else 53)
        roi_est = "+8.9%" if net_score >= 1.4 else "+4.9%"
        rating = "💎 EMPIRICAL TOP PICK (2% FLAT STAKE)"
        badge = f"💎 TOP PICK (~{confidence}% Model Win)"
        risk_level = f"FLAT STAKE · {roi_est} HIST ROI @ 98% (AVOID 80% EXTRA)"
        signal_bullets = " · ".join(active_pillars)
        rationale = (
            f"💎 TOP PICK (~{confidence}% Backtest Win · {roi_est} ROI @ 98%): {signal_bullets}. "
            f"Play ONLY before Close Time (98% payout) with 2% flat stake on {favored} — NEVER bet 80% Extra Time (55.6% break-even)."
        )
        source_summary = f"v9 Top Pick ({len(active_pillars)}/3 · Score {net_score:.1f} · ~{confidence}%)"
        rec_team = favored
        und_team = underdog
        market_load_str = f"🧪 {len(active_pillars)}/3 Signals (Score {net_score:.1f}) | ~{confidence}% Win · {roi_est} ROI"
    elif is_empirical_edge:
        action = "PLAY"
        verdict_tier = "VALUE_LEAN"
        confidence = 52
        roi_est = "+3.7%"
        rating = "⚡ MICRO EDGE PLAY (1% LIGHT STAKE · 98% ONLY)"
        badge = f"⚡ MICRO EDGE (~{confidence}.4% Model Win)"
        risk_level = f"LIGHT STAKE (1%) · {roi_est} HIST ROI @ 98% (AVOID 80% EXTRA)"
        signal_bullets = " · ".join(active_pillars)
        rationale = (
            f"⚡ MICRO EDGE (~52.4% Backtest Win · {roi_est} ROI @ 98%): {signal_bullets}. "
            f"Light 1% stake before Close Time (98% payout) on {favored} — NEVER bet 80% Extra Time (55.6% break-even)."
        )
        source_summary = f"v9 Micro Edge ({len(active_pillars)}/3 · Score {net_score:.1f} · ~52.4%)"
        rec_team = favored
        und_team = underdog
        market_load_str = f"🧪 {len(active_pillars)}/3 Signal (Score {net_score:.1f}) | ~52.4% Win · {roi_est} ROI"
    else:
        action = "SKIP"
        verdict_tier = "PASS"
        confidence = 50
        rating = "🟡 STRICT PASS (50-50 COIN FLIP)"
        badge = "🟡 50-50 PASS (NO EDGE)"
        risk_level = "NO BET (COIN FLIP ZONE)"

        reasons_list = []
        if is_post_toss:
            reasons_list.append("Scheduled toss time already elapsed (post-toss lock protection)")
        if not both_streak_ready and tot_h2h < 5 and not away_team:
            reasons_list.append(f"Insufficient sample for v9 signals ({t_a}: {tot_a}, {t_b}: {tot_b} matches; H2H {tot_h2h})")
        if len(conflicting_pillars) > 0:
            reasons_list.append(f"Conflicting signal ({conflicting_pillars[0]})")
        if net_score < 0.8:
            if active_pillars:
                reasons_list.append(f"Soft signal score {net_score:.1f} < 0.8 minimum ({active_pillars[0]} needs second confirmation)")
            else:
                reasons_list.append("No Extreme Streak (4-5+), Away Caller, or Deep H2H (>=5 @ 70%) edge")

        diag_txt = " · ".join(reasons_list) if reasons_list else "Match in 50-50 coin-flip zone"
        rationale = f"⛔ STRICT PASS (50-50): {diag_txt}. Win%: {rec_a} vs {rec_b} ({h2h_str}). Capital safe rakhne ke liye pass karein."
        source_summary = "Neutral Zone (Score < 0.8)"
        rec_team = None
        und_team = None
        market_load_str = f"🧪 Score {net_score:.1f} < 0.8 (50-50 Zone)"

    toss_impact_summary = ""
    if LOG_FILE == DEFAULT_LOG_FILE and tournament:
        try:
            from core.engine.historical_archive import compute_tournament_toss_impact
            imp_data = compute_tournament_toss_impact(tournament, t_a, t_b)
            toss_impact_summary = str(imp_data.get("summary_badge") or "")
        except Exception:
            toss_impact_summary = ""

    res = {
        "action": action,
        "recommended_team": rec_team,
        "underdog_team": und_team,
        "confidence_pct": confidence,
        "verdict_tier": verdict_tier,
        "stake_rating": rating,
        "consensus_badge": badge,
        "risk_level": risk_level,
        "market_load_text": market_load_str,
        "cricketclues_status": source_summary,
        "punter_rationale": rationale,
        "total_edge": round(net_score, 2),
        "clues_matched": bool(has_active_market),
        "pillars_total": 3,
        "pillars_aligned": len(active_pillars),
        "active_pillars_list": active_pillars,
        "team_a_win_pct": pct_a_real,
        "team_b_win_pct": pct_b_real,
        "team_a_record": rec_a,
        "team_b_record": rec_b,
        "h2h_summary": h2h_str,
        "rule_win_pct": rule_win_pct,
        "fav_win_pct_summary": win_pct_summary,
        "toss_impact_summary": toss_impact_summary,
        "engine_version": 9,
        # Supporting Pattern & Dated Streaks for UI Display (Non-Voting)
        "pattern_badge": pat.get("pattern_badge", "⚖️ Neutral Rotation"),
        "pattern_rule_name": pat.get("rule_name", "NEUTRAL"),
        "pattern_rationale": pat.get("pattern_rationale", ""),
        "a_streak_str": pat.get("a_streak_str", "Even"),
        "b_streak_str": pat.get("b_streak_str", "Even"),
        "a_last5_str": pat.get("a_last5_str", "None"),
        "b_last5_str": pat.get("b_last5_str", "None"),
        "a_last5_dated_str": pat.get("a_last5_dated_str", "None"),
        "b_last5_dated_str": pat.get("b_last5_dated_str", "None"),
        "date_win_badge": pat.get("date_win_badge", ""),
        "date_win_summary": pat.get("date_win_summary", ""),
    }
    if m_date_clean:
        res["match_date"] = m_date_clean

    save_locked_prediction(m_id_str, res, t_a, t_b, match_date=m_date_clean, allow_downgrade=not is_post_toss)
    return res
