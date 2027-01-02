"""Captain Toss History & MCC Law 13 (Home Flipper vs Visiting Caller) Analytics.

Tracks:
1. Home vs Away role inference under MCC Law 13.4 (Home captain flips coin, Visiting captain calls).
2. Persistent per-captain toss records & streaks across tournaments (`data/captain_registry.json`).
3. Historical venue Flip-vs-Call bias across resolved archive matches.
"""

import json
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data")
REGISTRY_FILE = os.path.join(DATA_DIR, "captain_registry.json")
DEFAULT_REGISTRY_FILE = REGISTRY_FILE
_REG_CACHE: Dict[str, Any] = {"mtime": 0.0, "data": None}

# Team token -> canonical home cities / ground tokens (lowercase)
_HOME_GROUND_TOKENS: Dict[str, Tuple[str, ...]] = {
    # Australia / BBL / WBBL
    "australia": ("melbourne", "sydney", "adelaide", "brisbane", "perth", "hobart", "canberra", "cairns", "darwin"),
    "melbourne stars": ("melbourne", "mcg", "junction oval"),
    "melbourne renegades": ("melbourne", "docklands", "marvel", "geelong"),
    "sydney sixers": ("sydney", "scg", "north sydney"),
    "sydney thunder": ("sydney", "showground", "manuka", "canberra"),
    "perth scorchers": ("perth", "optus", "waca"),
    "brisbane heat": ("brisbane", "gabba", "carrara", "gold coast"),
    "adelaide strikers": ("adelaide", "karen rolton"),
    "hobart hurricanes": ("hobart", "bellerive", "blundstone", "launceston"),
    # India / IPL / WPL
    "india": ("mumbai", "delhi", "kolkata", "chennai", "bengaluru", "bangalore", "hyderabad", "ahmedabad", "mohali", "jaipur", "lucknow", "pune", "nagpur", "rajkot", "guwahati", "dharamsala", "indore", "visakhapatnam", "thiruvananthapuram", "raipur", "ranchi", "cuttack"),
    "mumbai indians": ("mumbai", "wankhede", "brabourne", "dy patil"),
    "chennai super kings": ("chennai", "chepauk", "chidambaram"),
    "royal challengers": ("bengaluru", "bangalore", "chinnaswamy"),
    "kolkata knight riders": ("kolkata", "eden gardens"),
    "sunrisers hyderabad": ("hyderabad", "uppal", "rajiv gandhi"),
    "delhi capitals": ("delhi", "arun jaitley", "kotla", "visakhapatnam"),
    "rajasthan royals": ("jaipur", "sawai mansingh", "guwahati"),
    "punjab kings": ("mohali", "mullanpur", "dharamsala", "chandigarh"),
    "gujarat titans": ("ahmedabad", "narendra modi"),
    "lucknow super giants": ("lucknow", "ekana"),
    # Pakistan / PSL
    "pakistan": ("lahore", "karachi", "rawalpindi", "multan", "peshawar", "faisalabad"),
    "lahore qalandars": ("lahore", "gaddafi"),
    "karachi kings": ("karachi", "national stadium"),
    "islamabad united": ("rawalpindi", "islamabad"),
    "multan sultans": ("multan",),
    "peshawar zalmi": ("peshawar", "rawalpindi"),
    # South Africa / SA20
    "south africa": ("johannesburg", "cape town", "centurion", "durban", "gqeberha", "port elizabeth", "paarl", "bloemfontein", "potchefstroom", "east london"),
    "mi cape town": ("cape town", "newlands"),
    "joburg super kings": ("johannesburg", "wanderers"),
    "pretoria capitals": ("centurion", "supersport"),
    "durban super giants": ("durban", "kingsmead"),
    "sunrisers eastern cape": ("gqeberha", "st george", "port elizabeth"),
    "paarl royals": ("paarl", "boland"),
    # UAE / ILT20
    "united arab emirates": ("dubai", "abu dhabi", "sharjah"),
    "dubai capitals": ("dubai",),
    "abu dhabi knight riders": ("abu dhabi", "zayed"),
    "mi emirates": ("abu dhabi", "zayed"),
    "sharjah warrior": ("sharjah",),
    # Other Test / Associate Nations
    "england": ("london", "lord's", "lords", "oval", "manchester", "birmingham", "edgbaston", "leeds", "headingley", "nottingham", "trent bridge", "southampton", "bristol", "cardiff", "chester-le-street", "taunton"),
    "new zealand": ("auckland", "wellington", "christchurch", "hamilton", "dunedin", "mount maunganui", "napier", "nelson", "queenstown"),
    "wellington": ("wellington", "basin reserve", "sky stadium"),
    "auckland": ("auckland", "eden park"),
    "canterbury": ("christchurch", "hagley oval", "rangiora"),
    "otago": ("dunedin", "university oval", "queenstown"),
    "northern districts": ("hamilton", "seddon park", "mount maunganui", "bay oval"),
    "central stags": ("napier", "new plymouth", "pukekura", "nelson", "mclean park"),
    # Indian Domestic & BPL city anchors
    "andhra": ("visakhapatnam", "vizianagaram", "aca-vdca"),
    "vidarbha": ("nagpur",),
    "karnataka": ("bengaluru", "bangalore", "chinnaswamy", "mysuru"),
    "sylhet": ("sylhet",),
    "chattogram": ("chattogram", "chittagong"),
    "dhaka": ("dhaka", "mirpur"),
    "sri lanka": ("colombo", "kandy", "pallekele", "galle", "dambulla", "hambantota"),
    "bangladesh": ("dhaka", "mirpur", "chattogram", "chittagong", "sylhet", "khulna"),
    "west indies": ("barbados", "bridgetown", "trinidad", "port of spain", "tarouba", "guyana", "providence", "jamaica", "kingston", "antigua", "st lucia", "gros islet", "grenada", "st kitts", "basseterre", "st vincent"),
    "zimbabwe": ("harare", "bulawayo"),
    "ireland": ("dublin", "malahide", "belfast", "stormont", "breda"),
    "scotland": ("edinburgh", "aberdeen", "glasgow"),
    "netherlands": ("amstelveen", "rotterdam", "voorburg", "the hague", "utrecht"),
    "nepal": ("kirtipur", "kathmandu", "pokhara"),
    "oman": ("al amerat", "muscat"),
    "indonesia": ("bali", "udayana", "jakarta", "jimbaran"),
    "malaysia": ("kuala lumpur", "bangi", "kinrara", "selangor"),
    "thailand": ("bangkok", "terdthai", "chiang mai"),
    "hong kong": ("mong kok", "kowloon", "tin kwong"),
    "singapore": ("kallang", "singapore"),
    "namibia": ("windhoek",),
}


def _norm_key(val: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (val or "").lower()).strip()


def _load_registry() -> Dict[str, Any]:
    global _REG_CACHE
    if os.path.exists(REGISTRY_FILE):
        try:
            mt = os.path.getmtime(REGISTRY_FILE)
            if _REG_CACHE["mtime"] == mt and isinstance(_REG_CACHE["data"], dict):
                return _REG_CACHE["data"]
            with open(REGISTRY_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                raw.setdefault("team_captains", {})
                raw.setdefault("match_home_overrides", {})
                raw.setdefault("captain_history", {})
                _REG_CACHE = {"mtime": mt, "data": raw}
                return raw
        except Exception:
            pass
    return {"team_captains": {}, "match_home_overrides": {}, "captain_history": {}}


def _save_registry(reg: Dict[str, Any]) -> None:
    global _REG_CACHE
    try:
        os.makedirs(os.path.dirname(REGISTRY_FILE), exist_ok=True)
        with open(REGISTRY_FILE, "w", encoding="utf-8") as f:
            json.dump(reg, f, indent=2, ensure_ascii=False)
        _REG_CACHE = {"mtime": os.path.getmtime(REGISTRY_FILE), "data": reg}
    except Exception:
        pass


def get_team_captain(team_name: str, tournament: str = "") -> str:
    """Return stored captain name for team (checking tournament-scoped key first, then team key)."""
    reg = _load_registry()
    tc = reg.get("team_captains") or {}
    t_key = _norm_key(team_name)
    tour_key = _norm_key(re.sub(r"\b20\d{2}(?:-\d{2,4})?\b", "", (tournament or "").lower()))
    if tour_key and f"{tour_key}:{t_key}" in tc:
        return str(tc[f"{tour_key}:{t_key}"].get("captain") or "").strip()
    if t_key in tc:
        return str(tc[t_key].get("captain") or "").strip()
    return ""


def save_match_captains_and_home(
    match_id: str,
    team_a: str,
    team_b: str,
    captain_a: str = "",
    captain_b: str = "",
    home_team: str = "",
    tournament: str = "",
) -> None:
    """Save team captains (persisted for future matches in series) and optional Home/Flipper team."""
    reg = _load_registry()
    tc = reg.setdefault("team_captains", {})
    mho = reg.setdefault("match_home_overrides", {})
    tour_key = _norm_key(re.sub(r"\b20\d{2}(?:-\d{2,4})?\b", "", (tournament or "").lower()))
    now_iso = datetime.now().isoformat()

    for t_name, c_name in ((team_a, captain_a), (team_b, captain_b)):
        c_clean = (c_name or "").strip()
        tk = _norm_key(t_name)
        if not tk:
            continue
        if c_clean:
            entry = {"captain": c_clean, "team": t_name, "tournament": tournament, "updated_at": now_iso}
            tc[tk] = entry
            if tour_key:
                tc[f"{tour_key}:{tk}"] = entry

    mid = str(match_id or "").strip()
    if mid:
        if home_team in (team_a, team_b, "NEUTRAL"):
            mho[mid] = home_team
        elif home_team == "AUTO" and mid in mho:
            mho.pop(mid, None)

    _save_registry(reg)


def infer_home_and_away_teams(
    team_a: str,
    team_b: str,
    tournament: str = "",
    venue: str = "",
    match_id: str = "",
) -> Tuple[Optional[str], Optional[str], str]:
    """
    Infer (home_team [Coin Flipper], away_team [Coin Caller], basis_label) under MCC Law 13.4.
    Returns (None, None, reason) on neutral/unknown venues.
    """
    from core.engine.pattern_engine import match_teams

    reg = _load_registry()
    mid = str(match_id or "").strip()
    ov_home = (reg.get("match_home_overrides") or {}).get(mid)
    if ov_home == "NEUTRAL":
        return None, None, "Neutral Venue (Manual)"
    if ov_home:
        if match_teams(ov_home, team_a):
            return team_a, team_b, "Manual Home Setup"
        if match_teams(ov_home, team_b):
            return team_b, team_a, "Manual Home Setup"

    t_low = (tournament or "").lower()
    # 1. Explicit bilateral tour naming: "<Visitor> tour of <Host>"
    m_tour = re.search(r"(.+?)\s+tour\s+of\s+([a-z\s]+?)(?:\s+20\d{2}|,|$)", t_low)
    if m_tour:
        host_txt = m_tour.group(2).strip()
        if host_txt:
            a_is_host = (host_txt in team_a.lower()) or match_teams(host_txt, team_a)
            b_is_host = (host_txt in team_b.lower()) or match_teams(host_txt, team_b)
            if a_is_host and not b_is_host:
                return team_a, team_b, f"Tour Host ({team_a})"
            if b_is_host and not a_is_host:
                return team_b, team_a, f"Tour Host ({team_b})"

    # 2. Global ICC/ACC multi-nation neutral tournaments -> Neutral unless explicit venue match
    v_low = (venue or "").lower()
    if any(k in t_low for k in ("world cup", "champions trophy", "asia cup", "tri-series")) and not v_low:
        return None, None, "Multi-Nation Event"

    # 3. Venue / City ground matching against known team home cities
    if v_low and v_low not in ("international ground", "international stadium", "cricket ground", "tbd"):
        def _team_matches_venue(team_nm: str) -> bool:
            tl = (team_nm or "").lower()
            for base_tok, cities in _HOME_GROUND_TOKENS.items():
                if base_tok in tl:
                    if any(c in v_low for c in cities):
                        return True
            return False

        a_home = _team_matches_venue(team_a)
        b_home = _team_matches_venue(team_b)
        if a_home and not b_home:
            return team_a, team_b, f"Home Venue ({venue.split(',')[0].strip()})"
        if b_home and not a_home:
            return team_b, team_a, f"Home Venue ({venue.split(',')[0].strip()})"

    return None, None, "Neutral / Venue Unspecified"


def get_captain_toss_stats(captain_name: str) -> Dict[str, Any]:
    """Return recorded toss win/loss stats and recent dated form for a captain."""
    ck = _norm_key(captain_name)
    if not ck:
        return {"wins": 0, "total": 0, "win_pct": 50.0, "summary": "Not Set", "recent": ""}
    reg = _load_registry()
    hist = (reg.get("captain_history") or {}).get(ck) or []
    if not hist:
        return {"wins": 0, "total": 0, "win_pct": 50.0, "summary": "0/0 (New)", "recent": ""}
    wins = sum(1 for h in hist if h.get("won"))
    tot = len(hist)
    pct = round(100.0 * wins / tot, 1)
    recent_toks = [("W" if h.get("won") else "L") for h in hist[-5:]]
    return {
        "wins": wins,
        "total": tot,
        "win_pct": pct,
        "summary": f"{wins}/{tot} ({pct:.0f}%)",
        "recent": "-".join(recent_toks),
    }


def record_captain_toss_outcome(
    match_id: str,
    team_a: str,
    team_b: str,
    actual_winner: str,
    tournament: str = "",
    venue: str = "",
    match_date: str = "",
) -> None:
    """If captains are registered for this match/teams, record their Win/Loss & Flip/Call role."""
    from core.engine.pattern_engine import match_teams

    cap_a = get_team_captain(team_a, tournament)
    cap_b = get_team_captain(team_b, tournament)
    if not cap_a and not cap_b:
        return

    home_t, away_t, _ = infer_home_and_away_teams(team_a, team_b, tournament, venue, match_id)
    win_a = match_teams(team_a, actual_winner)
    win_b = (not win_a) and match_teams(team_b, actual_winner)
    if not win_a and not win_b:
        return

    reg = _load_registry()
    ch = reg.setdefault("captain_history", {})
    mid_s = str(match_id or "").strip()
    d_s = str(match_date or "").split("T")[0].strip()

    for t_nm, c_nm, won_flag in ((team_a, cap_a, win_a), (team_b, cap_b, win_b)):
        ck = _norm_key(c_nm)
        if not ck:
            continue
        arr = ch.setdefault(ck, [])
        # Deduplicate by match_id + team or date + team
        if any((mid_s and e.get("match_id") == mid_s) or (d_s and e.get("date") == d_s and e.get("team") == t_nm) for e in arr):
            continue
        role = "FLIP" if (home_t and match_teams(home_t, t_nm)) else ("CALL" if (away_t and match_teams(away_t, t_nm)) else "UNKNOWN")
        arr.append({
            "match_id": mid_s,
            "date": d_s,
            "team": t_nm,
            "captain": c_nm,
            "won": bool(won_flag),
            "role": role,
            "tournament": tournament,
        })
    _save_registry(reg)


def evaluate_captain_and_law13(
    team_a: str,
    team_b: str,
    tournament: str = "",
    venue: str = "",
    match_id: str = "",
) -> Dict[str, Any]:
    """Return full MCC Law 13 Flip-vs-Call roles, registered captain stats, and edge note."""
    home_t, away_t, basis = infer_home_and_away_teams(team_a, team_b, tournament, venue, match_id)
    if home_t == team_a:
        role_a = "🪙 Flipper (Home)"
        role_b = "🗣️ Caller (Away)"
    elif home_t == team_b:
        role_a = "🗣️ Caller (Away)"
        role_b = "🪙 Flipper (Home)"
    else:
        role_a = "⚖️ Neutral Role"
        role_b = "⚖️ Neutral Role"

    cap_a = get_team_captain(team_a, tournament)
    cap_b = get_team_captain(team_b, tournament)
    st_a = get_captain_toss_stats(cap_a)
    st_b = get_captain_toss_stats(cap_b)

    cap_edge_note = ""
    if cap_a and cap_b and st_a["total"] >= 3 and st_b["total"] >= 3:
        diff = st_a["win_pct"] - st_b["win_pct"]
        if diff >= 15.0:
            cap_edge_note = f"🧢 Captain Edge: {cap_a} ({st_a['summary']})"
        elif diff <= -15.0:
            cap_edge_note = f"🧢 Captain Edge: {cap_b} ({st_b['summary']})"

    return {
        "home_team": home_t,
        "away_team": away_t,
        "is_neutral": home_t is None,
        "basis": basis,
        "role_a": role_a,
        "role_b": role_b,
        "captain_a": cap_a,
        "captain_b": cap_b,
        "captain_a_stats": st_a,
        "captain_b_stats": st_b,
        "captain_edge_note": cap_edge_note,
    }
