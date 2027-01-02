"""GamingHelperOnline Provider & VIP Punter Match Synchronizer.

Integrates directly with https://gaminghelperonline.com/live-bets API:
- Endpoint: https://gaminglive.gaminghelperonline.com/api/live-bet
- Authentication: https://gaminglive.gaminghelperonline.com/api/users/login (phone, password)
- Extracts live match list, start time, expected toss time
- Runs VIP Punter Toss Engine (Play / Skip verdict)
"""

import os
import re
import html
import time
import json
import hashlib
import ssl
import urllib.request
import urllib.error
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional

from core.timezone import now_ist, format_ist
from core.providers.toss_load_provider import (
    batch_lock_persistence,
    compute_multi_source_toss_load,
    get_locked_prediction,
    sync_final_verdicts_to_locks,
)

# Robust unverified SSL context to prevent certificate handshake errors on any cloud OS
_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

SESSION_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "gaming_helper_session.json")
DEFAULT_SESSION_FILE = SESSION_FILE
CACHE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "gaming_helper_matches.json")
API_BASE = "https://gaminglive.gaminghelperonline.com/api"

# Default verified user credentials & fallback active session token
DEFAULT_PHONE = "7028163937"
DEFAULT_PASS = "Jayshri@0411"
DEFAULT_TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6MTU5MTQsImlhdCI6MTc5NTUzNDMwOSwiZXhwIjoxNzk4MTI2MzA5fQ.0JjHpt4SQh9Zu7bhk9gbFsgOxTL7cjY0GvIMjAg2Ifo"
DEFAULT_CHALLENGE = "bb459408392e499b78e8749856b484ae5de88ed8ae0257a06598fb93f917b577"
_INVALIDATED_TOKENS: set = set()
_CLOUD_GH_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}


def _resolve_live_venue(raw_addr: Any, team_a: str, team_b: str, match_date: str = "") -> str:
    """Use meaningful API venue when provided; otherwise auto-enrich from Cricbuzz schedule."""
    raw = str(raw_addr or "").strip()
    r_low = raw.lower()
    placeholders = {"", "gv", "tbd", "n/a", "international ground", "international stadium", "cricket ground"}
    if len(raw) >= 5 and r_low not in placeholders:
        return raw
    try:
        from core.providers.cricbuzz_toss_provider import lookup_cricbuzz_venue
        enriched = lookup_cricbuzz_venue(team_a, team_b, match_date=match_date)
        if enriched:
            return enriched
    except Exception:
        pass
    return raw or "International Ground"


def _decode_jwt_claims(token: str) -> Dict[str, Any]:
    """Decode JWT payload claims safely without external dependencies."""
    try:
        parts = str(token or "").strip().split(".")
        if len(parts) != 3 or not parts[1]:
            return {}
        pad = "=" * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(parts[1] + pad)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_jwt_expired(token: str, skew_seconds: int = 30) -> bool:
    """Return True only if token is a valid JWT whose exp timestamp has already passed."""
    claims = _decode_jwt_claims(token)
    exp = claims.get("exp")
    if isinstance(exp, (int, float)):
        return time.time() >= (float(exp) - skew_seconds)
    return False


def _mark_token_invalid(bad_token: Optional[str]) -> None:
    """Blacklist a server-rejected token so background reruns never retry it or loop."""
    global _MEM_GH_CACHE
    _MEM_GH_CACHE["timestamp"] = 0
    _MEM_GH_CACHE["res"] = None
    if bad_token:
        _INVALIDATED_TOKENS.add(str(bad_token).strip())
    try:
        import streamlit as st
        if st.session_state.get("gh_active_token") == bad_token:
            st.session_state.pop("gh_active_token", None)
    except Exception:
        pass
    if bad_token and os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if isinstance(existing, dict) and existing.get("token") == bad_token:
                existing["token"] = ""
                existing["updated_at"] = datetime.now().isoformat()
                with open(SESSION_FILE, "w", encoding="utf-8") as f:
                    json.dump(existing, f, indent=2)
        except Exception:
            pass
    if SESSION_FILE == DEFAULT_SESSION_FILE:
        try:
            from core.database.cloud_store import cloud_save_gh_session, is_cloud_db_enabled
            if is_cloud_db_enabled() and _CLOUD_GH_CACHE.get("data") and _CLOUD_GH_CACHE["data"].get("token") == bad_token:
                _CLOUD_GH_CACHE["data"] = None
                _CLOUD_GH_CACHE["ts"] = 0.0
                cloud_save_gh_session("", "")
        except Exception:
            pass


def _is_match_post_toss(match_date_str: str, toss_time_str: str) -> bool:
    """Return True if scheduled IST toss time has elapsed or entered GamingHelper's 15-min close window."""
    try:
        d_str = str(match_date_str or "").split("T")[0].strip()
        if not d_str:
            return False
        cur = now_ist()
        today_d = format_ist(cur, "%Y-%m-%d")
        if d_str < today_d:
            return True
        t_str = str(toss_time_str or "").replace(" IST", "").strip()
        if not t_str:
            return False
        toss_dt = datetime.strptime(f"{d_str} {t_str}", "%Y-%m-%d %I:%M %p").replace(tzinfo=cur.tzinfo)
        return cur >= (toss_dt - timedelta(minutes=15))
    except Exception:
        return False


def _save_recent_match_cache(fresh_matches: List[Dict[str, Any]]) -> None:
    """Write live matches to CACHE_FILE while retaining closed recent (yesterday/today) verdicts for Tab 2 consistency."""
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        cutoff_date = format_ist(now_ist() - timedelta(days=1), "%Y-%m-%d")
        fresh_ids = {str(m.get("id") or "").strip() for m in fresh_matches if m.get("id")}
        retained: List[Dict[str, Any]] = []
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE, "r", encoding="utf-8") as f:
                    old_list = json.load(f)
                if isinstance(old_list, list):
                    for om in old_list:
                        if not isinstance(om, dict):
                            continue
                        om_id = str(om.get("id") or "").strip()
                        om_date = str(om.get("match_date") or "").split("T")[0].strip()
                        if om_id and om_id not in fresh_ids and om_date >= cutoff_date:
                            retained.append(om)
            except Exception:
                retained = []
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(list(fresh_matches) + retained, f, indent=2)
    except Exception:
        pass


def get_stored_credentials() -> Dict[str, Any]:
    """Retrieve saved phone, password, and newest valid (non-expired, non-rejected) session token."""
    phone = None
    password = None
    secret_token = None
    env_token = None
    session_state_token = None
    try:
        import streamlit as st
        phone = st.secrets.get("GAMING_HELPER_PHONE")
        password = st.secrets.get("GAMING_HELPER_PASSWORD")
        secret_token = st.secrets.get("GAMING_HELPER_TOKEN")
        session_state_token = st.session_state.get("gh_active_token")
    except Exception:
        pass

    if not phone or not password:
        phone = os.environ.get("GAMING_HELPER_PHONE") or phone
        password = os.environ.get("GAMING_HELPER_PASSWORD") or password
    env_token = os.environ.get("GAMING_HELPER_TOKEN")

    file_data: Dict[str, Any] = {}
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    file_data = loaded
        except Exception:
            file_data = {}

    cloud_token = ""
    cloud_cid = ""
    if SESSION_FILE == DEFAULT_SESSION_FILE:
        try:
            from core.database.cloud_store import cloud_load_gh_session, is_cloud_db_enabled
            if is_cloud_db_enabled():
                now_c = time.time()
                if _CLOUD_GH_CACHE["data"] is None and (now_c - float(_CLOUD_GH_CACHE.get("ts", 0.0))) >= 120.0:
                    _CLOUD_GH_CACHE["ts"] = now_c
                    _CLOUD_GH_CACHE["data"] = cloud_load_gh_session()
                cd = _CLOUD_GH_CACHE.get("data")
                if isinstance(cd, dict):
                    cloud_token = str(cd.get("token") or "").strip()
                    cloud_cid = str(cd.get("challengeId") or "").strip()
        except Exception:
            pass

    # Rank candidate tokens: ignore blacklisted/expired JWTs, prefer highest iat (newest login)
    candidates = []
    for priority_idx, raw_tok in enumerate([
        session_state_token,
        cloud_token,
        file_data.get("token"),
        secret_token,
        env_token,
        DEFAULT_TOKEN,
    ]):
        tok = str(raw_tok or "").strip()
        if not tok or tok in _INVALIDATED_TOKENS or _is_jwt_expired(tok):
            continue
        claims = _decode_jwt_claims(tok)
        iat = float(claims.get("iat") or 0.0)
        candidates.append((iat, -priority_idx, tok))

    best_token = max(candidates)[2] if candidates else ""

    out = dict(file_data) if file_data else {}
    out["phone"] = phone or out.get("phone") or DEFAULT_PHONE
    out["password"] = password or out.get("password") or DEFAULT_PASS
    out["token"] = best_token
    if not out.get("challengeId"):
        out["challengeId"] = cloud_cid or DEFAULT_CHALLENGE
    return out


def save_credentials(
    phone: str,
    password: str,
    token: str = "",
    challenge_id: str = "",
    clear_token: bool = False,
    otp_pending: Optional[bool] = None,
    otp_email: str = "",
) -> None:
    """Save credentials, challenge state, and verified token to session storage."""
    os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
    existing = {}
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing = loaded
        except Exception:
            pass
    new_token = "" if clear_token else (token or existing.get("token", ""))
    existing.update({
        "phone": phone,
        "password": password,
        "token": new_token,
        "challengeId": challenge_id or existing.get("challengeId", ""),
        "updated_at": datetime.now().isoformat()
    })
    if otp_pending is not None:
        existing["otp_pending"] = bool(otp_pending)
    if otp_email:
        existing["otp_email"] = otp_email
    if token:
        _INVALIDATED_TOKENS.discard(token)
        try:
            import streamlit as st
            st.session_state["gh_active_token"] = token
        except Exception:
            pass
    elif clear_token:
        try:
            import streamlit as st
            st.session_state.pop("gh_active_token", None)
        except Exception:
            pass
    with open(SESSION_FILE, "w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2)
    if SESSION_FILE == DEFAULT_SESSION_FILE and (token or clear_token):
        try:
            from core.database.cloud_store import cloud_save_gh_session, is_cloud_db_enabled
            if is_cloud_db_enabled():
                _CLOUD_GH_CACHE["data"] = {
                    "token": new_token,
                    "challengeId": existing.get("challengeId", ""),
                    "updated_at": time.time(),
                }
                _CLOUD_GH_CACHE["ts"] = time.time()
                cloud_save_gh_session(new_token, existing.get("challengeId", ""))
        except Exception:
            pass


def login_gaming_helper(phone: str = DEFAULT_PHONE, password: str = DEFAULT_PASS) -> Dict[str, Any]:
    """Authenticate with gaminghelperonline.com and retrieve access token or trigger OTP challenge."""
    url = f"{API_BASE}/users/login"
    payload = json.dumps({"phone": phone.strip(), "password": password.strip()}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=12, context=_SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            token = data.get("newAccessToken") or data.get("access-token") or data.get("token") or ""
            if token:
                save_credentials(phone, password, token, otp_pending=False)
                return {"success": True, "token": token, "data": data}
            if data.get("otpRequired"):
                c_id = data.get("challengeId", "")
                em = data.get("email", "")
                save_credentials(phone, password, token="", challenge_id=c_id, clear_token=True, otp_pending=True, otp_email=em)
                return {
                    "success": False,
                    "otpRequired": True,
                    "challengeId": c_id,
                    "email": em,
                    "msg": data.get("msg", "OTP sent to registered email"),
                    "data": data
                }
            return {"success": False, "error": f"Token not found in login response: {data}"}
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8", errors="ignore")
        return {"success": False, "error": f"HTTP {e.code}: {err_msg}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def verify_gaming_helper_otp(otp: str, challenge_id: Optional[str] = None) -> Dict[str, Any]:
    """Verify 6-digit OTP received via email to complete login and retrieve access token."""
    global _MEM_GH_CACHE
    creds = get_stored_credentials()
    c_id = challenge_id or creds.get("challengeId")
    if not c_id:
        return {"success": False, "error": "No pending challengeId found. Please initiate login first."}
    url = f"{API_BASE}/users/login/verify-otp"
    payload = json.dumps({"otp": str(otp).strip(), "challengeId": c_id}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=12, context=_SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            token = data.get("newAccessToken") or data.get("access-token") or data.get("token") or ""
            if token:
                save_credentials(creds.get("phone", DEFAULT_PHONE), creds.get("password", DEFAULT_PASS), token, challenge_id=c_id, otp_pending=False)
                _MEM_GH_CACHE["timestamp"] = 0
                _MEM_GH_CACHE["res"] = None
                return {"success": True, "token": token, "data": data}
            return {"success": False, "error": f"Token not found in verify response: {data}"}
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8", errors="ignore")
        return {"success": False, "error": f"HTTP {e.code}: {err_msg}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def resend_gaming_helper_otp(challenge_id: Optional[str] = None) -> Dict[str, Any]:
    """Resend 6-digit OTP code to registered email with rate-limit protection."""
    creds = get_stored_credentials()
    c_id = challenge_id or creds.get("challengeId")
    if not c_id:
        return {"success": False, "error": "No active challengeId found."}
    url = f"{API_BASE}/users/login/resend-otp"
    payload = json.dumps({"challengeId": c_id}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=12, context=_SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {"success": True, "email": data.get("email", ""), "msg": data.get("msg", "OTP resent")}
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8", errors="ignore")
        if e.code == 429:
            return {
                "success": False,
                "error": "Rate limit (Too Many Requests): OTP pehle hi email par bhej diya gaya hai. Kripya 1-2 minute wait karein, ya apne email (inbox/spam) par aaya hua 6-digit OTP yahan enter karein."
            }
        return {"success": False, "error": f"HTTP {e.code}: {err_msg or e.reason}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


_MEM_GH_CACHE: Dict[str, Any] = {
    "timestamp": 0,
    "res": None
}


def fetch_gaming_helper_live_bets(force_refresh: bool = False) -> Dict[str, Any]:
    """Fetch live bets from gaminglive.gaminghelperonline.com/api/live-bet with in-memory caching."""
    global _MEM_GH_CACHE
    now_ts = time.time()
    if not force_refresh and (now_ts - _MEM_GH_CACHE["timestamp"]) < 120 and _MEM_GH_CACHE["res"]:
        return _MEM_GH_CACHE["res"]

    _prefetch_pool = None
    _crex_future = None
    if force_refresh:
        try:
            def _bg_crex_sync():
                from core.providers.crex_provider import fetch_crex_fixtures, sync_active_series_history_from_crex
                fetch_crex_fixtures(force_refresh=True)
                sync_active_series_history_from_crex()

            _prefetch_pool = ThreadPoolExecutor(max_workers=1)
            _crex_future = _prefetch_pool.submit(_bg_crex_sync)
        except Exception:
            _prefetch_pool = None
            _crex_future = None

    def _wait_crex_prefetch():
        if _crex_future is not None:
            try:
                _crex_future.result(timeout=14 if force_refresh else 8)
            except Exception:
                pass
        if _prefetch_pool is not None:
            try:
                _prefetch_pool.shutdown(wait=False)
            except Exception:
                pass

    creds = get_stored_credentials()
    auth_token = creds.get("token")

    def _hydrate_cached(cached_list):
        _wait_crex_prefetch()
        if cached_list and isinstance(cached_list, list) and len(cached_list) > 0:
            if "team_one_name" in cached_list[0] or "team_two_name" in cached_list[0]:
                return parse_gaming_helper_matches(cached_list, force_reeval=force_refresh)
        with batch_lock_persistence():
            for m in cached_list:
                mid = str(m.get("id", ""))
                team_a = m.get("team_a_name") or m.get("team_one_name") or "Team A"
                team_b = m.get("team_b_name") or m.get("team_two_name") or "Team B"
                m["team_a_name"] = team_a
                m["team_b_name"] = team_b
                m_date = str(m.get("match_date") or "").split("T")[0].strip() or format_ist(now_ist(), "%Y-%m-%d")
                toss_t = m.get("toss_time_str") or m.get("time_str") or ""
                ven_val = _resolve_live_venue(m.get("venue"), team_a, team_b, m_date)
                m["venue"] = ven_val
                v = compute_multi_source_toss_load(
                    team_a=team_a,
                    team_b=team_b,
                    odds_a=m.get("odds_a", 98),
                    odds_b=m.get("odds_b", 80),
                    tournament=m.get("tournament_name", ""),
                    match_time=m.get("time_str", ""),
                    match_id=mid,
                    is_post_toss=_is_match_post_toss(m_date, toss_t),
                    match_date=m_date,
                    force_reeval=force_refresh,
                    venue=ven_val,
                )
                m["engine_version"] = v.get("engine_version", 9)
                m["action_type"] = v["action"]
                m["action"] = v["action"]
                m["recommended_team"] = v["recommended_team"]
                m["vip_pick"] = v["recommended_team"]
                m["confidence_pct"] = v["confidence_pct"]
                m["stake_rating"] = v["stake_rating"]
                m["consensus_badge"] = v.get("consensus_badge", "🟢 CONFIRMED LOAD")
                m["risk_level"] = v.get("risk_level", "LOW RISK")
                m["market_load_text"] = v.get("market_load_text", "")
                m["cricketclues_status"] = v.get("cricketclues_status", "")
                m["punter_rationale"] = v["punter_rationale"]
                m["total_edge"] = v.get("total_edge", 0.0)
                m["pattern_badge"] = v.get("pattern_badge", "⚖️ Neutral Toss Rotation")
                m["pattern_rule_name"] = v.get("pattern_rule_name", "NEUTRAL")
                m["pattern_rationale"] = v.get("pattern_rationale", "")
                m["a_streak_str"] = v.get("a_streak_str", "Even")
                m["b_streak_str"] = v.get("b_streak_str", "Even")
                m["a_last5_str"] = v.get("a_last5_str", "None")
                m["b_last5_str"] = v.get("b_last5_str", "None")
                m["a_last5_dated_str"] = v.get("a_last5_dated_str", "None")
                m["b_last5_dated_str"] = v.get("b_last5_dated_str", "None")
                m["date_win_badge"] = v.get("date_win_badge", "")
                m["date_win_summary"] = v.get("date_win_summary", "")
                m["pillars_total"] = v.get("pillars_total", 3)
                m["pillars_aligned"] = v.get("pillars_aligned", 0)
                m["active_pillars_list"] = v.get("active_pillars_list", [])
                m["verdict_tier"] = v.get("verdict_tier", "PASS")
                m["team_a_win_pct"] = v.get("team_a_win_pct", 50.0)
                m["team_b_win_pct"] = v.get("team_b_win_pct", 50.0)
                m["team_a_record"] = v.get("team_a_record", "0/0 (N/A)")
                m["team_b_record"] = v.get("team_b_record", "0/0 (N/A)")
                m["h2h_summary"] = v.get("h2h_summary", "H2H 0-0")
                m["rule_win_pct"] = v.get("rule_win_pct")
                m["fav_win_pct_summary"] = v.get("fav_win_pct_summary", "")
                if not m.get("match_date"):
                    m["match_date"] = format_ist(now_ist(), "%Y-%m-%d")
        return cached_list

    def _cache_fallback_or_fail(err_msg: str, needs_login_flag: bool = False) -> Dict[str, Any]:
        """Use CACHE_FILE only if it contains >= 1 active (>= today) match; never cache failed API calls."""
        today_iso = format_ist(now_ist(), "%Y-%m-%d")
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE, "r", encoding="utf-8") as f:
                    cached_hydrated = _hydrate_cached(json.load(f))
                active_cached = [
                    cm for cm in cached_hydrated
                    if str(cm.get("match_date") or "").split("T")[0].strip() >= today_iso
                ]
                if active_cached:
                    return {"success": True, "matches": active_cached, "cached": True, "error": err_msg}
            except Exception:
                pass
        return {"success": False, "error": err_msg, "needs_login": needs_login_flag}

    def _auth_required_response(err_msg: str) -> Dict[str, Any]:
        """Never spam /users/login in background fetches; surface explicit OTP login state cleanly."""
        has_pending_otp = bool(creds.get("otp_pending") and creds.get("challengeId"))
        out: Dict[str, Any] = {
            "success": False,
            "needs_login": True,
            "needs_otp": has_pending_otp,
            "error": err_msg,
        }
        if has_pending_otp:
            out["challengeId"] = creds.get("challengeId")
            out["email"] = creds.get("otp_email") or creds.get("email")
            out["msg"] = "OTP pehle hi email par bheja ja chuka hai; kripya niche 6-digit OTP verify karein."
        return out

    # If no valid token exists, return login/OTP prompt WITHOUT auto-firing /users/login
    if not auth_token:
        _wait_crex_prefetch()
        return _auth_required_response(
            "Session expired / logged out. OTP mangwane ke liye niche '📲 Send Login OTP' par click karein."
        )

    url = f"{API_BASE}/live-bet"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {auth_token}",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0"
        }
    )

    def _save_mem(res_obj):
        global _MEM_GH_CACHE
        if res_obj and res_obj.get("success") and not res_obj.get("cached"):
            _MEM_GH_CACHE["timestamp"] = time.time()
            _MEM_GH_CACHE["res"] = res_obj
        return res_obj

    try:
        with urllib.request.urlopen(req, timeout=12, context=_SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            _wait_crex_prefetch()
            matches = parse_gaming_helper_matches(data, force_reeval=force_refresh)
            # Cache successfully fetched matches while preserving recent closed verdicts for Tab 2
            _save_recent_match_cache(matches)
            return _save_mem({"success": True, "matches": matches, "raw": data})
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")
        except Exception:
            pass
        if e.code in (401, 403, 440):
            # Mark rejected token dead immediately so page reloads don't retry it or auto-spam OTPs
            _mark_token_invalid(auth_token)
            _wait_crex_prefetch()
            return _auth_required_response(
                f"Session expired / invalid token (HTTP {e.code}). Kripya niche '📲 Send Login OTP' click karke ek baar OTP verify karein."
            )
        _wait_crex_prefetch()
        return _cache_fallback_or_fail(f"HTTP {e.code}: {err_body}", needs_login_flag=False)
    except Exception as e:
        _wait_crex_prefetch()
        return _cache_fallback_or_fail(str(e), needs_login_flag=False)


def _format_time_24_to_ist(t_str: str) -> str:
    """Format string like '16:20' or '11:15' into 12-hour IST e.g. '04:20 PM IST'."""
    try:
        clean = t_str.strip()
        parts = clean.split(":")
        h = int(parts[0])
        m = int(parts[1])
        meridiem = "AM" if h < 12 else "PM"
        display_h = h % 12
        if display_h == 0:
            display_h = 12
        return f"{display_h:02d}:{m:02d} {meridiem} IST"
    except Exception:
        return f"{t_str} IST" if "IST" not in t_str else t_str


def _extract_tournament_from_match_name(match_name: str, team_a: str, team_b: str) -> str:
    """Extract clean tournament name from match_name and live provider feeds."""
    name = (match_name or "").strip()

    # 1. First, check if CREX provider has this match with official series name (ignore stale >1d cache entries)
    try:
        from core.providers.crex_provider import fetch_crex_fixtures, is_match_pair
        cutoff_iso = format_ist(now_ist() - timedelta(days=1), "%Y-%m-%d")
        fixtures = fetch_crex_fixtures()
        for f in fixtures:
            f_date = str(f.get("date") or "")[:10].strip()
            if f_date and f_date < cutoff_iso:
                continue
            if is_match_pair(team_a, team_b, f.get("t1_name", ""), f.get("t2_name", "")):
                ser = (f.get("series") or "").strip()
                if ser:
                    return ser
    except Exception:
        pass

    # 2. Dynamic extraction from comma-delimited match_name (e.g. "<Teams>, <Tournament>, <Venue>")
    if "," in name:
        parts = [p.strip() for p in name.split(",") if p.strip()]
        # Filter out trailing venue tags (e.g. "from Sulabiya Ground", "at Melbourne Cricket Ground")
        candidate_parts = [p for p in parts[1:] if not re.search(r"^(from\s+|at\s+|venue\s+)", p, re.IGNORECASE)]
        if candidate_parts:
            if len(candidate_parts) >= 2 and re.match(r"^\d{4}", candidate_parts[1]):
                return f"{candidate_parts[0]}, {candidate_parts[1]}"
            return candidate_parts[0]

    # 3. Known signature mappings for leagues where comma was omitted
    low = name.lower()
    ta_low = (team_a or "").lower()
    tb_low = (team_b or "").lower()

    wbbl_teams = [
        "adelaide strikers women", "melbourne stars women", "perth scorchers women",
        "melbourne renegades women", "brisbane heat women", "sydney sixers women",
        "sydney thunder women", "hobart hurricanes women"
    ]
    if any(t in ta_low or t in tb_low for t in wbbl_teams) or "wbbl" in low or "women's big bash" in low or "womens big bash" in low:
        return "Womens Big Bash League 2026"

    bbl_teams = [
        "adelaide strikers", "melbourne stars", "perth scorchers",
        "melbourne renegades", "brisbane heat", "sydney sixers",
        "sydney thunder", "hobart hurricanes"
    ]
    if not ("women" in ta_low or "women" in tb_low) and any(t in ta_low or t in tb_low for t in bbl_teams):
        return "Big Bash League 2026"

    if "sixes" in ta_low or "sixes" in tb_low or "sixes" in low:
        return "Hong Kong International Sixes 2026"

    state_women = [
        "andhra women", "saurashtra women", "hyderabad women", "jharkhand women",
        "karnataka women", "bengal women", "kerala women", "baroda women",
        "punjab women", "uttarakhand women", "bihar women", "goa women",
        "odisha women", "sikkim women", "pondicherry women"
    ]
    if any(t in ta_low or t in tb_low for t in state_women):
        return "Senior Women's T20 Trophy 2026"

    t10_teams = [
        "deccan gladiators", "new york strikers", "samp army", "morrisville",
        "northern warriors", "delhi bulls", "team abu dhabi", "bangla tigers",
        "chennai braves", "ajman bolts", "up nawabs"
    ]
    if "abu dhabi t10" in low or "t10 league" in low or any(t in ta_low or t in tb_low for t in t10_teams):
        return "Abu Dhabi T10 League 2026"

    if "super smash" in low:
        return "Super Smash"
    elif "emirates d10" in low or ("emirates" in low and "d10" in low):
        return "Emirates D10"
    elif "emirates d20" in low or ("emirates" in low and "d20" in low):
        return "Emirates D20 League 2026"
    elif "gt20" in low or "global t20" in low:
        return "Global T20 Canada"
    elif "summer cup" in low or "i10x" in low or re.search(r"\bicca\b", low):
        return "ICCA i10x Summer Cup"
    elif "world championship of legends" in low or re.search(r"\bwcl\b", low):
        return "World Championship of Legends (WCL)"
    elif "csa pro20" in low or "csa pro50" in low or re.search(r"\bcsa\b", low):
        return "CSA Pro20 Cup"
    elif "national premier league" in low or "zimbabwe" in low:
        return "Zimbabwe National Premier League"
    elif "alwar" in low:
        return "Alwar T-20 Premier League"
    elif "deutsche" in low or "darmstadt" in low:
        return "Deutsche Cricket Talent Series T20"
    elif "liga grizzly" in low or "portugal" in low or "santarem" in low:
        return "Portugal Liga Grizzly T10"
    elif "japan futures" in low or "sano" in low:
        return "Japan Futures League T20"
    elif "under-19" in low or re.search(r"\bu-?19\b", low):
        return "BCCI Under-19s Trophy"
    elif "zalmi" in low or "blinders" in low or re.search(r"\becs\b", low) or "european cricket" in low:
        return "European Cricket Series (ECS)"
    elif "gahanga" in low or "sorwathe" in low or "muhanga" in low:
        return "Rwanda T20 Cup"
    elif "burnside" in low or "riccarton" in low or "canterbury" in low or "st albans" in low:
        return "New Zealand Club Cricket"

    # 4. Strip team names from match_name to extract remaining tournament token
    rem = name
    for t in [team_a, team_b, " vs ", " v ", " - "]:
        rem = re.sub(re.escape(t), " ", rem, flags=re.IGNORECASE)
    rem = re.sub(r"\s+", " ", rem).strip(" ,-")
    if "northern cape" in low and rem.lower() == "heat":
        return "CSA Domestic League"
    if len(rem) >= 3 and rem.lower() not in {"heat", "men", "women"}:
        return rem

    return "T20 / T10 Cricket League"


def parse_gaming_helper_matches(payload: Any, force_reeval: bool = False) -> List[Dict[str, Any]]:
    """Parse raw JSON response from gaminghelperonline into normalized match list with VIP punter picks."""
    raw_list = []
    if isinstance(payload, dict):
        primary_list = payload.get("liveMatches") or payload.get("matches") or payload.get("data") or []
        if isinstance(primary_list, list):
            raw_list.extend(primary_list)
        seen_raw_ids = {str(x.get("id") or x.get("encrypted_id")) for x in raw_list if isinstance(x, dict)}
        for k_pl, v_pl in payload.items():
            if not isinstance(v_pl, list):
                continue
            for ex in v_pl:
                if not isinstance(ex, dict):
                    continue
                if not (ex.get("team_one_name") or ex.get("team_a_name")):
                    continue
                ex_id = str(ex.get("id") or ex.get("encrypted_id"))
                if ex_id not in seen_raw_ids:
                    seen_raw_ids.add(ex_id)
                    raw_list.append(ex)
    elif isinstance(payload, list):
        raw_list = payload

    normalized = []
    with batch_lock_persistence():
        for item in raw_list:
            team_a = (item.get("team_one_name") or item.get("team_a_name") or "Team 1").strip()
            team_b = (item.get("team_two_name") or item.get("team_b_name") or "Team 2").strip()
            raw_match_name = item.get("match_name") or item.get("match_title") or f"{team_a} vs {team_b}"
            match_name = html.unescape(str(raw_match_name).replace("&s;", "'"))
            
            # Parse match times: ["16:20","16:25"] -> [Toss Time, Match Time]
            raw_times = item.get("match_time")
            toss_raw = "10:00"
            match_raw = "10:30"
            if raw_times:
                if isinstance(raw_times, str) and raw_times.startswith("["):
                    try:
                        parsed_times = json.loads(raw_times)
                        if len(parsed_times) >= 2:
                            toss_raw = parsed_times[0]
                            match_raw = parsed_times[1]
                        elif len(parsed_times) == 1:
                            match_raw = parsed_times[0]
                            toss_raw = match_raw
                    except Exception:
                        pass
                elif isinstance(raw_times, list):
                    if len(raw_times) >= 2:
                        toss_raw = raw_times[0]
                        match_raw = raw_times[1]

            toss_time_str = _format_time_24_to_ist(toss_raw)
            time_str = _format_time_24_to_ist(match_raw)

            # GamingHelper win_ratio is payout % [before_close, extra_time] (e.g. ["98","80"]), NOT team toss odds
            raw_ratio = item.get("win_ratio")
            gh_payout_normal = 98
            gh_payout_extra = 80
            if raw_ratio:
                try:
                    parsed_ratio = json.loads(raw_ratio) if isinstance(raw_ratio, str) and raw_ratio.startswith("[") else (raw_ratio if isinstance(raw_ratio, list) else None)
                    if parsed_ratio:
                        gh_payout_normal = int(parsed_ratio[0]) if len(parsed_ratio) >= 1 else 98
                        gh_payout_extra = int(parsed_ratio[1]) if len(parsed_ratio) >= 2 else 80
                except Exception:
                    pass

            # Extract tournament name
            tournament = html.unescape(
                str(_extract_tournament_from_match_name(match_name, team_a, team_b)).replace("&s;", "'")
            )

            # Gender / Category normalization: If tournament is a Women's league, guarantee team names have 'Women'
            from core.engine.pattern_engine import is_women_context, normalize_gender_team_name, _parse_team_cached
            if is_women_context(tournament, match_name):
                team_a = normalize_gender_team_name(team_a, f"{tournament} Women")
                team_b = normalize_gender_team_name(team_b, f"{tournament} Women")

            # Emerging / Rising Stars normalization: keep A-team developmental competitions isolated from Senior Men
            _tour_ctx_low = f"{tournament} {match_name}".lower()
            if any(tok in _tour_ctx_low for tok in ("rising stars", "emerging teams", "emerging asia")):
                if not _parse_team_cached(team_a)[6]:
                    team_a = f"{team_a} A"
                if not _parse_team_cached(team_b)[6]:
                    team_b = f"{team_b} A"

            mid = str(item.get("id") or item.get("encrypted_id"))

            # Extract match date cleanly (convert UTC ISO timestamps like 2026-12-24T18:30:00Z to IST date)
            raw_mdate = item.get("match_date")
            if raw_mdate:
                s_md = str(raw_mdate).strip()
                m_date_val = s_md.split("T")[0].strip()
                if "T" in s_md and (s_md.endswith("Z") or "+" in s_md[10:]):
                    try:
                        from datetime import timezone
                        iso_norm = s_md[:-1] + "+00:00" if s_md.endswith("Z") else s_md
                        dt_utc = datetime.fromisoformat(iso_norm)
                        if dt_utc.tzinfo is not None:
                            m_date_val = format_ist(dt_utc.astimezone(now_ist().tzinfo), "%Y-%m-%d")
                    except Exception:
                        pass
            else:
                m_date_val = format_ist(now_ist(), "%Y-%m-%d")
            is_post_toss = _is_match_post_toss(m_date_val, toss_time_str or time_str)

            # Fresh Empirical v9 Toss Engine Verdict (auto-enrich placeholder venues via Cricbuzz)
            venue_val = _resolve_live_venue(item.get("match_address"), team_a, team_b, m_date_val)
            vip_verdict = compute_multi_source_toss_load(
                team_a=team_a,
                team_b=team_b,
                odds_a=98,
                odds_b=80,
                tournament=tournament,
                match_time=time_str,
                match_id=mid,
                is_post_toss=is_post_toss,
                match_date=m_date_val,
                force_reeval=force_reeval,
                venue=venue_val,
            )

            # Team logos
            logo_a = item.get("team_one_logo")
            logo_b = item.get("team_two_logo")

            normalized.append({
                "id": mid,
                "match_date": m_date_val,
                "engine_version": vip_verdict.get("engine_version", 9),
                "team_a_name": team_a,
                "team_a_short": "".join([w[0].upper() for w in team_a.split()[:3]]) or "T1",
                "team_a_logo": f"https://gaminglive.gaminghelperonline.com/uploads/team_logo/{logo_a}" if logo_a else None,
                "team_b_name": team_b,
                "team_b_short": "".join([w[0].upper() for w in team_b.split()[:3]]) or "T2",
                "team_b_logo": f"https://gaminglive.gaminghelperonline.com/uploads/team_logo/{logo_b}" if logo_b else None,
                "tournament_name": tournament,
                "match_title": match_name,
                "time_str": time_str,
                "toss_time_str": toss_time_str,
                "venue": venue_val,
                "odds_a": 98,
                "odds_b": 80,
                "gh_payout_normal": gh_payout_normal,
                "gh_payout_extra": gh_payout_extra,
                "action_type": vip_verdict["action"],  # "PLAY", "SKIP"
                "action": vip_verdict["action"],
                "recommended_team": vip_verdict["recommended_team"],
                "vip_pick": vip_verdict["recommended_team"],
                "confidence_pct": vip_verdict["confidence_pct"],
                "stake_rating": vip_verdict["stake_rating"],
                "consensus_badge": vip_verdict.get("consensus_badge", "🟢 CONFIRMED LOAD"),
                "risk_level": vip_verdict.get("risk_level", "LOW RISK"),
                "market_load_text": vip_verdict.get("market_load_text", ""),
                "cricketclues_status": vip_verdict.get("cricketclues_status", ""),
                "punter_rationale": vip_verdict["punter_rationale"],
                "total_edge": vip_verdict.get("total_edge", 0.0),
                "clues_matched": vip_verdict.get("clues_matched", False),
                "pattern_badge": vip_verdict.get("pattern_badge", "⚖️ Neutral Toss Rotation"),
                "pattern_rule_name": vip_verdict.get("pattern_rule_name", "NEUTRAL"),
                "pattern_rationale": vip_verdict.get("pattern_rationale", ""),
                "a_streak_str": vip_verdict.get("a_streak_str", "Even"),
                "b_streak_str": vip_verdict.get("b_streak_str", "Even"),
                "a_last5_str": vip_verdict.get("a_last5_str", "None"),
                "b_last5_str": vip_verdict.get("b_last5_str", "None"),
                "a_last5_dated_str": vip_verdict.get("a_last5_dated_str", "None"),
                "b_last5_dated_str": vip_verdict.get("b_last5_dated_str", "None"),
                "date_win_badge": vip_verdict.get("date_win_badge", ""),
                "date_win_summary": vip_verdict.get("date_win_summary", ""),
                "pillars_total": vip_verdict.get("pillars_total", 3),
                "pillars_aligned": vip_verdict.get("pillars_aligned", 0),
                "active_pillars_list": vip_verdict.get("active_pillars_list", []),
                "verdict_tier": vip_verdict.get("verdict_tier", "PASS"),
                "team_a_win_pct": vip_verdict.get("team_a_win_pct", 50.0),
                "team_b_win_pct": vip_verdict.get("team_b_win_pct", 50.0),
                "team_a_record": vip_verdict.get("team_a_record", "0/0 (N/A)"),
                "team_b_record": vip_verdict.get("team_b_record", "0/0 (N/A)"),
                "h2h_summary": vip_verdict.get("h2h_summary", "H2H 0-0"),
                "rule_win_pct": vip_verdict.get("rule_win_pct"),
                "fav_win_pct_summary": vip_verdict.get("fav_win_pct_summary", ""),
                "toss_impact_summary": vip_verdict.get("toss_impact_summary", ""),
                "is_live": item.get("isLive", 1),
                "status": "UPCOMING" if item.get("status") == 1 else "LIVE",
                "source": "GamingHelper Online"
            })

    # High-Opportunity Engine: Retain all confirmed plays so the user has daily betting options
    return normalized


def compute_vip_punter_verdict(team_a: str, team_b: str, tournament: str, match_time: str, odds_a: int = 98, odds_b: int = 80) -> Dict[str, Any]:
    """VIP High-Precision Multi-Source Toss Load & Consensus Engine."""
    res = compute_multi_source_toss_load(team_a, team_b, odds_a, odds_b, tournament, match_time)
    res["pick"] = res.get("recommended_team")
    res["rationale"] = res.get("punter_rationale")
    return res


def get_active_punter_matches(*args, **kwargs) -> Dict[str, Any]:
    """
    Main aggregator for the VIP Punter UI:
    Returns the real-time match list directly from GamingHelper Online (liveMatches),
    enriched with active tournament fixtures from CREX (like Hong Kong Sixes and WBBL).
    Accepts flexible arguments (*args, **kwargs, force_refresh).
    """
    force_refresh = kwargs.get("force_refresh", False)
    if args:
        if isinstance(args[0], bool):
            force_refresh = args[0]

    with batch_lock_persistence():
        res = fetch_gaming_helper_live_bets(force_refresh=force_refresh)
        matches = res.get("matches") or []

        today_iso_str = format_ist(now_ist(), "%Y-%m-%d")
        # Discard stale matches from previous dates so only today & upcoming matches are active
        matches = [m for m in matches if str(m.get("match_date") or "").split("T")[0].strip() >= today_iso_str]

        # Enrich with major CREX fixtures that might not be on GamingHelper (e.g. Abu Dhabi T10, CSA Pro T20, WBBL)
        try:
            from core.providers.crex_provider import fetch_crex_fixtures, is_match_pair
            crex_fix = fetch_crex_fixtures(force_refresh=force_refresh)
            existing_pairs = [
                (
                    m.get("team_a_name", ""),
                    m.get("team_b_name", ""),
                    str(m.get("toss_time_str") or m.get("time_str") or ""),
                    str(m.get("match_date") or "")[:10],
                )
                for m in matches
            ]
            tomorrow_iso_str = format_ist(now_ist() + timedelta(days=1), "%Y-%m-%d")
            now_ts = time.time()
            from core.engine.pattern_engine import normalize_gender_team_name
            from core.engine.toss_results_manager import _are_distinct_time_slots
            for cf in crex_fix:
                c_ser = cf.get("series", "")
                c1 = normalize_gender_team_name(cf.get("t1_name", ""), c_ser)
                c2 = normalize_gender_team_name(cf.get("t2_name", ""), c_ser)
                if not c1 or not c2:
                    continue
                # NEVER add completed matches to active live bets!
                if cf.get("status") == 2:
                    continue
                # Capture active window (today or tomorrow)
                cf_date = cf.get("date", "")
                if cf_date and cf_date not in (today_iso_str, tomorrow_iso_str):
                    continue
                # Skip past matches whose start time has already elapsed by over 45 minutes
                cf_ts = cf.get("timestamp", 0)
                if cf_ts and cf_ts < (now_ts - 2700) and cf.get("status") != 1:
                    continue
                cf_t_str = str(cf.get("time") or "")
                already_has = any(
                    is_match_pair(c1, c2, ep[0], ep[1])
                    and (not cf_date or not ep[3] or cf_date == ep[3])
                    and not _are_distinct_time_slots(cf_t_str, ep[2])
                    for ep in existing_pairs
                )
                if already_has:
                    continue
                if any(k in c_ser.lower() or k in c1.lower() or k in c2.lower() for k in [
                    "t10", "abu dhabi", "csa", "pro t20", "sixes", "wbbl", "big bash",
                    "tri series", "cwc", "d20", "d10", "trophy", "cup", "tour", "league", "premier"
                ]):
                    t_slug = re.sub(r"[^0-9a-z]", "", cf_t_str.lower())[:6]
                    mid = f"crex_{cf.get('sf', 'live')}_{c1[:3].lower()}_{c2[:3].lower()}" + (f"_{t_slug}" if t_slug else "")
                    cf_mdate = cf.get("date") or today_iso_str
                    # Never hijack a fixture already locked/evaluated by GamingHelper on this date
                    existing_gh_lock = get_locked_prediction("", c1, c2, match_date=cf_mdate)
                    if isinstance(existing_gh_lock, dict) and (existing_gh_lock.get("engine_version") or 0) >= 8:
                        continue
                    cf_is_post_toss = (cf.get("status") in (1, 2)) or _is_match_post_toss(cf_mdate, cf.get("time", ""))
                    cf_venue = _resolve_live_venue(cf.get("venue"), c1, c2, cf_mdate)
                    # CREX 'back'/'lay' are Match-Winner rates, NOT Toss market bhav -> pass neutral toss odds (98, 80)
                    v = compute_multi_source_toss_load(
                        team_a=c1,
                        team_b=c2,
                        odds_a=98,
                        odds_b=80,
                        tournament=c_ser,
                        match_time=cf.get("time", ""),
                        match_id=mid,
                        is_post_toss=cf_is_post_toss,
                        match_date=cf_mdate,
                        force_reeval=force_refresh,
                        venue=cf_venue,
                    )
                    m_obj = {
                        "id": mid,
                        "match_date": cf_mdate,
                        "engine_version": v.get("engine_version", 9),
                        "team_a_name": c1,
                        "team_a_short": cf.get("t1_sn") or c1[:3].upper(),
                        "team_a_logo": None,
                        "team_b_name": c2,
                        "team_b_short": cf.get("t2_sn") or c2[:3].upper(),
                        "team_b_logo": None,
                        "tournament_name": c_ser,
                        "match_title": f"{c1} vs {c2}",
                        "time_str": cf.get("time") or "Live / Upcoming",
                        "toss_time_str": cf.get("time") or "10 Mins Before",
                        "venue": cf_venue,
                        "odds_a": cf.get("back") or 98,
                        "odds_b": cf.get("lay") or 80,
                        "action_type": v["action"],
                        "action": v["action"],
                        "recommended_team": v["recommended_team"],
                        "vip_pick": v["recommended_team"],
                        "confidence_pct": v["confidence_pct"],
                        "stake_rating": v["stake_rating"],
                        "consensus_badge": v.get("consensus_badge", "🟢 CONFIRMED LOAD"),
                        "risk_level": v.get("risk_level", "LOW RISK"),
                        "market_load_text": v.get("market_load_text", ""),
                        "cricketclues_status": v.get("cricketclues_status", ""),
                        "punter_rationale": v["punter_rationale"],
                        "total_edge": v.get("total_edge", 0.0),
                        "clues_matched": True,
                        "pattern_badge": v.get("pattern_badge", "⚖️ Neutral Toss Rotation"),
                        "pattern_rule_name": v.get("pattern_rule_name", "NEUTRAL"),
                        "pattern_rationale": v.get("pattern_rationale", ""),
                        "a_streak_str": v.get("a_streak_str", "Even"),
                        "b_streak_str": v.get("b_streak_str", "Even"),
                        "a_last5_str": v.get("a_last5_str", "None"),
                        "b_last5_str": v.get("b_last5_str", "None"),
                        "a_last5_dated_str": v.get("a_last5_dated_str", "None"),
                        "b_last5_dated_str": v.get("b_last5_dated_str", "None"),
                        "date_win_badge": v.get("date_win_badge", ""),
                        "date_win_summary": v.get("date_win_summary", ""),
                        "pillars_total": v.get("pillars_total", 3),
                        "pillars_aligned": v.get("pillars_aligned", 0),
                        "active_pillars_list": v.get("active_pillars_list", []),
                        "verdict_tier": v.get("verdict_tier", "PASS"),
                        "team_a_win_pct": v.get("team_a_win_pct", 50.0),
                        "team_b_win_pct": v.get("team_b_win_pct", 50.0),
                        "team_a_record": v.get("team_a_record", "0/0 (N/A)"),
                        "team_b_record": v.get("team_b_record", "0/0 (N/A)"),
                        "h2h_summary": v.get("h2h_summary", "H2H 0-0"),
                        "rule_win_pct": v.get("rule_win_pct"),
                        "fav_win_pct_summary": v.get("fav_win_pct_summary", ""),
                        "is_live": 1,
                        "status": "UPCOMING",
                        "source": "CREX Live Feed"
                    }
                    matches.append(m_obj)
        except Exception:
            pass

        # Deduplicate matches strictly by unique ID
        seen_ids = set()
        deduped_matches = []
        for m in matches:
            mid_val = str(m.get("id", "")).strip()
            if not mid_val or mid_val in seen_ids:
                continue
            seen_ids.add(mid_val)
            deduped_matches.append(m)
        matches = deduped_matches

        # Apply Daily Golden Quota Filter: Maximum 3 to 4 confirmed plays per day
        # Groups by match_date, ranks by conviction score, strictly caps at Top 4 per day
        matches_by_date = {}
        for m in matches:
            d = str(m.get("match_date") or "").split("T")[0].strip() or today_iso_str
            matches_by_date.setdefault(d, []).append(m)

        for d, d_matches in matches_by_date.items():
            plays = [m for m in d_matches if m.get("action_type") == "PLAY" or m.get("action") == "PLAY"]
            if plays:
                # Rank plays by conviction score: (confidence * 100) + (pillars_aligned * 30) + edge
                plays.sort(
                    key=lambda x: (
                        int(x.get("confidence_pct", 50)) * 100
                        + int(x.get("pillars_aligned", 0)) * 30
                        + abs(float(x.get("total_edge", 0))) * 10
                    ),
                    reverse=True
                )
                # Top 3-4 remain actionable PLAY picks (preserving SUPER_LOCK vs VALUE_LEAN tier)
                for p in plays[:4]:
                    if p.get("verdict_tier") == "SUPER_LOCK":
                        p["consensus_badge"] = f"💎 TOP CONVERGENCE (~{p.get('confidence_pct')}%)"
                        p["stake_rating"] = "💎 TOP CONVERGENCE PICK (2.5% FLAT STAKE)"
                    else:
                        p["consensus_badge"] = f"⚡ EMPIRICAL EDGE (~{p.get('confidence_pct')}%)"
                        p["stake_rating"] = "⚡ EMPIRICAL EDGE PLAY (1.25% HALF STAKE)"
                # Any qualifying beyond Top 4 are capped to SKIP to preserve bankroll
                for p in plays[4:]:
                    p["action_type"] = "SKIP"
                    p["action"] = "SKIP"
                    p["recommended_team"] = None
                    p["vip_pick"] = None
                    p["stake_rating"] = "🟡 PASS (DAILY 3-4 GOLDEN QUOTA REACHED)"
                    p["consensus_badge"] = "🟡 PASS (DISCIPLINED 3-4 CAP)"
                    p["punter_rationale"] = (
                        f"⛔ STRICT PASS (DAILY 3-4 GOLDEN QUOTA): Match criteria meet karta hai, lekin bankroll discipline "
                        f"ke hisab se hum din me sirf Top 3-4 Golden Picks hi play karte hain ({len(plays)} qualified today). "
                        f"Capital safe rakhne ke liye is match ko pass karein."
                    )

        if res.get("success") or matches:
            if matches:
                sync_final_verdicts_to_locks(matches, is_post_toss_fn=_is_match_post_toss)
                _save_recent_cache_safe = matches
                _save_recent_match_cache(_save_recent_cache_safe)
            return {
                "source": "GamingHelper Online & CREX Live",
                "connected": bool(res.get("success", False)),
                "matches": matches,
                "error": res.get("error"),
                "needs_login": res.get("needs_login", False),
                "needs_otp": res.get("needs_otp", False),
                "challengeId": res.get("challengeId"),
                "email": res.get("email"),
                "otp_msg": res.get("msg")
            }
    
    # If connection failed, fallback to local cache or empty
    return {
        "source": "GamingHelper Online (Re-connecting)",
        "connected": False,
        "matches": [],
        "error": res.get("error"),
        "needs_login": res.get("needs_login", False),
        "needs_otp": res.get("needs_otp", False),
        "challengeId": res.get("challengeId"),
        "email": res.get("email"),
        "otp_msg": res.get("msg")
    }
