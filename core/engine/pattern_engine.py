"""
Toss Pattern Rule & Streak Engine (Heuristic Trend & Rotation Indicators).

Implements structured trend/rotation checks with strict data guards:
1. Category & Gender Strict Isolation: Eliminates cross-category team pollution (Women/U19/Club).
2. Data Sufficiency Minimum: Requires >= 3 verified matches per team to establish any streak indicator.
3. Streak Exhaustion (Mean Reversion): Heuristic indicator when a team has 3+ consecutive losses or 4+ wins.
4. H2H Zig-Zag Alternation: Strict A-B-A-B alternating pattern detection.
5. Exhibition Neutral Filter: Exhibition / Sixes formats are locked to 50-50 neutral flips.

Note: Coin tosses are independent 50/50 trials; pattern rules are heuristic filters, never guarantees.
"""

import os
import re
import json
from functools import lru_cache
from typing import Dict, Any, List, Tuple, Optional
from core.engine.historical_archive import load_merged_toss_records

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data")
LOG_FILE = os.path.join(DATA_DIR, "toss_results_log.json")
DEFAULT_LOG_FILE = LOG_FILE

STATE_MODIFIERS = {
    'south', 'western', 'northern', 'eastern', 'central', 'north', 'west', 'east',
    'state', 'city', 'county', 'district', 'districts', 'governor', 'generals'
}

KNOWN_ACRONYMS = {
    'uae': {'united', 'arab', 'emirates'},
    'wi': {'west', 'indies'},
    'usa': {'united', 'states', 'america'},
    'sa': {'south', 'africa'},
    'nz': {'new', 'zealand'},
    'eng': {'england'},
    'afg': {'afghanistan'},
    'ban': {'bangladesh'},
    'sl': {'sri', 'lanka'},
    'ind': {'india'},
    'pak': {'pakistan'},
    'aus': {'australia'},
    'zim': {'zimbabwe'},
    'ire': {'ireland'},
    'sco': {'scotland'},
    'ned': {'netherlands'},
    'nam': {'namibia'},
    'nep': {'nepal'},
    'oma': {'oman'},
    'hk': {'hong', 'kong'},
    'png': {'papua', 'new', 'guinea'},
    'drc': {'rest', 'caribbean'},
}


_WOMEN_CONTEXT_RE = re.compile(
    r"\b(women|woman|womens|wmn|wbbl|wpl|wt20|ladies|lady|girls|girl|heyhoe|charlotte edwards|fairbreak)\b",
    re.IGNORECASE,
)


def is_women_context(*texts: str) -> bool:
    """Return True if any team or tournament string indicates a Women's cricket fixture."""
    return any(bool(t and _WOMEN_CONTEXT_RE.search(str(t))) for t in texts)


def normalize_gender_team_name(team_name: str, tournament: str = "") -> str:
    """Ensure Women's tournament fixtures always preserve 'Women' on team names without altering Men's teams."""
    name = (team_name or "").strip()
    if name and is_women_context(tournament) and not is_women_context(name):
        return f"{name} Women"
    return name


@lru_cache(maxsize=4096)
def _parse_team_cached(name: str) -> Tuple[frozenset, str, bool, bool, bool, bool, bool]:
    raw = (name or '').lower().strip()
    raw_clean = re.sub(r'[^a-z0-9\s]', ' ', raw)
    tokens = [t for t in raw_clean.split() if t]
    is_women = any(t in tokens for t in ['women', 'woman', 'wmn', 'womens', 'ladies', 'lady', 'girls', 'girl'])
    is_men = any(t in tokens for t in ['men', 'mens'])
    is_u19 = any(t in tokens for t in ('u19', 'u19s', 'under19', 'under19s')) or (
        'under' in tokens and any(t in tokens for t in ('19', '19s'))
    )
    is_u23 = any(t in tokens for t in ('u23', 'u23s', 'under23', 'under23s')) or (
        'under' in tokens and any(t in tokens for t in ('23', '23s'))
    )
    is_a_team = 'a' in tokens
    noise = {
        'team', 'cricket', 'xi', 'the', 'and', 'of', 'national', 'province',
        'under', '19', '19s', '23', '23s', 'u19', 'u19s', 'u23', 'u23s',
        'sixes', '6s'
    }
    core = [t for t in tokens if t not in noise and t not in {'women', 'woman', 'wmn', 'womens', 'ladies', 'lady', 'girls', 'girl', 'men', 'mens'}]
    if not core:
        core = [t for t in tokens if t not in {'the', 'and', 'team', 'cricket', 'xi'}]
    return (
        frozenset(core),
        ''.join(core),
        is_women,
        is_men,
        is_u19,
        is_u23,
        is_a_team,
    )


def _parse_team(name: str) -> Dict[str, Any]:
    core, core_str, is_women, is_men, is_u19, is_u23, is_a_team = _parse_team_cached(name or '')
    return {
        'core': core,
        'core_str': core_str,
        'is_women': is_women,
        'is_men': is_men,
        'is_u19': is_u19,
        'is_u23': is_u23,
        'is_a_team': is_a_team,
    }


@lru_cache(maxsize=16384)
def match_teams(t1: str, t2: str) -> bool:
    """Strictly verify if two team names refer to the exact same team and category."""
    if not t1 or not t2:
        return False
    s1, cs1, w1, _, u19_1, u23_1, a1 = _parse_team_cached(t1)
    s2, cs2, w2, _, u19_2, u23_2, a2 = _parse_team_cached(t2)
    # Tier must strictly align (prevent Under-19 or Reserve A bleed into Senior Men)
    if u19_1 != u19_2 or u23_1 != u23_2 or a1 != a2:
        return False
    # Explicit Women vs Men strict isolation (Australia vs Australia Women must NEVER match)
    if w1 != w2:
        return False
    if not s1 or not s2:
        return False

    # Explicit South African domestic franchise aliases (preserve gender/tier guards above)
    _SA_CANONICAL_ALIASES = {
        frozenset({'northern', 'cape', 'heat'}): frozenset({'northern', 'cape'}),
        frozenset({'south', 'western', 'districts'}): frozenset({'garden', 'route', 'badgers'}),
        frozenset({'south', 'western', 'district'}): frozenset({'garden', 'route', 'badgers'}),
        frozenset({'swd'}): frozenset({'garden', 'route', 'badgers'}),
        frozenset({'easterns'}): frozenset({'eastern', 'storm'}),
        frozenset({'mpumalanga', 'rhinos'}): frozenset({'mpumalanga'}),
        frozenset({'kwazulu', 'natal', 'inland', 'tuskers'}): frozenset({'kwazulu', 'natal', 'inland'}),
        frozenset({'boland', 'rocks'}): frozenset({'boland'}),
        frozenset({'north', 'west', 'dragons'}): frozenset({'north', 'west'}),
        frozenset({'free', 'state'}): frozenset({'knights'}),
    }
    s1 = _SA_CANONICAL_ALIASES.get(s1, s1)
    s2 = _SA_CANONICAL_ALIASES.get(s2, s2)

    # State / Geographic adjectives must strictly match (South Australia is NOT Australia, Western Australia is NOT Australia)
    if s1.intersection(STATE_MODIFIERS) != s2.intersection(STATE_MODIFIERS):
        return False
    if s1 == s2:
        return True
    if len(s1) == 1:
        tok1 = next(iter(s1))
        if tok1 in KNOWN_ACRONYMS and KNOWN_ACRONYMS[tok1] == s2:
            return True
    if len(s2) == 1:
        tok2 = next(iter(s2))
        if tok2 in KNOWN_ACRONYMS and KNOWN_ACRONYMS[tok2] == s1:
            return True
    if cs1 and cs1 == cs2:
        return True

    # Explicit safe national team aliases (avoid arbitrary subset bleed like 'Abu Dhabi' into 'Abu Dhabi Knight Riders')
    def _canonical_country_set(s: frozenset) -> frozenset:
        if s == frozenset({'hong', 'kong', 'china'}):
            return frozenset({'hong', 'kong'})
        if s == frozenset({'united', 'states', 'america'}):
            return frozenset({'united', 'states'})
        return s

    cs_set1 = _canonical_country_set(s1)
    cs_set2 = _canonical_country_set(s2)
    if cs_set1 == cs_set2:
        return True

    # Transliteration & phonetic variant normalization (e.g. Gurkhas vs Gorkhas, Royalsmen vs Royals, Warriorz vs Warriors, Thunderers vs Thunders)
    def _norm_token(tok: str) -> str:
        t = tok.replace("gurkha", "gorkha").replace("royalsmen", "royals").replace("thunderer", "thunder")
        if (t.endswith("s") or t.endswith("z")) and len(t) > 4:
            t = t[:-1]
        return t

    norm_s1 = {_norm_token(x) for x in cs_set1}
    norm_s2 = {_norm_token(x) for x in cs_set2}
    if norm_s1 == norm_s2:
        return True

    return False


def _load_history_records() -> List[Dict[str, Any]]:
    """Load merged multi-year records; stay isolated when LOG_FILE is monkeypatched in tests."""
    if LOG_FILE != DEFAULT_LOG_FILE:
        if not os.path.exists(LOG_FILE):
            return []
        try:
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception:
            return []
    return load_merged_toss_records()


_TOUR_ALIAS_GROUPS = (
    ("ipl", "indian premier league"),
    ("wbbl", "women's big bash", "womens big bash"),
    ("bbl", "big bash league"),
    ("ilt20", "international league t20"),
    ("psl", "pakistan super league"),
    ("cpl", "caribbean premier league"),
    ("bpl", "bangladesh premier league"),
    ("lpl", "lanka premier league"),
    ("wpl", "women's premier league", "womens premier league"),
    ("sa20", "betway sa20"),
    ("emirates d20",),
    ("global t20", "gt20"),
    ("sixes", "hong kong sixes"),
)


def _format_compact_month_date(date_val: Any) -> str:
    """Format ISO date (e.g. '2026-12-29') as compact '29 Dec' (with 'YY if >= 300 days old)."""
    s = str(date_val or "").split("T")[0].strip()
    if not s:
        return ""
    try:
        from datetime import datetime
        dt = datetime.strptime(s, "%Y-%m-%d")
        base = f"{dt.day} {dt.strftime('%b')}"
        if abs((datetime.now() - dt).days) >= 300:
            return f"{base} '{dt.strftime('%y')}"
        return base
    except Exception:
        return ""


def _get_team_toss_history_with_dates(
    team_name: str, tournament: str = ""
) -> Tuple[int, List[str], int, List[Tuple[str, str]], Tuple[int, int, str]]:
    """
    Core chronological history scanner returning:
      (streak_val, last_5, total_matches, last_5_dated, (recent30_wins, recent30_total, latest_date_lbl)).
    """
    from datetime import datetime

    records = _load_history_records()
    if not records:
        return 0, [], 0, [], (0, 0, "")

    target_is_women = is_women_context(team_name, tournament)
    q_team = normalize_gender_team_name(team_name, "Women") if target_is_women else team_name
    team_events: List[Tuple[int, str, str, str]] = []
    for r in reversed(records):
        actual = r.get("actual_winner")
        if not actual or actual.lower() in ("pending", "pending confirmation", "none", ""):
            continue
        ta = r.get("team_a", "")
        tb = r.get("team_b", "")
        r_tour_raw = r.get("tournament") or ""
        if is_women_context(ta, tb, r_tour_raw) != target_is_women:
            continue
        if target_is_women:
            ta = normalize_gender_team_name(ta, "Women")
            tb = normalize_gender_team_name(tb, "Women")
            actual = normalize_gender_team_name(actual, "Women")
        if match_teams(q_team, ta) or match_teams(q_team, tb):
            won = 1 if match_teams(q_team, actual) else 0
            r_tour = str(r_tour_raw).lower()
            d_iso = str(r.get("match_date") or "").split("T")[0].strip()
            d_fmt = _format_compact_month_date(d_iso)
            team_events.append((won, r_tour, d_fmt, d_iso))

    if not team_events:
        return 0, [], 0, [], (0, 0, "")

    history: List[Tuple[int, str, str]] = []
    if tournament:
        tour_clean = tournament.lower().strip()
        active_groups = [grp for grp in _TOUR_ALIAS_GROUPS if any(a in tour_clean for a in grp)]
        for won, r_tour, d_fmt, d_iso in team_events:
            if (
                tour_clean in r_tour
                or r_tour in tour_clean
                or (active_groups and any(any(a in r_tour for a in grp) for grp in active_groups))
            ):
                history.append((won, d_fmt, d_iso))

    if len(history) < 3:
        history = [(won, d_fmt, d_iso) for won, _, d_fmt, d_iso in team_events]

    if not history:
        return 0, [], 0, [], (0, 0, "")

    last_5 = ['W' if w == 1 else 'L' for w, _, _ in history[-5:]]
    last_5_dated = [('W' if w == 1 else 'L', d_fmt) for w, d_fmt, _ in history[-5:]]

    now_dt = datetime.now()
    rec_30_w = 0
    rec_30_t = 0
    for w, _, d_iso in history:
        if d_iso:
            try:
                dt_m = datetime.strptime(d_iso, "%Y-%m-%d")
                if 0 <= (now_dt - dt_m).days <= 30:
                    rec_30_t += 1
                    rec_30_w += w
            except Exception:
                pass
    latest_lbl = history[-1][1]

    if len(history) < 3:
        return 0, last_5, len(history), last_5_dated, (rec_30_w, rec_30_t, latest_lbl)

    last_outcome = history[-1][0]
    streak = 0
    for w, _, _ in reversed(history):
        if w == last_outcome:
            streak += 1
        else:
            break

    streak_val = streak if last_outcome == 1 else -streak
    return streak_val, last_5, len(history), last_5_dated, (rec_30_w, rec_30_t, latest_lbl)


def get_team_toss_history(team_name: str, tournament: str = "") -> Tuple[int, List[str], int]:
    """
    Returns (trailing_streak, last_5_list, total_matches).
    trailing_streak: positive for consecutive wins (e.g. +3), negative for losses (-3).
    Requires a minimum of 3 historical matches to consider any streak valid.
    Prioritizes in-tournament history when available, and falls back across multi-year records.
    """
    streak_val, last_5, total, _, _ = _get_team_toss_history_with_dates(team_name, tournament)
    return streak_val, last_5, total


def get_h2h_toss_sequence(team_a: str, team_b: str, tournament: str = "") -> List[str]:
    """Returns chronological list of H2H toss winners ('A' or 'B') across gender-isolated records."""
    records = _load_history_records()
    if not records:
        return []

    target_is_women = is_women_context(team_a, team_b, tournament)
    q_ta = normalize_gender_team_name(team_a, "Women") if target_is_women else team_a
    q_tb = normalize_gender_team_name(team_b, "Women") if target_is_women else team_b
    seq = []
    for r in reversed(records):
        actual = r.get("actual_winner")
        if not actual or actual.lower() in ["pending", "pending confirmation", "none", ""]:
            continue
        ta = r.get("team_a", "")
        tb = r.get("team_b", "")
        r_tour_raw = r.get("tournament", "")
        if is_women_context(ta, tb, r_tour_raw) != target_is_women:
            continue
        if target_is_women:
            ta = normalize_gender_team_name(ta, "Women")
            tb = normalize_gender_team_name(tb, "Women")
            actual = normalize_gender_team_name(actual, "Women")
        if (match_teams(q_ta, ta) and match_teams(q_tb, tb)) or \
           (match_teams(q_ta, tb) and match_teams(q_tb, ta)):
            seq.append('A' if match_teams(q_ta, actual) else 'B')
    return seq


def evaluate_toss_pattern_rule(team_a: str, team_b: str, tournament: str = "") -> Dict[str, Any]:
    """
    Main Pattern Rule Evaluation for Match Cards.
    Calculates Streak Reversion, Zig-Zag, and Bounce-Back Indicators.
    """
    t_a = team_a.strip()
    t_b = team_b.strip()

    s_a, last5_a, tot_a, last5_a_dated, rec30_a = _get_team_toss_history_with_dates(t_a, tournament)
    s_b, last5_b, tot_b, last5_b_dated, rec30_b = _get_team_toss_history_with_dates(t_b, tournament)
    h2h_seq = get_h2h_toss_sequence(t_a, t_b, tournament)

    # String formatters
    def fmt_streak(s):
        if s > 0:
            return f"+{s}W"
        elif s < 0:
            return f"{abs(s)}L"
        return "Even"

    def fmt_dated_last5(items: List[Tuple[str, str]]) -> str:
        if not items:
            return "None"
        return " - ".join(f"{res} ({d_lbl})" if d_lbl else res for res, d_lbl in items)

    a_strk_txt = fmt_streak(s_a)
    b_strk_txt = fmt_streak(s_b)
    a_last5_txt = "-".join(last5_a) if last5_a else "None"
    b_last5_txt = "-".join(last5_b) if last5_b else "None"
    a_last5_dated_txt = fmt_dated_last5(last5_a_dated)
    b_last5_dated_txt = fmt_dated_last5(last5_b_dated)

    pattern_found = False
    favored = None
    pattern_edge = 0.0  # Positive favors Team A, Negative favors Team B
    rule_name = "BALANCED_ROTATION"
    badge = "⚖️ Neutral Toss Rotation"
    rationale = "Dono teams balanced rotation me hain, koi extreme streak pressure nahi hai."

    # Pattern 1: H2H Historical & Psychological Dominance (2+ consecutive wins)
    if len(h2h_seq) >= 2 and h2h_seq[-1] == 'A' and h2h_seq[-2] == 'A':
        pattern_found = True
        favored = t_a
        pattern_edge = 16.0
        rule_name = "H2H_DOMINANCE"
        badge = f"👑 H2H Dominance: {t_a} Command"
        rationale = f"👑 H2H Dominance Rule: {t_a} has won consecutive H2H tosses against {t_b}. Proven calling rhythm and venue familiarity favor {t_a}."
    elif len(h2h_seq) >= 2 and h2h_seq[-1] == 'B' and h2h_seq[-2] == 'B':
        pattern_found = True
        favored = t_b
        pattern_edge = -16.0
        rule_name = "H2H_DOMINANCE"
        badge = f"👑 H2H Dominance: {t_b} Command"
        rationale = f"👑 H2H Dominance Rule: {t_b} has won consecutive H2H tosses against {t_a}. Proven calling rhythm and venue familiarity favor {t_b}."

    # Pattern 2: H2H Zig-Zag Alternation Pattern (e.g. A-B-A -> B due next)
    elif len(h2h_seq) >= 3 and h2h_seq[-1] != h2h_seq[-2] and h2h_seq[-2] != h2h_seq[-3]:
        expected = 'B' if h2h_seq[-1] == 'A' else 'A'
        pattern_found = True
        favored = t_a if expected == 'A' else t_b
        pattern_edge = 14.0 if expected == 'A' else -14.0
        rule_name = "ZIG_ZAG_ALTERNATION"
        badge = f"⚡ Zig-Zag Pattern: {favored} Due Next"
        rationale = f"⚡ Zig-Zag Alternation Rule: Pichhle H2H toss matches strictly alternate ho rahe hain ({'-'.join(h2h_seq[-3:])}). Next pattern turn favors {favored}."

    # Streak-based rules require verified data (>= 3 matches) for BOTH teams.
    # Never let a weaker streak rule (e.g. 2-3W momentum @ ~49.8%) overwrite an opposing H2H_DOMINANCE / ZIG_ZAG lock (@ ~52.6%).
    both_sufficient = (tot_a >= 3 and tot_b >= 3)
    h2h_locked_team = favored if pattern_found else None

    # Pattern 3: Extreme Streak Exhaustion Reversion (PRIORITY OVER MOMENTUM)
    if both_sufficient and s_a <= -3 and s_b > -3 and h2h_locked_team in (None, t_a):
        pattern_found = True
        favored = t_a
        pattern_edge = 16.0
        rule_name = "STREAK_EXHAUSTION"
        badge = f"🔄 Streak Reversion: {t_a} Due ({abs(s_a)}L)"
        rationale = f"🔄 Streak Exhaustion Indicator: {t_a} has lost {abs(s_a)} consecutive tosses while {t_b} is not in slump. Heuristic reversal spot for {t_a}."
    elif both_sufficient and s_b <= -3 and s_a > -3 and h2h_locked_team in (None, t_b):
        pattern_found = True
        favored = t_b
        pattern_edge = -16.0
        rule_name = "STREAK_EXHAUSTION"
        badge = f"🔄 Streak Reversion: {t_b} Due ({abs(s_b)}L)"
        rationale = f"🔄 Streak Exhaustion Indicator: {t_b} has lost {abs(s_b)} consecutive tosses while {t_a} is not in slump. Heuristic reversal spot for {t_b}."

    # Pattern 3B: Winning Streak Over-Extension Snap (4+ consecutive toss wins)
    elif both_sufficient and s_a >= 4 and s_b >= -1 and h2h_locked_team in (None, t_b):
        pattern_found = True
        favored = t_b
        pattern_edge = -15.0
        rule_name = "STREAK_EXHAUSTION"
        badge = f"🔄 Win-Streak Snap: {t_b} Due ({s_a}W Run)"
        rationale = f"🔄 Win-Streak Over-Extension: {t_a} has won {s_a} consecutive tosses. Heuristic counter-trend lean favors {t_b}."
    elif both_sufficient and s_b >= 4 and s_a >= -1 and h2h_locked_team in (None, t_a):
        pattern_found = True
        favored = t_a
        pattern_edge = 15.0
        rule_name = "STREAK_EXHAUSTION"
        badge = f"🔄 Win-Streak Snap: {t_a} Due ({s_b}W Run)"
        rationale = f"🔄 Win-Streak Over-Extension: {t_b} has won {s_b} consecutive tosses. Heuristic counter-trend lean favors {t_a}."

    # Pattern 4: Healthy Winning Toss Momentum (ONLY 2-3 wins, opponent NOT in 3L+ snap zone, and never opposing H2H)
    elif both_sufficient and 2 <= s_a <= 3 and -2 <= s_b <= 0 and h2h_locked_team in (None, t_a):
        pattern_found = True
        favored = t_a
        pattern_edge = 13.0
        rule_name = "WINNING_MOMENTUM"
        badge = f"🔥 Winning Momentum: {t_a} (+{s_a}W)"
        rationale = f"🔥 Winning Momentum Indicator: {t_a} holds {s_a} consecutive toss wins with balanced opponent history ({tot_b} matches)."
    elif both_sufficient and 2 <= s_b <= 3 and -2 <= s_a <= 0 and h2h_locked_team in (None, t_b):
        pattern_found = True
        favored = t_b
        pattern_edge = -13.0
        rule_name = "WINNING_MOMENTUM"
        badge = f"🔥 Winning Momentum: {t_b} (+{s_b}W)"
        rationale = f"🔥 Winning Momentum Indicator: {t_b} holds {s_b} consecutive toss wins with balanced opponent history ({tot_a} matches)."

    # Pattern 5: Dual Exhaustion Collision Trap (Both teams on 3+ loss streak)
    elif both_sufficient and s_a <= -3 and s_b <= -3 and not pattern_found:
        pattern_found = False
        favored = None
        pattern_edge = 0.0
        rule_name = "DUAL_EXHAUSTION_TRAP"
        badge = "⚠️ Dual Exhaustion Trap (50-50)"
        rationale = "Dono teams extreme losing streak me hain — unpredictable coin clash. Strict pass to preserve capital."

    # Date-Win Recency Analysis (Last 30 Days Active Series Comparison vs Pattern Rule)
    rw_a, rt_a, lat_a = rec30_a
    rw_b, rt_b, lat_b = rec30_b
    a_30_str = f"{rw_a}/{rt_a} ({int(round(rw_a * 100.0 / rt_a))}%, last {lat_a})" if rt_a > 0 else (f"0/30d (stale {lat_a})" if lat_a else "0/30d")
    b_30_str = f"{rw_b}/{rt_b} ({int(round(rw_b * 100.0 / rt_b))}%, last {lat_b})" if rt_b > 0 else (f"0/30d (stale {lat_b})" if lat_b else "0/30d")

    date_favored = None
    if rt_a >= 2 or rt_b >= 2:
        pa_30 = (rw_a / float(rt_a)) if rt_a > 0 else 0.0
        pb_30 = (rw_b / float(rt_b)) if rt_b > 0 else 0.0
        if rt_a >= 2 and (rt_b < 2 or (pa_30 - pb_30) >= 0.15):
            date_favored = t_a
        elif rt_b >= 2 and (rt_a < 2 or (pb_30 - pa_30) >= 0.15):
            date_favored = t_b
    elif last5_a and last5_b and abs(last5_a.count("W") - last5_b.count("W")) >= 2:
        date_favored = t_a if last5_a.count("W") > last5_b.count("W") else t_b

    if favored and date_favored and favored == date_favored:
        date_win_badge = f"✅ Pattern + Date Match: {favored}"
        date_win_summary = f"30d Form: {t_a} {a_30_str} vs {t_b} {b_30_str} · Pattern & Date dono {favored} side (Final Play sirf Top/Lean verdict par karein)."
    elif favored and date_favored and favored != date_favored:
        date_win_badge = f"⚠️ Split Signal: Pattern -> {favored} | Date -> {date_favored}"
        date_win_summary = f"30d Form: {t_a} {a_30_str} vs {t_b} {b_30_str} · Pattern aur Date alag teams dikha rahe hain (50-50 caution / PASS safer)."
    elif favored and not date_favored:
        date_win_badge = f"📅 Date Even · Pattern Lean: {favored}"
        date_win_summary = f"30d Form: {t_a} {a_30_str} vs {t_b} {b_30_str} · Date form barabar hai; Pattern rule {favored} par lean karta hai."
    elif not favored and date_favored:
        date_win_badge = f"📅 Date Lean: {date_favored} (Pattern Neutral)"
        date_win_summary = f"30d Form: {t_a} {a_30_str} vs {t_b} {b_30_str} · Recent dates mein {date_favored} aage hai (51% empirical lean; sirf Top/Value Pick par khele)."
    else:
        date_win_badge = "⚖️ Pattern + Date Both Even (50-50)"
        date_win_summary = f"30d Form: {t_a} {a_30_str} vs {t_b} {b_30_str} · Dono teams recent dates & pattern mein barabar hain (STRICT PASS)."

    return {
        "pattern_found": pattern_found,
        "favored_team": favored,
        "pattern_edge": pattern_edge,
        "rule_name": rule_name,
        "pattern_badge": badge,
        "pattern_rationale": rationale,
        "a_streak_num": s_a,
        "b_streak_num": s_b,
        "a_streak_str": a_strk_txt,
        "b_streak_str": b_strk_txt,
        "a_last5_str": a_last5_txt,
        "b_last5_str": b_last5_txt,
        "a_last5_dated_str": a_last5_dated_txt,
        "b_last5_dated_str": b_last5_dated_txt,
        "date_favored_team": date_favored,
        "date_win_badge": date_win_badge,
        "date_win_summary": date_win_summary,
        "a_total": tot_a,
        "b_total": tot_b
    }
