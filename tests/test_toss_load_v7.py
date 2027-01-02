"""Unit tests for v7 independent-pillar toss engine and data-sufficiency guards."""

import json
import sqlite3
import pytest

from core.engine import historical_archive, pattern_engine
from core.providers import toss_load_provider


def test_single_streak_cannot_triple_count_into_play(tmp_path, monkeypatch):
    """A lone 3-win streak without external/H2H anchor must SKIP, not trigger 3 pillars."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    # Team B has 3 straight wins; Team A has 4 matches (2W-2L), no H2H, dummy odds
    records = [
        {"team_a": "Alpha", "team_b": "Other1", "actual_winner": "Alpha"},
        {"team_a": "Alpha", "team_b": "Other2", "actual_winner": "Other2"},
        {"team_a": "Alpha", "team_b": "Other3", "actual_winner": "Alpha"},
        {"team_a": "Alpha", "team_b": "Other4", "actual_winner": "Other4"},
        {"team_a": "Beta", "team_b": "Other5", "actual_winner": "Beta"},
        {"team_a": "Beta", "team_b": "Other6", "actual_winner": "Beta"},
        {"team_a": "Beta", "team_b": "Other7", "actual_winner": "Beta"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha",
        team_b="Beta",
        odds_a=98,
        odds_b=80,
        tournament="Test T20",
        match_time="12:00 PM IST",
        match_id="test_triple_count",
    )

    assert verdict["engine_version"] == 9
    assert verdict["action"] == "SKIP"
    assert verdict["recommended_team"] is None
    assert verdict["pillars_aligned"] < 1


def test_insufficient_opponent_history_is_skipped(tmp_path, monkeypatch):
    """When one team has < 3 recorded matches, streak/form must not create a PLAY lock."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    records = [
        {"team_a": "TeamTwo", "team_b": "X1", "actual_winner": "TeamTwo"},
        {"team_a": "TeamTwo", "team_b": "X2", "actual_winner": "TeamTwo"},
        {"team_a": "TeamTwo", "team_b": "X3", "actual_winner": "TeamTwo"},
        {"team_a": "TeamTwo", "team_b": "X4", "actual_winner": "TeamTwo"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="NewTeam",
        team_b="TeamTwo",
        odds_a=98,
        odds_b=80,
        tournament="Test T20",
        match_time="07:30 PM IST",
        match_id="test_missing_history",
    )

    assert verdict["action"] == "SKIP"
    assert verdict["recommended_team"] is None
    assert verdict["pattern_rule_name"] == "BALANCED_ROTATION"


def test_independent_multi_source_pillars_qualify_without_100_pct_claim(tmp_path, monkeypatch):
    """Fresh v9 convergence (Extreme 5L+ streak + MCC Law 13 Visiting Caller) qualifies cleanly with honest 53-56% probabilities."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    # Both teams have >= 4 matches; Beta has 5L streak (snap rebound +1.0) AND is Away Caller (+0.8) -> 1.8 convergence!
    records = [
        # Reverse-chronological order (newest first)
        {"team_a": "Beta", "team_b": "Other1", "actual_winner": "Other1"},
        {"team_a": "Beta", "team_b": "Other2", "actual_winner": "Other2"},
        {"team_a": "Beta", "team_b": "Other3", "actual_winner": "Other3"},
        {"team_a": "Beta", "team_b": "Other4", "actual_winner": "Other4"},
        {"team_a": "Beta", "team_b": "Other5", "actual_winner": "Other5"},
        {"team_a": "Alpha", "team_b": "Other6", "actual_winner": "Alpha"},
        {"team_a": "Alpha", "team_b": "Other7", "actual_winner": "Other7"},
        {"team_a": "Alpha", "team_b": "Other8", "actual_winner": "Alpha"},
        {"team_a": "Alpha", "team_b": "Other9", "actual_winner": "Other9"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha",
        team_b="Beta",
        odds_a=98,
        odds_b=80,
        tournament="Beta tour of Alpha 2026",
        match_time="07:30 PM IST",
        match_id="test_true_multi_source",
    )

    assert verdict["engine_version"] == 9
    assert verdict["action"] == "PLAY"
    assert verdict["verdict_tier"] == "SUPER_LOCK"
    assert verdict["recommended_team"] == "Beta"
    assert 54 <= verdict["confidence_pct"] <= 56
    assert verdict["pillars_aligned"] >= 2
    assert "100% SATIK" not in verdict["stake_rating"].upper()
    assert "100% SATIK" not in verdict["consensus_badge"].upper()


def test_historical_archive_merges_multiyear_dedups_and_filters_bad_rows(tmp_path):
    """Multi-year archive merges 2024-2026 records, deduplicates, and drops synthetic/corrupt rows."""
    log_path = tmp_path / "toss_results_log.json"
    archive_path = tmp_path / "historical_toss_archive.json"
    db_path = tmp_path / "toss_analytics.db"

    log_records = [
        {"match_date": "2026-11-20", "tournament": "IPL", "team_a": "MI", "team_b": "CSK", "actual_winner": "MI"},
    ]
    archive_records = [
        {"match_date": "2025-04-10", "tournament": "IPL", "team_a": "MI", "team_b": "CSK", "actual_winner": "CSK"},
        # Duplicate of log_records (same date + pair) should not double-count
        {"match_date": "2026-11-20", "tournament": "IPL", "team_a": "CSK", "team_b": "MI", "actual_winner": "CSK"},
    ]
    log_path.write_text(json.dumps(log_records), encoding="utf-8")
    archive_path.write_text(json.dumps(archive_records), encoding="utf-8")

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE historical_match_statistics ("
        "id TEXT, match_date TEXT, tournament_name TEXT, team_a_name TEXT, team_b_name TEXT, "
        "toss_winner_name TEXT, toss_decision TEXT, match_format TEXT)"
    )
    db_rows = [
        ("r1", "2024-04-01", "IPL", "MI", "CSK", "MI", "Bat", "T20"),
        # Polluted rows that must be rejected:
        ("bad1", "2025-01-02", "league_intl", "team_csk", "team_mi", "team_mi", "Bat", "T20"),
        ("bad2", "2026-10-30", "T20", "India", "India", "India", "Bat", "T20"),
        ("bad3", "2026-10-30", "T20", "A", "B", "Skipped (50-50 Neutral)", "Bat", "T20"),
        ("bad4", "2026-11-01", "Hong Kong Sixes 2026", "India", "Pakistan", "India", "Bat", "T20"),
    ]
    conn.executemany("INSERT INTO historical_match_statistics VALUES (?,?,?,?,?,?,?,?)", db_rows)
    conn.commit()
    conn.close()

    merged = historical_archive.load_merged_toss_records(
        log_file=str(log_path),
        archive_file=str(archive_path),
        db_file=str(db_path),
    )

    # Should contain exactly 3 valid unique matches: 2026-11-20 (from log), 2025-04-10, 2024-04-01
    assert len(merged) == 3
    assert [r["match_date"] for r in merged] == ["2026-11-20", "2025-04-10", "2024-04-01"]
    assert merged[0]["actual_winner"] == "MI"


def test_post_toss_telegram_result_does_not_trigger_pillar2(tmp_path, monkeypatch):
    """Post-toss Telegram WON THE TOSS feed must never inflate pre-toss Pillar 2 consensus."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    records = [
        {"team_a": "Alpha", "team_b": "Beta", "actual_winner": "Beta"},
        {"team_a": "Alpha", "team_b": "Beta", "actual_winner": "Beta"},
        {"team_a": "Beta", "team_b": "X1", "actual_winner": "Beta"},
        {"team_a": "Beta", "team_b": "X2", "actual_winner": "X2"},
        {"team_a": "Alpha", "team_b": "X3", "actual_winner": "Alpha"},
        {"team_a": "Alpha", "team_b": "X4", "actual_winner": "X4"},
        {"team_a": "Alpha", "team_b": "X5", "actual_winner": "X5"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(
        toss_load_provider,
        "get_memoized_tg_feed",
        lambda: [{"winner_raw": "Beta", "decision": "Bowl", "post_iso": "2026-11-24T10:00:00Z"}],
    )

    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha",
        team_b="Beta",
        odds_a=98,
        odds_b=80,
        tournament="Test T20",
        match_time="12:00 PM IST",
        match_id="test_no_tg_result_abuse",
    )

    assert not any("Telegram" in p for p in verdict["active_pillars_list"])


def test_empirical_rule_backtest_returns_structured_rows(tmp_path):
    """Empirical backtest runs chronologically without lookahead and summarizes rule stats."""
    log_path = tmp_path / "toss_results_log.json"
    archive_path = tmp_path / "historical_toss_archive.json"
    db_path = tmp_path / "none.db"

    records = [
        {"match_date": "2026-11-04", "team_a": "A", "team_b": "B", "actual_winner": "A"},
        {"match_date": "2026-11-03", "team_a": "A", "team_b": "B", "actual_winner": "A"},
        {"match_date": "2026-11-02", "team_a": "A", "team_b": "B", "actual_winner": "A"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    archive_path.write_text("[]", encoding="utf-8")

    bt = historical_archive.run_empirical_rule_backtest(
        log_file=str(log_path),
        archive_file=str(archive_path),
        db_file=str(db_path),
    )
    assert bt["matches_evaluated"] == 3
    h2h_row = next(r for r in bt["rules"] if r["Rule"] == "H2H_DOMINANCE")
    assert h2h_row["Wins"] == 1
    assert h2h_row["Total"] == 1
    assert h2h_row["Win %"] == 100.0


def test_value_lean_unlocks_on_two_independent_pillars_with_win_pct(tmp_path, monkeypatch):
    """Single extreme 5+ streak unlocks v9 VALUE_LEAN (~53% Model Win) while Form-only stays SKIP."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    # Both teams >= 4 matches: Alpha has 5L slump (extreme rebound +1.0 -> VALUE_LEAN on Alpha), Beta is 3W-2L (60%)
    records = [
        {"team_a": "Alpha", "team_b": "X1", "actual_winner": "X1"},
        {"team_a": "Alpha", "team_b": "X2", "actual_winner": "X2"},
        {"team_a": "Alpha", "team_b": "X3", "actual_winner": "X3"},
        {"team_a": "Alpha", "team_b": "X4", "actual_winner": "X4"},
        {"team_a": "Alpha", "team_b": "X5", "actual_winner": "X5"},
        {"team_a": "Beta", "team_b": "Y1", "actual_winner": "Beta"},
        {"team_a": "Beta", "team_b": "Y2", "actual_winner": "Y2"},
        {"team_a": "Beta", "team_b": "Y3", "actual_winner": "Beta"},
        {"team_a": "Beta", "team_b": "Y4", "actual_winner": "Beta"},
        {"team_a": "Beta", "team_b": "Y5", "actual_winner": "Y5"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))

    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha",
        team_b="Beta",
        odds_a=98,
        odds_b=80,
        tournament="Test T20",
        match_time="12:00 PM IST",
        match_id="test_value_lean_2_pillars",
    )

    assert verdict["engine_version"] == 9
    assert verdict["action"] == "PLAY"
    assert verdict["verdict_tier"] == "SUPER_LOCK"
    assert verdict["recommended_team"] == "Alpha"
    assert 53 <= verdict["confidence_pct"] <= 55
    assert verdict["team_a_win_pct"] == 0.0
    assert verdict["team_b_win_pct"] == 60.0
    assert "60%" in verdict["fav_win_pct_summary"]

    # Also verify Option B Micro Edge tier (0.8 score from MCC Law 13 Away Caller alone -> VALUE_LEAN ~52%)
    verdict_micro = toss_load_provider.compute_multi_source_toss_load(
        team_a="Beta",
        team_b="NewVisitor",
        odds_a=98,
        odds_b=80,
        tournament="NewVisitor tour of Beta 2027",
        match_time="01:30 PM IST",
        match_id="test_option_b_micro_edge",
    )
    assert verdict_micro["action"] == "PLAY"
    assert verdict_micro["verdict_tier"] == "VALUE_LEAN"
    assert verdict_micro["recommended_team"] == "NewVisitor"
    assert verdict_micro["confidence_pct"] == 52


def test_fuzzy_match_blocks_a_team_u19_and_state_leakage():
    """Senior/state teams must never pollute A-team, U19, Women, State, or distinct Franchise Win%/H2H records."""
    assert toss_load_provider.match_teams_fuzzy("Pakistan", "Pakistan A") is False
    assert toss_load_provider.match_teams_fuzzy("Bangladesh", "Bangladesh A") is False
    assert toss_load_provider.match_teams_fuzzy("India", "India Women") is False
    assert toss_load_provider.match_teams_fuzzy("India", "India Under-19") is False
    assert toss_load_provider.match_teams_fuzzy("Australia", "South Australia") is False
    assert toss_load_provider.match_teams_fuzzy("Haryana", "Haryana Phoenix") is False
    assert toss_load_provider.match_teams_fuzzy("Andhra", "Andhra Warriors") is False
    assert toss_load_provider.match_teams_fuzzy("Chandigarh", "Chandigarh Royal Strikers") is False
    assert toss_load_provider.match_teams_fuzzy("Kathmandu Gurkhas", "Kathmandu Gorkhas") is True


def test_save_toss_result_resolves_pending_by_same_date_and_pair(tmp_path, monkeypatch):
    """External CREX/Cricbuzz match_id must resolve existing Pending GamingHelper row on same date."""
    from core.engine import toss_results_manager as trm

    res_file = tmp_path / "toss_results_log.json"
    initial = [
        {
            "match_id": "41271",
            "match_name": "Royal Oman Stallions vs Mustafa Fragrance",
            "tournament": "Oman D20 League 2026",
            "toss_time_ist": "03:25 PM IST",
            "match_date": "2026-11-26",
            "team_a": "Royal Oman Stallions",
            "team_b": "Mustafa Fragrance",
            "recommended_team": "Mustafa Fragrance",
            "stake_rating": "⚡ VALUE LEAN",
            "actual_winner": "Pending Confirmation",
            "toss_decision": "Pending",
            "outcome": "PENDING",
            "outcome_label": "⏳ PENDING",
            "is_manual": False,
        }
    ]
    res_file.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(trm, "RESULTS_FILE", str(res_file))
    monkeypatch.setattr(trm, "_TOSS_RESULTS_CACHE", {"mtime": 0, "data": []})

    saved = trm.save_toss_result(
        match_id="crex_2OQ_m2",
        match_name="Royal Oman Stallions vs Mustafa Fragrance Strikers, Oman D20 Match 2",
        tournament="Oman D20 League 2026",
        toss_time_ist="12:30 PM IST",
        match_date="2026-11-26",
        team_a="Royal Oman Stallions",
        team_b="Mustafa Fragrance Strikers",
        recommended_team=None,
        stake_rating="NORMAL",
        actual_winner="Mustafa Fragrance Strikers",
        toss_decision="Bowl",
        is_manual=False,
    )

    loaded = trm.load_toss_results()
    assert len(loaded) == 1
    assert loaded[0]["match_id"] == "41271"
    assert loaded[0]["outcome"] == "PASS"
    assert saved["actual_winner"] == "Mustafa Fragrance Strikers"


def test_save_toss_result_ignores_stale_non_v8_locked_play(tmp_path, monkeypatch):
    """Stale non-v8 PLAY locks must never flip a SKIPPED match into PLAY inside Tab 2."""
    from core.engine import toss_results_manager as trm

    res_file = tmp_path / "toss_results_log.json"
    locked_file = tmp_path / "toss_predictions_locked.json"
    cache_file = tmp_path / "gaming_helper_matches.json"
    res_file.write_text("[]", encoding="utf-8")
    cache_file.write_text("[]", encoding="utf-8")
    locked_file.write_text(
        json.dumps({"41281": {"action": "PLAY", "recommended_team": "Ireland A", "engine_version": 6}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(trm, "RESULTS_FILE", str(res_file))
    monkeypatch.setattr(trm, "_TOSS_RESULTS_CACHE", {"mtime": 0, "data": []})
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_file))

    rec = trm.save_toss_result(
        match_id="41281",
        match_name="Zimbabwe A vs Ireland A",
        tournament="Ireland A tour of Zimbabwe 2026",
        toss_time_ist="01:00 PM IST",
        match_date="2026-11-27",
        team_a="Zimbabwe A",
        team_b="Ireland A",
        recommended_team=None,
        stake_rating="🟡 SKIP / 50-50 COIN FLIP",
        actual_winner="Zimbabwe A",
        toss_decision="Bowl",
        is_manual=False,
    )

    assert rec["recommended_team"] is None
    assert rec["outcome"] == "SKIPPED"


def test_post_toss_never_flips_skip_to_play(tmp_path, monkeypatch):
    """Post-toss / in-play live odds or server restart must NEVER flip a SKIP match into PLAY."""
    log_path = tmp_path / "historical_toss_archive.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    records = [
        {"match_date": "2026-10-01", "team_a": "Alpha XI", "team_b": "Gamma XI", "actual_winner": "Alpha XI"},
        {"match_date": "2026-10-03", "team_a": "Alpha XI", "team_b": "Delta XI", "actual_winner": "Alpha XI"},
        {"match_date": "2026-10-05", "team_a": "Alpha XI", "team_b": "Epsilon XI", "actual_winner": "Alpha XI"},
        {"match_date": "2026-10-02", "team_a": "Beta XI", "team_b": "Gamma XI", "actual_winner": "Gamma XI"},
        {"match_date": "2026-10-04", "team_a": "Beta XI", "team_b": "Delta XI", "actual_winner": "Delta XI"},
        {"match_date": "2026-10-06", "team_a": "Beta XI", "team_b": "Epsilon XI", "actual_winner": "Epsilon XI"},
        {"match_date": "2026-09-20", "team_a": "Alpha XI", "team_b": "Beta XI", "actual_winner": "Alpha XI"},
        {"match_date": "2026-09-25", "team_a": "Alpha XI", "team_b": "Beta XI", "actual_winner": "Alpha XI"},
    ]
    locked_path.write_text("{}", encoding="utf-8")
    log_path.write_text(json.dumps(records), encoding="utf-8")
    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    # Even with skewed in-play market odds (98 vs 20), is_post_toss=True forces SKIP
    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha XI",
        team_b="Beta XI",
        odds_a=98,
        odds_b=20,
        tournament="Day/Night T20 Series",
        match_time="07:00 PM IST",
        match_id="test_post_toss_999",
        is_post_toss=True,
    )
    assert verdict["action"] == "SKIP"
    assert verdict["recommended_team"] is None
    assert "post-toss" in verdict["punter_rationale"].lower()


def test_merge_backup_toss_results_restores_manual_updates(tmp_path, monkeypatch):
    """Restoring a backup JSON replaces Pending Confirmation with resolved manual updates without duplicates."""
    from core.engine import toss_results_manager as trm

    res_file = tmp_path / "toss_results_log.json"
    initial = [
        {
            "match_id": "41309",
            "match_name": "Australia vs England",
            "tournament": "England tour of Australia 2026",
            "toss_time_ist": "01:10 PM IST",
            "match_date": "2026-11-27",
            "team_a": "Australia",
            "team_b": "England",
            "recommended_team": None,
            "stake_rating": "🟡 SKIP / 50-50 COIN FLIP",
            "actual_winner": "Pending Confirmation",
            "toss_decision": "Pending",
            "outcome": "SKIPPED",
            "outcome_label": "🟡 SKIPPED (50-50 NEUTRAL)",
            "is_manual": False,
        }
    ]
    res_file.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(trm, "RESULTS_FILE", str(res_file))
    monkeypatch.setattr(trm, "_TOSS_RESULTS_CACHE", {"mtime": 0, "data": []})

    backup = [
        {
            "match_id": "41309",
            "match_name": "Australia vs England",
            "tournament": "England tour of Australia 2026",
            "toss_time_ist": "01:10 PM IST",
            "match_date": "2026-11-27",
            "team_a": "Australia",
            "team_b": "England",
            "recommended_team": "England",  # backup had a pick, or could be None; test winner merge cleanly
            "actual_winner": "England",
            "toss_decision": "Bowl",
            "is_manual": True,
        },
        {
            "match_id": "41315",
            "match_name": "India vs New Zealand",
            "tournament": "T20 Series",
            "toss_time_ist": "07:00 PM IST",
            "match_date": "2026-11-27",
            "team_a": "India",
            "team_b": "New Zealand",
            "recommended_team": None,
            "stake_rating": "🟡 SKIP / 50-50 COIN FLIP",
            "actual_winner": "India",
            "toss_decision": "Bat",
            "outcome": "SKIPPED",
            "outcome_label": "🟡 SKIPPED (50-50 NEUTRAL)",
            "is_manual": True,
        },
    ]

    changed = trm.merge_backup_toss_results(backup)
    loaded = trm.load_toss_results()
    assert changed == 2
    assert len(loaded) == 2
    aus_eng = next(r for r in loaded if r["match_id"] == "41309")
    assert aus_eng["actual_winner"] == "England"
    assert aus_eng["toss_decision"] == "Bowl"
    assert aus_eng["is_manual"] is True
    # Since existing canonical entry 41309 was SKIP (recommended_team=None), outcome remains SKIPPED!
    assert aus_eng["recommended_team"] is None
    assert aus_eng["outcome"] == "SKIPPED"


def test_cloud_store_persists_manual_results_across_local_wipe(tmp_path, monkeypatch):
    """Manual Toss Done saved to Cloud DB survives a total local JSON reset/reboot."""
    from core.database import cloud_store
    from core.engine import toss_results_manager as trm

    cloud_db_url = f"sqlite:///{(tmp_path / 'cloud_test.db').as_posix()}"
    res_file = tmp_path / "toss_results_log.json"
    res_file.write_text("[]", encoding="utf-8")

    monkeypatch.setenv("DATABASE_URL", cloud_db_url)
    monkeypatch.setattr(cloud_store, "_ENGINE_CACHE", {})
    monkeypatch.setattr(cloud_store, "_SCHEMA_READY", set())
    monkeypatch.setattr(trm, "RESULTS_FILE", str(res_file))
    monkeypatch.setattr(trm, "DEFAULT_RESULTS_FILE", str(res_file))
    monkeypatch.setattr(trm, "_TOSS_RESULTS_CACHE", {"mtime": 0, "cloud_ts": 0.0, "data": []})

    # 1. User marks match manually -> saved to both local JSON and Cloud DB
    trm.save_toss_result(
        match_id="41350",
        match_name="Team Alpha vs Team Beta",
        tournament="Test Cup",
        toss_time_ist="07:00 PM IST",
        match_date="2026-11-27",
        team_a="Team Alpha",
        team_b="Team Beta",
        recommended_team=None,
        stake_rating="🟡 SKIP / 50-50 COIN FLIP",
        actual_winner="Team Alpha",
        toss_decision="Bat",
        is_manual=True,
    )

    # 2. Simulate server reboot / code push wiping local JSON back to stale Pending
    res_file.write_text(
        json.dumps([
            {
                "match_id": "41350",
                "match_name": "Team Alpha vs Team Beta",
                "tournament": "Test Cup",
                "toss_time_ist": "07:00 PM IST",
                "match_date": "2026-11-27",
                "team_a": "Team Alpha",
                "team_b": "Team Beta",
                "recommended_team": None,
                "stake_rating": "🟡 SKIP / 50-50 COIN FLIP",
                "actual_winner": "Pending Confirmation",
                "toss_decision": "Pending",
                "outcome": "SKIPPED",
                "outcome_label": "🟡 SKIPPED (50-50 NEUTRAL)",
                "is_manual": False,
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setattr(trm, "_TOSS_RESULTS_CACHE", {"mtime": 0, "cloud_ts": 0.0, "data": []})

    # 3. Reload after reboot -> Cloud DB MUST win over stale local Pending!
    reloaded = trm.load_toss_results()
    assert len(reloaded) == 1
    assert reloaded[0]["actual_winner"] == "Team Alpha"
    assert reloaded[0]["toss_decision"] == "Bat"
    assert reloaded[0]["is_manual"] is True

    stat = cloud_store.get_cloud_db_status()
    assert stat["enabled"] is True
    assert stat["connected"] is True
    assert stat["results_count"] == 1


def test_date_pair_lock_survives_id_change_and_opposing_odds(tmp_path, monkeypatch):
    """Post-toss freeze preserves a pre-toss PLAY lock across ID changes and post-toss opposing odds."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    # 1. Pre-toss locks Alpha Vipers as PLAY (Deep H2H 5-1 = 83% + Away Caller in Beta Giants home tour, zero 4L/5L conflict)
    records = [
        {"match_date": "2026-11-05", "team_a": "Beta Giants", "team_b": "Omega XI", "actual_winner": "Beta Giants"},
        {"match_date": "2026-11-04", "team_a": "Alpha Vipers", "team_b": "Omega XI", "actual_winner": "Omega XI"},
        {"match_date": "2026-11-03", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-11-02", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-11-01", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-10-25", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Beta Giants"},
        {"match_date": "2026-10-20", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-10-15", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    # 1. Pre-toss locks Alpha Vipers as PLAY under CREX ID (Deep H2H 5-0 + Away Caller in Beta Giants home tour)
    v1 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha Vipers",
        team_b="Beta Giants",
        odds_a=98,
        odds_b=80,
        tournament="Alpha Vipers tour of Beta Giants 2026",
        match_time="07:25 PM IST",
        match_id="crex_ilt20_alp_bet",
        is_post_toss=False,
        match_date="2026-11-29",
    )
    assert v1["action"] == "PLAY"
    assert v1["recommended_team"] == "Alpha Vipers"

    # 2. Once post-toss (is_post_toss=True), even a new GamingHelper ID + opposing odds keep the pre-toss PLAY frozen
    v2 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha Vipers",
        team_b="Beta Giants",
        odds_a=98,
        odds_b=60,
        tournament="Alpha Vipers tour of Beta Giants 2026",
        match_time="07:25 PM IST",
        match_id="41499",
        is_post_toss=True,
        match_date="2026-11-29",
    )
    assert v2["action"] == "PLAY"
    assert v2["recommended_team"] == "Alpha Vipers"


def test_pre_toss_skip_clears_stale_play_and_tab2_stays_skipped(tmp_path, monkeypatch):
    """If pre-toss opposing odds downgrade Tab 1 from PLAY -> SKIP, Tab 2 MUST record SKIPPED (never stale PLAY)."""
    from core.engine import toss_results_manager as trm

    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"
    res_file = tmp_path / "toss_results_log_out.json"
    res_file.write_text("[]", encoding="utf-8")

    records = [
        {"match_date": "2026-11-05", "team_a": "Beta Giants", "team_b": "Omega XI", "actual_winner": "Beta Giants"},
        {"match_date": "2026-11-04", "team_a": "Alpha Vipers", "team_b": "Omega XI", "actual_winner": "Omega XI"},
        {"match_date": "2026-11-03", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-11-02", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-11-01", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-10-25", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Beta Giants"},
        {"match_date": "2026-10-20", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-10-15", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])
    monkeypatch.setattr(trm, "RESULTS_FILE", str(res_file))
    monkeypatch.setattr(trm, "_TOSS_RESULTS_CACHE", {"mtime": 0, "cloud_ts": 0.0, "data": []})

    # 1. Night before: neutral odds + Deep H2H + Away Caller give PLAY
    v1 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha Vipers",
        team_b="Beta Giants",
        odds_a=98,
        odds_b=80,
        tournament="Alpha Vipers tour of Beta Giants 2026",
        match_time="07:25 PM IST",
        match_id="41501",
        is_post_toss=False,
        match_date="2026-11-29",
    )
    assert v1["action"] == "PLAY"

    # 2. Morning pre-toss: opposing market odds [GG] 60 turn Tab 1 into SKIP -> MUST update locked vault to SKIP!
    v2 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha Vipers",
        team_b="Beta Giants",
        odds_a=98,
        odds_b=60,
        tournament="Alpha Vipers tour of Beta Giants 2026",
        match_time="07:25 PM IST",
        match_id="41501",
        is_post_toss=False,
        match_date="2026-11-29",
    )
    assert v2["action"] == "SKIP"

    # 3. Post-toss Tab 2 save_toss_result must honor the downgraded SKIP, not resurrect last night's PLAY!
    saved = trm.save_toss_result(
        match_id="41501",
        match_name="Alpha Vipers vs Beta Giants",
        tournament="League T20 2026",
        toss_time_ist="07:25 PM IST",
        match_date="2026-11-29",
        team_a="Alpha Vipers",
        team_b="Beta Giants",
        recommended_team=None,
        stake_rating="🟡 SKIP / 50-50 COIN FLIP",
        actual_winner="Beta Giants",
        toss_decision="Bowl",
        is_manual=False,
    )
    assert saved["recommended_team"] is None
    assert saved["outcome"] == "SKIPPED"


def test_save_toss_result_does_not_overwrite_older_date_same_match_name(tmp_path, monkeypatch):
    """Exact match_name on an older date must NOT collide with a new fixture of the same two teams."""
    from core.engine import toss_results_manager as trm

    res_file = tmp_path / "toss_results_log.json"
    initial = [
        {
            "match_id": "39201",
            "match_name": "Andhra vs Mumbai",
            "tournament": "Syed Mushtaq Ali Trophy",
            "toss_time_ist": "12:50 PM IST",
            "match_date": "2026-10-10",
            "team_a": "Andhra",
            "team_b": "Mumbai",
            "recommended_team": None,
            "stake_rating": "🟡 SKIP / 50-50 COIN FLIP",
            "actual_winner": "Andhra",
            "toss_decision": "Bowl",
            "outcome": "SKIPPED",
            "outcome_label": "🟡 SKIPPED (50-50 NEUTRAL)",
            "is_manual": False,
        }
    ]
    res_file.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(trm, "RESULTS_FILE", str(res_file))
    monkeypatch.setattr(trm, "_TOSS_RESULTS_CACHE", {"mtime": 0, "cloud_ts": 0.0, "data": []})

    trm.save_toss_result(
        match_id="41403",
        match_name="Andhra vs Mumbai",
        tournament="Syed Mushtaq Ali Trophy Elite 2026",
        toss_time_ist="12:50 PM IST",
        match_date="2026-11-30",
        team_a="Andhra",
        team_b="Mumbai",
        recommended_team=None,
        stake_rating="🟡 SKIP / 50-50 COIN FLIP",
        actual_winner="Andhra",
        toss_decision="Bowl",
        is_manual=False,
    )

    loaded = trm.load_toss_results()
    assert len(loaded) == 2
    assert {r["match_date"] for r in loaded} == {"2026-10-10", "2026-11-30"}


def test_skip_stays_frozen_without_explicit_sync_and_post_toss_15m(tmp_path, monkeypatch):
    """Once shown as SKIP in v9, background reloads must NEVER flip SKIP -> PLAY unless explicitly synced pre-15m."""
    from datetime import datetime
    from core.providers import gaming_helper_provider as ghp

    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    records = [
        {"match_date": "2026-10-15", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-10-20", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-11-01", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-11-02", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
        {"match_date": "2026-11-03", "team_a": "Alpha Vipers", "team_b": "Beta Giants", "actual_winner": "Alpha Vipers"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    # 1. Morning pre-toss with opposing odds -> locks SKIP
    v1 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha Vipers",
        team_b="Beta Giants",
        odds_a=98,
        odds_b=60,
        tournament="Alpha Vipers tour of Beta Giants 2026",
        match_time="12:50 PM IST",
        match_id="41600",
        is_post_toss=False,
        match_date="2026-11-30",
    )
    assert v1["action"] == "SKIP"

    # 2. Normal reload / Tab 2 rerun (force_reeval=False) even with favorable odds -> stays SKIP!
    v2 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha Vipers",
        team_b="Beta Giants",
        odds_a=60,
        odds_b=98,
        tournament="Alpha Vipers tour of Beta Giants 2026",
        match_time="12:50 PM IST",
        match_id="41600",
        is_post_toss=False,
        match_date="2026-11-30",
        force_reeval=False,
    )
    assert v2["action"] == "SKIP"

    # 3. 15-minute pre-toss freeze gate blocks flip even with force_reeval=True at 12:36 PM for a 12:50 PM toss
    from core.timezone import IST
    monkeypatch.setattr(ghp, "now_ist", lambda: datetime(2026, 11, 30, 12, 36, tzinfo=IST))
    assert ghp._is_match_post_toss("2026-11-30", "12:50 PM IST") is True

    v3 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha Vipers",
        team_b="Beta Giants",
        odds_a=60,
        odds_b=98,
        tournament="Alpha Vipers tour of Beta Giants 2026",
        match_time="12:50 PM IST",
        match_id="41600",
        is_post_toss=True,
        match_date="2026-11-30",
        force_reeval=True,
    )
    assert v3["action"] == "SKIP"


def test_is_valid_v8_play_rejects_legacy_versions():
    """Explicit non-v8 engine versions must NEVER be treated as valid v8 PLAY even with similar labels."""
    from core.engine import toss_results_manager as trm

    assert trm._is_valid_v8_play({
        "action_type": "PLAY",
        "recommended_team": "Adelaide Strikers Women",
        "stake_rating": "💎 HIGH-CONVICTION PICK",
        "engine_version": 7,
    }) is False
    assert trm._is_valid_v8_play({
        "action_type": "PLAY",
        "recommended_team": "Adelaide Strikers Women",
        "stake_rating": "💎 HIGH-CONVICTION GOLDEN PICK (TOP 3-4)",
        "engine_version": 8,
    }) is True


def test_h2h_two_zero_cannot_triple_count_into_top_lock(tmp_path, monkeypatch):
    """A small 2-0 H2H sample must NEVER triple/quadruple-count across Pillars 3+4+5+Anchor into a 75% TOP LOCK."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    # Reverse-chronological records matching SA 54% (7/13) vs BAN 40% (4/10), H2H 2-0, recent 3W-2L vs 2W-3L
    records = [
        {"team_a": "South Africa", "team_b": "Bangladesh", "actual_winner": "South Africa"},
        {"team_a": "South Africa", "team_b": "Other1", "actual_winner": "Other1"},
        {"team_a": "South Africa", "team_b": "Bangladesh", "actual_winner": "South Africa"},
        {"team_a": "South Africa", "team_b": "Other2", "actual_winner": "Other2"},
        {"team_a": "South Africa", "team_b": "Other3", "actual_winner": "South Africa"},
        {"team_a": "South Africa", "team_b": "Other4", "actual_winner": "South Africa"},
        {"team_a": "South Africa", "team_b": "Other5", "actual_winner": "Other5"},
        {"team_a": "South Africa", "team_b": "Other6", "actual_winner": "South Africa"},
        {"team_a": "South Africa", "team_b": "Other7", "actual_winner": "Other7"},
        {"team_a": "South Africa", "team_b": "Other8", "actual_winner": "South Africa"},
        {"team_a": "South Africa", "team_b": "Other9", "actual_winner": "Other9"},
        {"team_a": "South Africa", "team_b": "Other10", "actual_winner": "South Africa"},
        {"team_a": "South Africa", "team_b": "Other11", "actual_winner": "Other11"},
        {"team_a": "Bangladesh", "team_b": "Other4", "actual_winner": "Bangladesh"},
        {"team_a": "Bangladesh", "team_b": "Other5", "actual_winner": "Bangladesh"},
        {"team_a": "Bangladesh", "team_b": "Other6", "actual_winner": "Other6"},
        {"team_a": "Bangladesh", "team_b": "Other7", "actual_winner": "Bangladesh"},
        {"team_a": "Bangladesh", "team_b": "Other8", "actual_winner": "Other8"},
        {"team_a": "Bangladesh", "team_b": "Other9", "actual_winner": "Other9"},
        {"team_a": "Bangladesh", "team_b": "Other10", "actual_winner": "Bangladesh"},
        {"team_a": "Bangladesh", "team_b": "Other11", "actual_winner": "Other11"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="South Africa",
        team_b="Bangladesh",
        odds_a=98,
        odds_b=80,
        tournament="Bangladesh tour of South Africa 2026",
        match_time="01:30 PM IST",
        match_id="test_sa_ban_h2h_2_0",
        is_post_toss=False,
        match_date="2026-12-01",
    )

    assert verdict["pattern_rule_name"] == "H2H_DOMINANCE"
    assert verdict["verdict_tier"] != "SUPER_LOCK"
    assert verdict["confidence_pct"] < 70
    # 2-0 small-sample H2H trap must NEVER unlock a PLAY on South Africa (Bangladesh gets 0.8 Micro Edge as Away Caller)
    assert verdict["recommended_team"] != "South Africa"
    assert verdict["pillars_aligned"] <= 1

    # Even if recent form ALSO flips to 4W-1L, H2H 2-0 still cannot unlock a SUPER_LOCK on South Africa
    records[1]["actual_winner"] = "South Africa"
    log_path.write_text(json.dumps(records), encoding="utf-8")
    verdict_with_form = toss_load_provider.compute_multi_source_toss_load(
        team_a="South Africa",
        team_b="Bangladesh",
        odds_a=98,
        odds_b=80,
        tournament="Bangladesh tour of South Africa 2026",
        match_time="01:30 PM IST",
        match_id="test_sa_ban_h2h_2_0_with_form",
        is_post_toss=False,
        match_date="2026-12-01",
    )
    assert verdict_with_form["verdict_tier"] != "SUPER_LOCK"
    assert verdict_with_form["recommended_team"] != "South Africa"
    assert verdict_with_form["confidence_pct"] < 70
    assert verdict_with_form["pillars_aligned"] <= 1


def test_warriorz_alias_matches_warriors_and_heals_tab2_pass(tmp_path, monkeypatch):
    """'Sharjah Warriors' vs 'Sharjah Warriorz' must evaluate as PASS and self-heal stale FAIL rows."""
    from core.engine import toss_results_manager as trm

    assert pattern_engine.match_teams("Sharjah Warriors", "Sharjah Warriorz") is True
    assert toss_load_provider.match_teams_fuzzy("Sharjah Warriors", "Sharjah Warriorz") is True

    res_file = tmp_path / "toss_results_log.json"
    stale_rows = [
        {
            "match_id": "41650",
            "match_name": "Sharjah Warriorz vs Gulf Giants",
            "tournament": "ILT20 2026",
            "toss_time_ist": "02:30 PM IST",
            "match_date": "2026-12-01",
            "team_a": "Sharjah Warriorz",
            "team_b": "Gulf Giants",
            "recommended_team": "Sharjah Warriors",
            "stake_rating": "⚡ VALUE LEAN (HALF STAKE · 2+ PILLARS)",
            "actual_winner": "Sharjah Warriorz",
            "toss_decision": "Bowl",
            "outcome": "FAIL",
            "outcome_label": "❌ FAIL (MISSED)",
            "is_manual": False,
        },
        {
            "match_id": "41651",
            "match_name": "South Africa vs Bangladesh",
            "tournament": "Bangladesh tour of South Africa 2026",
            "toss_time_ist": "12:55 PM IST",
            "match_date": "2026-12-01",
            "team_a": "South Africa",
            "team_b": "Bangladesh",
            "recommended_team": "South Africa",
            "stake_rating": "💎 VIP",
            "actual_winner": "Bangladesh",
            "toss_decision": "Bat",
            "outcome": "FAIL",
            "outcome_label": "❌ FAIL (MISSED)",
            "is_manual": False,
        },
    ]
    res_file.write_text(json.dumps(stale_rows), encoding="utf-8")
    monkeypatch.setattr(trm, "RESULTS_FILE", str(res_file))
    trm._TOSS_RESULTS_CACHE = {"mtime": 0, "cloud_ts": 0.0, "data": []}

    loaded = trm.load_toss_results()
    by_id = {r["match_id"]: r for r in loaded}
    assert by_id["41650"]["outcome"] == "PASS"
    assert by_id["41650"]["outcome_label"] == "✅ PASS (WON)"
    assert by_id["41651"]["outcome"] == "FAIL"


def test_batch_lock_persistence_coalesces_writes(tmp_path, monkeypatch):
    """batch_lock_persistence must coalesce multiple save_locked_prediction calls into one atomic write."""
    locked_path = tmp_path / "toss_predictions_locked.json"
    locked_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))

    dump_calls = 0
    orig_dump = json.dump

    def counting_dump(obj, fp, *args, **kwargs):
        nonlocal dump_calls
        dump_calls += 1
        return orig_dump(obj, fp, *args, **kwargs)

    monkeypatch.setattr(toss_load_provider.json, "dump", counting_dump)

    with toss_load_provider.batch_lock_persistence():
        for i in range(5):
            toss_load_provider.save_locked_prediction(
                match_id=f"m_{i}",
                verdict={"action": "SKIP", "recommended_team": None, "engine_version": 8},
                team_a=f"Alpha{i}",
                team_b=f"Beta{i}",
                match_date="2026-12-07",
            )
        # Nested batch should NOT trigger early disk flush
        with toss_load_provider.batch_lock_persistence():
            toss_load_provider.save_locked_prediction(
                match_id="m_nested",
                verdict={"action": "PLAY", "recommended_team": "Gamma", "engine_version": 8},
                team_a="Gamma",
                team_b="Delta",
                match_date="2026-12-07",
            )
        assert dump_calls == 0

    assert dump_calls == 1
    saved = json.loads(locked_path.read_text(encoding="utf-8"))
    assert saved["m_0"]["action"] == "SKIP"
    assert saved["m_nested"]["recommended_team"] == "Gamma"


def test_muscat_thunderers_matches_thunders_and_refreshes_h2h_on_sync(tmp_path, monkeypatch):
    """'Muscat Thunderers' must match 'Muscat Thunders' (never 'Qurum Thunders') and refresh stale H2H on force_reeval."""
    assert pattern_engine.match_teams("Muscat Thunderers", "Muscat Thunders") is True
    assert toss_load_provider.match_teams_fuzzy("Muscat Thunderers", "Muscat Thunders") is True
    assert pattern_engine.match_teams("Muscat Thunderers", "Qurum Thunders") is False
    assert toss_load_provider.match_teams_fuzzy("Muscat Thunderers", "Qurum Thunders") is False
    assert toss_load_provider.match_teams_fuzzy("Karnali Province Women", "Karnali Women") is True
    assert toss_load_provider.match_teams_fuzzy("Bagmati Province Women", "Bagmati Women") is True
    assert toss_load_provider.match_teams_fuzzy("Western Province Women", "Eastern Province Women") is False
    assert toss_load_provider.match_teams_fuzzy("Western Province", "Western Warriors") is False
    assert toss_load_provider.match_teams_fuzzy("Abu Dhabi", "Abu Dhabi Knight Riders") is False
    assert toss_load_provider.match_teams_fuzzy("Himachal Pradesh", "Himachal Pradesh Under-19s") is False
    assert toss_load_provider.match_teams_fuzzy("Hong Kong", "Hong Kong Cricket Club") is False
    assert toss_load_provider.match_teams_fuzzy("Hong Kong", "Hong Kong, China") is True
    assert toss_load_provider.match_teams_fuzzy("United States Women", "United States of America Women") is True

    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"
    log_path.write_text("[]", encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    # First post-toss lock happens while prior H2H is still unresolved -> locks SKIP + H2H 0-0
    v1 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Muscat Thunderers",
        team_b="Majees Titans",
        odds_a=98,
        odds_b=80,
        tournament="Oman D20 League 2026",
        match_time="01:30 PM IST",
        match_id="oman_h2h_1",
        is_post_toss=True,
        match_date="2026-12-12",
        force_reeval=False,
    )
    assert v1["action"] == "SKIP"
    assert v1["h2h_summary"] == "H2H 0-0"

    # Prior match resolved under 'Muscat Thunders vs Majees Titans'
    records = [
        {"team_a": "Muscat Thunders", "team_b": "Majees Titans", "actual_winner": "Majees Titans"}
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")

    # Sync (force_reeval=True) refreshes display H2H 0-1 cleanly while keeping locked SKIP intact
    v2 = toss_load_provider.compute_multi_source_toss_load(
        team_a="Muscat Thunderers",
        team_b="Majees Titans",
        odds_a=98,
        odds_b=80,
        tournament="Oman D20 League 2026",
        match_time="01:30 PM IST",
        match_id="oman_h2h_1",
        is_post_toss=True,
        match_date="2026-12-12",
        force_reeval=True,
    )
    assert v2["action"] == "SKIP"
    assert v2["h2h_summary"] == "H2H 0-1"
    assert "H2H 0-1" in v2["fav_win_pct_summary"]


def test_strict_men_women_tournament_and_crex_isolation(tmp_path, monkeypatch):
    """Men and Women records/tournaments must NEVER mix across stats, H2H, or CREX pair matching."""
    from core.providers import crex_provider

    assert crex_provider._team_match("India Women", "India") is False
    assert crex_provider.is_match_pair("India Women", "Australia Women", "India", "Australia") is False
    assert pattern_engine.normalize_gender_team_name("Karnali Province", "Nepal Women's Trophy") == "Karnali Province Women"
    assert pattern_engine.normalize_gender_team_name("Karnali Province", "Nepal Premier League") == "Karnali Province"

    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"
    # Even if a Women's tournament row lacked 'Women' on team names, tournament gender must keep it isolated from Men's
    records = [
        {
            "team_a": "Australia",
            "team_b": "India",
            "tournament": "Women's T20 World Cup 2026",
            "actual_winner": "Australia",
        },
        {
            "team_a": "Karnali",
            "team_b": "Bagmati",
            "tournament": "Women's Premier Trophy 2026",
            "actual_winner": "Karnali",
        },
        {
            "team_a": "Karnali",
            "team_b": "Bagmati",
            "tournament": "Nepal Men's Premier Trophy 2026",
            "actual_winner": "Bagmati",
        },
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    # Men's Australia vs India must see 0/0 (never bleed Women's T20 World Cup row)
    men_gt = toss_load_provider.get_ground_truth_history("Australia", "India", tournament="Border-Gavaskar Trophy")
    assert men_gt == (0, 0, 0, 0, 0, 0)

    # Women's Karnali Province Women vs Bagmati Province Women must only see the Women's row (1-0, not Men's 0-1)
    women_gt = toss_load_provider.get_ground_truth_history(
        "Karnali Province Women", "Bagmati Province Women", tournament="Women's Premier Trophy 2026"
    )
    assert women_gt == (1, 0, 0, 1, 1, 0)

    # Men's Karnali Province vs Bagmati Province must only see the Men's row (0-1, not Women's 1-0)
    men_karnali_gt = toss_load_provider.get_ground_truth_history(
        "Karnali Province", "Bagmati Province", tournament="Nepal Men's Premier Trophy 2026"
    )
    assert men_karnali_gt == (0, 1, 1, 0, 0, 1)


def test_h2h_summary_matches_left_right_team_display_order(tmp_path, monkeypatch):
    """When favored team is Team B (placed first in fav_win_pct_summary), H2H must show H2H_B-H2H_A, not backwards H2H_A-H2H_B."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    # Mustafa Fragrance (Team A) is 3/4 (75%) incl. 1-0 H2H win vs Royal Oman Stallions (Team B, 0/4 0% = 4L snap)
    records = [
        {"team_a": "Royal Oman Stallions", "team_b": "Mustafa Fragrance", "tournament": "Oman D20 League 2026", "actual_winner": "Mustafa Fragrance"},
        {"team_a": "Royal Oman Stallions", "team_b": "Other1", "tournament": "Oman D20 League 2026", "actual_winner": "Other1"},
        {"team_a": "Royal Oman Stallions", "team_b": "Other2", "tournament": "Oman D20 League 2026", "actual_winner": "Other2"},
        {"team_a": "Royal Oman Stallions", "team_b": "Other3", "tournament": "Oman D20 League 2026", "actual_winner": "Other3"},
        {"team_a": "Mustafa Fragrance", "team_b": "Other4", "tournament": "Oman D20 League 2026", "actual_winner": "Mustafa Fragrance"},
        {"team_a": "Mustafa Fragrance", "team_b": "Other5", "tournament": "Oman D20 League 2026", "actual_winner": "Mustafa Fragrance"},
        {"team_a": "Mustafa Fragrance", "team_b": "Other6", "tournament": "Oman D20 League 2026", "actual_winner": "Other6"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="Mustafa Fragrance",
        team_b="Royal Oman Stallions",
        odds_a=98,
        odds_b=80,
        tournament="Oman D20 League 2026",
        match_time="07:30 PM IST",
        match_id="test_oman_swap_h2h",
        is_post_toss=False,
        match_date="2026-12-12",
    )

    assert verdict["fav_win_pct_summary"].startswith("Royal Oman Stallions: 0/4 (0%) vs Mustafa Fragrance: 3/4 (75%)")
    assert verdict["h2h_summary"] == "H2H 0-1"
    assert "H2H 0-1" in verdict["fav_win_pct_summary"]


def test_historical_archive_rejects_unverified_and_mixed_tier_or_gender_rows():
    """Archive validator must exclude Unverified outcomes and corrupt mixed Men/Women or Senior/U19 rows."""
    assert historical_archive._is_valid_historical_record({
        "team_a": "Alpha", "team_b": "Beta", "actual_winner": "Unverified (Past Match)", "tournament": "T20"
    }) is False
    assert historical_archive._is_valid_historical_record({
        "team_a": "Himachal Pradesh", "team_b": "Melbourne Renegades Women", "actual_winner": "Melbourne Renegades Women", "tournament": "T20"
    }) is False
    assert historical_archive._is_valid_historical_record({
        "team_a": "Saurashtra Under-19s", "team_b": "Mumbai Indians", "actual_winner": "Saurashtra Under-19s", "tournament": "BCCI Under-19s Trophy"
    }) is False
    assert historical_archive._is_valid_historical_record({
        "team_a": "Royal Oman Stallions", "team_b": "Mustafa Fragrance", "actual_winner": "Mustafa Fragrance", "tournament": "Oman D20 League 2026"
    }) is True


def test_south_africa_csa_franchise_aliases_preserve_gender_isolation():
    """Northern Cape <-> Northern Cape Heat and Garden Route Badgers <-> South Western Districts/SWD must match without breaking Women isolation."""
    assert pattern_engine.match_teams("Northern Cape", "Northern Cape Heat") is True
    assert pattern_engine.match_teams("Garden Route Badgers", "South Western Districts") is True
    assert pattern_engine.match_teams("Garden Route Badgers", "SWD") is True
    assert pattern_engine.match_teams("Garden Route Badgers", "South Western Districts Women") is False
    assert pattern_engine.match_teams("Northern Cape Women", "Northern Cape Heat") is False


def test_crex_series_sync_prioritizes_active_fixture_h2h_candidates(tmp_path, monkeypatch):
    """Completed matches between active fixture teams must outrank unrelated recent series so H2H is not dropped by cap."""
    import os
    from core.providers import crex_provider
    from core.engine import toss_results_manager as _trm

    # Build a minimal CREX SSR state for active series with Bahrain vs Nepal A (Dec 7) + 85 unrelated Dec 12 matches
    active_fixtures = [
        {"t1_name": "Bahrain", "t2_name": "Nepal A", "sf": "S1", "series": "Gelephu T20I"},
    ]
    matches_s1 = [{"mn": 7, "mf": "m_bhr_nepa", "status": 2, "t1f": "BHR", "t2f": "NEPA", "date": "12/07/2026"}]
    for idx in range(85):
        matches_s1.append({"mn": 100 + idx, "mf": f"m_other_{idx}", "status": 2, "t1f": "OT1", "t2f": "OT2", "date": "12/12/2026"})

    ssr_series = json.dumps({
        "getHomeMapData": {"t": [
            {"f_key": "BHR", "n": "Bahrain"},
            {"f_key": "NEPA", "n": "Nepal A"},
            {"f_key": "OT1", "n": "Other Team 1"},
            {"f_key": "OT2", "n": "Other Team 2"},
        ]},
        "getSeriesOverview": {"i2": matches_s1, "i5": []},
    })
    ssr_match = json.dumps({
        "getPostMatchData": {"toss_team": "NEPA", "chose_to": 1},
    })

    fetched_urls = []

    class _FakeResp:
        def __init__(self, body: str):
            self._body = body.encode("utf-8")
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return self._body

    def _fake_urlopen(req, timeout=8):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        fetched_urls.append(url)
        if "/series/" in url:
            return _FakeResp(f'<script id="app-root-state" type="application/json">{ssr_series}</script>')
        return _FakeResp(f'<script id="app-root-state" type="application/json">{ssr_match}</script>')

    log_path = tmp_path / "toss_results_log.json"
    log_path.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(crex_provider, "fetch_crex_fixtures", lambda force_refresh=False: active_fixtures)
    monkeypatch.setattr(crex_provider.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(crex_provider, "_SERIES_SYNC_CACHE", {"ts": 0.0, "val": 0})
    monkeypatch.setattr(crex_provider, "_SKIPPED_SERIES_MIDS", set())
    monkeypatch.setattr(_trm, "_cloud_sync_active", lambda: False)

    orig_join = os.path.join
    monkeypatch.setattr(os.path, "join", lambda *parts: str(log_path) if parts and parts[-1] == "toss_results_log.json" else orig_join(*parts))

    added = crex_provider.sync_active_series_history_from_crex(force=True)
    assert added == 80
    assert any("m_bhr_nepa" in u for u in fetched_urls)


def test_legends_masters_champions_and_rising_stars_stay_isolated_and_tosslog_shadows_blocked(tmp_path):
    """Legends/Masters/Champions teams must not bleed into Senior teams, Rising Stars isolates A-teams, and tosslog_ shadows are suppressed."""
    from core.providers import gaming_helper_provider

    assert pattern_engine.match_teams("Delhi", "Delhi Legends") is False
    assert pattern_engine.match_teams("Bangladesh", "Bangladesh Legends") is False
    assert pattern_engine.match_teams("India", "India Champions") is False
    assert pattern_engine.match_teams("England", "England Champions") is False
    assert pattern_engine.match_teams("South Africa", "South Africa Masters") is False

    parsed = gaming_helper_provider.parse_gaming_helper_matches([
        {
            "id": "test_rising_1",
            "team_one_name": "India",
            "team_two_name": "Sri Lanka",
            "match_title": "India vs Sri Lanka, Men&s;s Asia Cup Rising Stars 2026",
            "match_time": ["19:25", "19:30"],
            "win_ratio": ["98", "80"],
            "match_date": "2026-12-13",
        },
        {
            "id": "test_csa_heat_1",
            "team_one_name": "Garden Route Badgers",
            "team_two_name": "Northern Cape",
            "match_title": "Garden Route Badgers vs Northern Cape Heat",
            "match_time": ["13:25", "13:30"],
            "win_ratio": ["98", "80"],
            "match_date": "2026-12-13",
        },
    ])
    assert parsed[0]["tournament_name"] == "Men's Asia Cup Rising Stars 2026"
    assert parsed[0]["team_a_name"] == "India A"
    assert parsed[0]["team_b_name"] == "Sri Lanka A"
    assert parsed[1]["tournament_name"] != "Heat"

    # Verify load_merged_toss_records blocks corrupt tosslog_<id> shadow records when <id> exists in log
    lf = tmp_path / "log.json"
    af = tmp_path / "arch.json"
    df = tmp_path / "none.db"
    lf.write_text(json.dumps([{
        "match_id": "40147", "match_date": "2026-10-29", "tournament": "Senior Women",
        "team_a": "Himachal Pradesh Women", "team_b": "Rajasthan Women", "actual_winner": "Himachal Pradesh Women"
    }]), encoding="utf-8")
    af.write_text(json.dumps([{
        "match_id": "tosslog_40147", "match_date": "2026-10-29", "tournament": "WBBL",
        "team_a": "Himachal Pradesh", "team_b": "Melbourne Renegades Women", "actual_winner": "Melbourne Renegades Women"
    }]), encoding="utf-8")
    recs = historical_archive.load_merged_toss_records(str(lf), str(af), str(df))
    assert len(recs) == 1
    assert recs[0]["match_id"] == "40147"


def test_crex_team_match_isolates_tiers_and_stale_cache_does_not_relabel_senior_odi(monkeypatch):
    """CREX matcher must not bleed Senior teams into A/U19/Legends or inherit stale Nov fixtures."""
    from core.providers import crex_provider, gaming_helper_provider

    assert crex_provider._team_match("India", "India A") is False
    assert crex_provider._team_match("India", "India Under-19") is False
    assert crex_provider._team_match("India", "India Legends") is False
    assert crex_provider._team_match("Australia", "South Australia") is False
    assert pattern_engine.match_teams("Easterns", "Eastern Storm") is True
    assert pattern_engine.match_teams("Mpumalanga", "Mpumalanga Rhinos") is True

    # Stale 2026-11-26 Rising Stars fixture in CREX cache must NOT hijack today's India vs Sri Lanka 1st ODI
    stale_crex = [{
        "t1_name": "Sri Lanka A",
        "t2_name": "India A",
        "series": "Men's Asia Cup Rising Stars 2026",
        "date": "2026-11-26",
        "back": 76,
        "lay": 78,
        "fav_team": "Sri Lanka A",
    }]
    monkeypatch.setattr(crex_provider, "fetch_crex_fixtures", lambda force_refresh=False: stale_crex)
    parsed = gaming_helper_provider.parse_gaming_helper_matches([{
        "id": "test_41895_isolated",
        "team_one_name": "India",
        "team_two_name": "Sri Lanka",
        "match_title": "India vs Sri Lanka",
        "match_time": ["13:25", "13:30"],
        "win_ratio": ["98", "80"],
        "match_date": "2026-12-13",
    }])
    assert parsed[0]["team_a_name"] == "India"
    assert parsed[0]["team_b_name"] == "Sri Lanka"
    assert parsed[0]["tournament_name"] != "Men's Asia Cup Rising Stars 2026"


def test_hardened_analysis_blocks_dn_double_count_h2h_conflict_and_weak_career_winpct(tmp_path, monkeypatch):
    """D/N Pillar 4 must not double-count 4/5 form, opposing H2H must block PLAY, and lower career Win% must not unlock PLAY without odds."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    # Alpha: 4W-1L recent (5 matches -> 80%) vs Beta: 2W-3L (5 matches -> 40%), H2H 0-2 favoring Beta (Beta won both H2H earlier!)
    # Night match (07:30 PM IST) with flat odds (98 vs 80):
    # Opposing H2H (Beta leads 2-0) + D/N sample < 8 must block any fake SUPER_LOCK or PLAY on Alpha!
    records = [
        {"match_date": "2026-12-10", "team_a": "Alpha", "team_b": "X1", "actual_winner": "Alpha"},
        {"match_date": "2026-12-09", "team_a": "Alpha", "team_b": "X2", "actual_winner": "Alpha"},
        {"match_date": "2026-12-08", "team_a": "Alpha", "team_b": "X3", "actual_winner": "Alpha"},
        {"match_date": "2026-12-07", "team_a": "Alpha", "team_b": "X4", "actual_winner": "Alpha"},
        {"match_date": "2026-12-06", "team_a": "Beta", "team_b": "Y1", "actual_winner": "Y1"},
        {"match_date": "2026-12-05", "team_a": "Beta", "team_b": "Y2", "actual_winner": "Y2"},
        {"match_date": "2026-12-04", "team_a": "Beta", "team_b": "Y3", "actual_winner": "Y3"},
        {"match_date": "2026-12-03", "team_a": "Alpha", "team_b": "Beta", "actual_winner": "Beta"},
        {"match_date": "2026-12-02", "team_a": "Alpha", "team_b": "Beta", "actual_winner": "Beta"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    v_opposing_h2h = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha",
        team_b="Beta",
        odds_a=98,
        odds_b=80,
        tournament="League T20 2026",
        match_time="07:30 PM IST",
        match_id="test_opposing_h2h_block",
        match_date="2026-12-17",
    )
    assert v_opposing_h2h["action"] == "SKIP"
    assert v_opposing_h2h["verdict_tier"] != "SUPER_LOCK"

    # Case 2: Career Win% conflict — Gamma has 4/5 recent (80%) + 3W streak, but 4/10 overall (40%) vs Delta 6/10 overall (60%), H2H 0-0
    records_career = [
        {"match_date": "2026-12-10", "team_a": "Gamma", "team_b": "A1", "actual_winner": "Gamma"},
        {"match_date": "2026-12-09", "team_a": "Gamma", "team_b": "A2", "actual_winner": "Gamma"},
        {"match_date": "2026-12-08", "team_a": "Gamma", "team_b": "A3", "actual_winner": "Gamma"},
        {"match_date": "2026-12-07", "team_a": "Gamma", "team_b": "A4", "actual_winner": "A4"},
        {"match_date": "2026-12-06", "team_a": "Gamma", "team_b": "A5", "actual_winner": "Gamma"},
        {"match_date": "2026-12-05", "team_a": "Gamma", "team_b": "A6", "actual_winner": "A6"},
        {"match_date": "2026-12-04", "team_a": "Gamma", "team_b": "A7", "actual_winner": "A7"},
        {"match_date": "2026-12-03", "team_a": "Gamma", "team_b": "A8", "actual_winner": "A8"},
        {"match_date": "2026-12-02", "team_a": "Gamma", "team_b": "A9", "actual_winner": "A9"},
        {"match_date": "2026-12-01", "team_a": "Gamma", "team_b": "A10", "actual_winner": "A10"},
        {"match_date": "2026-12-10", "team_a": "Delta", "team_b": "B1", "actual_winner": "Delta"},
        {"match_date": "2026-12-09", "team_a": "Delta", "team_b": "B2", "actual_winner": "B2"},
        {"match_date": "2026-12-08", "team_a": "Delta", "team_b": "B3", "actual_winner": "B3"},
        {"match_date": "2026-12-07", "team_a": "Delta", "team_b": "B4", "actual_winner": "Delta"},
        {"match_date": "2026-12-06", "team_a": "Delta", "team_b": "B5", "actual_winner": "Delta"},
        {"match_date": "2026-12-05", "team_a": "Delta", "team_b": "B6", "actual_winner": "Delta"},
        {"match_date": "2026-12-04", "team_a": "Delta", "team_b": "B7", "actual_winner": "Delta"},
        {"match_date": "2026-12-03", "team_a": "Delta", "team_b": "B8", "actual_winner": "Delta"},
        {"match_date": "2026-12-02", "team_a": "Delta", "team_b": "B9", "actual_winner": "B9"},
        {"match_date": "2026-12-01", "team_a": "Delta", "team_b": "B10", "actual_winner": "B10"},
    ]
    log_path.write_text(json.dumps(records_career), encoding="utf-8")
    v_career = toss_load_provider.compute_multi_source_toss_load(
        team_a="Gamma",
        team_b="Delta",
        odds_a=98,
        odds_b=80,
        tournament="League T20 2026",
        match_time="07:30 PM IST",
        match_id="test_career_conflict_block",
        match_date="2026-12-17",
    )
    assert v_career["action"] == "SKIP"
    assert v_career["pillars_aligned"] < 2


def test_h2h_dominance_not_overwritten_by_opposing_2w_momentum(tmp_path, monkeypatch):
    """Opposing +2W momentum must never overwrite active H2H_DOMINANCE in Pattern Rule (e.g. DC vs GG)."""
    log_path = tmp_path / "toss_results_log.json"
    records = [
        # Reverse chronological (newest first)
        # DC last 5: L-W-W-L-L (2L), GG last 5: W-W-L-W-W (+2W), and DC won last 2 H2H against GG!
        {"match_date": "2026-12-17", "tournament": "ILT20 2026", "team_a": "Dubai Capitals", "team_b": "MI Emirates", "actual_winner": "MI Emirates"},
        {"match_date": "2026-12-16", "tournament": "ILT20 2026", "team_a": "Gulf Giants", "team_b": "Abu Dhabi Knight Riders", "actual_winner": "Gulf Giants"},
        {"match_date": "2026-12-14", "tournament": "ILT20 2026", "team_a": "Abu Dhabi Knight Riders", "team_b": "Dubai Capitals", "actual_winner": "Abu Dhabi Knight Riders"},
        {"match_date": "2026-12-13", "tournament": "ILT20 2026", "team_a": "Desert Vipers", "team_b": "Gulf Giants", "actual_winner": "Gulf Giants"},
        {"match_date": "2026-12-13", "tournament": "ILT20 2026", "team_a": "Dubai Capitals", "team_b": "MI Emirates", "actual_winner": "Dubai Capitals"},
        {"match_date": "2026-12-10", "tournament": "ILT20 2026", "team_a": "Dubai Capitals", "team_b": "Gulf Giants", "actual_winner": "Dubai Capitals"},
        {"match_date": "2026-12-07", "tournament": "ILT20 2026", "team_a": "MI Emirates", "team_b": "Gulf Giants", "actual_winner": "Gulf Giants"},
        {"match_date": "2026-12-06", "tournament": "ILT20 2026", "team_a": "Dubai Capitals", "team_b": "Desert Vipers", "actual_winner": "Desert Vipers"},
        {"match_date": "2026-12-05", "tournament": "ILT20 2026", "team_a": "Abu Dhabi Knight Riders", "team_b": "Gulf Giants", "actual_winner": "Gulf Giants"},
        {"match_date": "2025-12-21", "tournament": "ILT20 2026", "team_a": "Gulf Giants", "team_b": "Dubai Capitals", "actual_winner": "Dubai Capitals"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))

    pat = pattern_engine.evaluate_toss_pattern_rule("Dubai Capitals", "Gulf Giants", "International League T20 2026")
    assert pat["a_streak_str"] == "2L"
    assert pat["a_last5_str"] == "L-W-W-L-L"
    assert pat["b_streak_str"] == "+2W"
    assert pat["b_last5_str"] == "W-W-L-W-W"
    assert pat["rule_name"] == "H2H_DOMINANCE"
    assert pat["favored_team"] == "Dubai Capitals"


def test_five_year_cricsheet_parser_and_toss_impact_analytics(tmp_path):
    """5-year Cricsheet parser accepts 2021+ dates, extracts match_winner/venue, and computes isolated Toss-Impact metrics."""
    raw_match = {
        "info": {
            "dates": ["2021-05-01"],
            "event": {"name": "Indian Premier League"},
            "match_type": "T20",
            "gender": "male",
            "teams": ["Mumbai Indians", "Chennai Super Kings"],
            "toss": {"winner": "Mumbai Indians", "decision": "field"},
            "outcome": {"winner": "Mumbai Indians"},
            "venue": "Wankhede Stadium",
        }
    }
    parsed = historical_archive._parse_cricsheet_json(raw_match, "m2021_1")
    assert parsed is not None
    assert parsed["match_date"] == "2021-05-01"
    assert parsed["match_winner"] == "Mumbai Indians"
    assert parsed["venue"] == "Wankhede Stadium"

    lf = tmp_path / "log.json"
    af = tmp_path / "arch.json"
    df = tmp_path / "none.db"
    rows = []
    for idx in range(10):
        rows.append({
            "match_id": f"m_{idx}",
            "match_date": f"2022-04-{10+idx:02d}",
            "tournament": "Indian Premier League",
            "team_a": "Mumbai Indians",
            "team_b": "Chennai Super Kings",
            "actual_winner": "Mumbai Indians",
            "toss_decision": "Field" if idx < 8 else "Bat",
            "match_winner": "Mumbai Indians" if idx < 6 else "Chennai Super Kings",
        })
    lf.write_text(json.dumps(rows), encoding="utf-8")
    af.write_text("[]", encoding="utf-8")

    imp = historical_archive.compute_tournament_toss_impact(
        "IPL 2026", "Mumbai Indians", "Chennai Super Kings",
        log_file=str(lf), archive_file=str(af), db_file=str(df)
    )
    assert imp["sample"] == 10
    assert imp["field_pct"] == 80.0
    assert imp["toss_match_win_pct"] == 60.0
    assert imp["chase_win_pct"] == 80.0
    assert "Bowl/Chase First 80%" in imp["summary_badge"]

    # Women isolation must not pull Men IPL stats
    imp_w = historical_archive.compute_tournament_toss_impact(
        "Women's IPL", "Mumbai Indians Women", "Chennai Super Kings Women",
        log_file=str(lf), archive_file=str(af), db_file=str(df)
    )
    assert imp_w["sample"] == 0


def test_ultra_strict_filter_blocks_flat_odds_real_league_streak_plays(tmp_path, monkeypatch):
    """Real-league teams (>=8 matches) without active market odds or >=3 H2H dominance stay SKIP even on 4/5 form + streak."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    records = []
    # Reverse-chronological records: newest first so chronological order matches +3W / 2L cleanly
    for pair_a, pair_b in [("Alpha League", "Beta League"), ("Alpha Market", "Beta Market")]:
        # Team A: 6/8 (75%), newest 5 = W-L-W-W-W (chronological last5, trailing +3W)
        a_outcomes = [True, True, True, False, True, False, True, True]
        # Team B: 3/8 (38%), newest 5 = L-W-L-W-L? wait newest first: L, L, W, L, W -> chrono W, L, W, L, L (2L, 2/5)
        b_outcomes = [False, False, True, False, True, True, False, False]
        for i, won in enumerate(a_outcomes):
            records.append({"match_date": f"2026-12-{15-i:02d}", "team_a": pair_a, "team_b": f"Opp{i}", "actual_winner": pair_a if won else f"Opp{i}"})
        for i, won in enumerate(b_outcomes):
            records.append({"match_date": f"2026-12-{15-i:02d}", "team_a": pair_b, "team_b": f"Bpp{i}", "actual_winner": pair_b if won else f"Bpp{i}"})

    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    v_flat = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha League", team_b="Beta League", odds_a=98, odds_b=80,
        tournament="Big Bash League 2026", match_time="01:30 PM IST",
        match_id="test_ultra_flat", match_date="2026-12-20",
    )
    assert v_flat["action"] == "SKIP"

    # With explicit active bookie divergence (0.8), Option B unlocks Micro Edge PLAY on Alpha Market
    v_mkt = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha Market", team_b="Beta Market", odds_a=65, odds_b=120,
        tournament="Big Bash League 2026", match_time="01:30 PM IST",
        match_id="test_ultra_mkt", match_date="2026-12-20",
    )
    assert v_mkt["action"] == "PLAY"
    assert v_mkt["verdict_tier"] == "VALUE_LEAN"
    assert v_mkt["recommended_team"] == "Alpha Market"


def test_gaming_helper_utc_midnight_date_converts_to_ist_and_merges_extra_matches():
    """UTC midnight timestamps (e.g. 18:30Z = 00:00 IST next day) and extraTimeMatches must not be lost."""
    from core.providers import gaming_helper_provider

    parsed = gaming_helper_provider.parse_gaming_helper_matches({
        "liveMatches": [{
            "id": "test_utc_1",
            "team_one_name": "Team Alpha",
            "team_two_name": "Team Beta",
            "match_title": "Team Alpha vs Team Beta",
            "match_time": ["11:25", "12:00"],
            "win_ratio": ["98", "80"],
            "match_date": "2026-12-24T18:30:00.000Z",
        }],
        "extraTimeMatches": [{
            "id": "test_extra_1",
            "team_one_name": "APTUS INFO",
            "team_two_name": "Aflag Group CT",
            "match_title": "APTUS INFO vs Aflag Group CT",
            "match_time": ["09:55", "10:00"],
            "win_ratio": ["98", "80"],
            "match_date": "2026-12-25",
        }],
    })
    assert len(parsed) == 2
    assert parsed[0]["match_date"] == "2026-12-25"
    assert parsed[1]["id"] == "test_extra_1"


def test_stale_cache_does_not_mask_gaminghelper_auth_error(tmp_path, monkeypatch):
    """Expired CACHE_FILE fallback must not report success=True or poison _MEM_GH_CACHE when API fails."""
    import urllib.error
    from core.providers import gaming_helper_provider as ghp

    cache_file = tmp_path / "gaming_helper_matches.json"
    cache_file.write_text(json.dumps([{
        "id": "old_1",
        "team_a_name": "Old Team A",
        "team_b_name": "Old Team B",
        "match_date": "2020-01-01",
    }]), encoding="utf-8")

    monkeypatch.setattr(ghp, "CACHE_FILE", str(cache_file))
    monkeypatch.setattr(ghp, "_MEM_GH_CACHE", {"timestamp": 0, "res": None})
    monkeypatch.setattr(ghp, "_INVALIDATED_TOKENS", set())
    monkeypatch.setattr(ghp, "get_stored_credentials", lambda: {"phone": "123", "password": "pw", "token": "bad"})
    called_login = []
    monkeypatch.setattr(ghp, "login_gaming_helper", lambda p, pw: called_login.append((p, pw)) or {"success": False})

    def _raise_401(*args, **kwargs):
        raise urllib.error.HTTPError("https://example.com", 401, "Unauthorized", {}, None)

    monkeypatch.setattr(ghp.urllib.request, "urlopen", _raise_401)
    res = ghp.fetch_gaming_helper_live_bets(force_refresh=True)
    assert res["success"] is False
    assert res["needs_login"] is True
    assert called_login == []
    assert ghp._MEM_GH_CACHE["res"] is None


def test_http_403_invalid_token_does_not_auto_spam_otp_and_blacklists_token(tmp_path, monkeypatch):
    """HTTP 403 'Token is not valid' must surface needs_login=True, blacklist the bad token, and NEVER auto-spam /users/login."""
    import base64
    import time as _t
    import urllib.error
    from core.providers import gaming_helper_provider as ghp

    cache_file = tmp_path / "gaming_helper_matches.json"
    session_file = tmp_path / "gaming_helper_session.json"
    monkeypatch.setattr(ghp, "CACHE_FILE", str(cache_file))
    monkeypatch.setattr(ghp, "SESSION_FILE", str(session_file))
    monkeypatch.setattr(ghp, "_MEM_GH_CACHE", {"timestamp": 0, "res": None})
    monkeypatch.setattr(ghp, "_INVALIDATED_TOKENS", set())

    def _make_jwt(iat: int, exp: int) -> str:
        hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
        pay = base64.urlsafe_b64encode(json.dumps({"id": 1, "iat": iat, "exp": exp}).encode()).decode().rstrip("=")
        return f"{hdr}.{pay}.sig"

    now_i = int(_t.time())
    old_expired = _make_jwt(now_i - 4000, now_i - 10)
    fresh_valid = _make_jwt(now_i - 5, now_i + 86400)
    session_file.write_text(json.dumps({"phone": "123", "password": "pw", "token": old_expired}), encoding="utf-8")
    monkeypatch.setenv("GAMING_HELPER_TOKEN", fresh_valid)

    creds = ghp.get_stored_credentials()
    assert creds["token"] == fresh_valid

    called_login = []
    monkeypatch.setattr(ghp, "login_gaming_helper", lambda p, pw: called_login.append((p, pw)) or {"otpRequired": True})

    def _raise_403(*args, **kwargs):
        raise urllib.error.HTTPError("https://example.com", 403, "Forbidden", {}, None)

    monkeypatch.setattr(ghp.urllib.request, "urlopen", _raise_403)
    res = ghp.fetch_gaming_helper_live_bets(force_refresh=True)
    assert res["success"] is False
    assert res["needs_login"] is True
    assert called_login == []
    assert fresh_valid in ghp._INVALIDATED_TOKENS


def test_post_toss_match_edge_and_batch_real_win_summaries(tmp_path, monkeypatch):
    """Option B Post-Toss Match Edge (Chase vs Defend) and batch Real Win% preserve strict isolation."""
    from core.engine.historical_archive import compute_post_toss_match_edge
    from core.providers import toss_load_provider as tlp

    archive_file = tmp_path / "archive.json"
    log_file = tmp_path / "log.json"
    rows = []
    # 12 Men ILT20 matches in Dubai where chasing team won 10/12 (~83%)
    for i in range(12):
        chaser_won = i < 10
        rows.append({
            "match_id": f"ilt_{i}",
            "match_date": f"2026-01-{(i + 1):02d}",
            "tournament": "International League T20 2026",
            "team_a": "Desert Vipers",
            "team_b": "Gulf Giants",
            "actual_winner": "Desert Vipers" if (i % 2 == 0) else "Gulf Giants",
            "toss_decision": "Field",
            "match_winner": ("Desert Vipers" if (i % 2 == 0) else "Gulf Giants") if chaser_won else ("Gulf Giants" if (i % 2 == 0) else "Desert Vipers"),
            "venue": "Dubai International Cricket Stadium",
        })
    archive_file.write_text(json.dumps(rows), encoding="utf-8")
    log_file.write_text("[]", encoding="utf-8")

    # If Desert Vipers wins toss and chooses Bat -> Gulf Giants is chasing -> gets the Chase Edge
    edge_bat = compute_post_toss_match_edge(
        tournament="International League T20 2026",
        team_a="Desert Vipers",
        team_b="Gulf Giants",
        venue="Dubai International Cricket Stadium",
        toss_winner="Desert Vipers",
        toss_decision="Bat",
        log_file=str(log_file),
        archive_file=str(archive_file),
        db_file=str(tmp_path / "none.db"),
    )
    assert edge_bat["preferred_side"] == "CHASE"
    assert edge_bat["post_toss_team"] == "Gulf Giants"
    assert edge_bat["chase_win_pct"] >= 80.0

    # Women match in same city must NOT leak Men ILT20 chase edge
    edge_women = compute_post_toss_match_edge(
        tournament="UAE Women T20",
        team_a="Dubai Women",
        team_b="Abu Dhabi Women",
        venue="Dubai International Cricket Stadium",
        log_file=str(log_file),
        archive_file=str(archive_file),
        db_file=str(tmp_path / "none.db"),
    )
    assert edge_women["sample"] == 0

    # Batch real win summaries match Team A / Team B ground-truth counts & H2H cleanly
    monkeypatch.setattr(tlp, "LOG_FILE", str(log_file))
    log_file.write_text(json.dumps(rows), encoding="utf-8")
    batch = tlp.get_batch_real_win_summaries([
        {
            "team_a": "Desert Vipers",
            "team_b": "Gulf Giants",
            "tournament": "International League T20 2026",
            "recommended_team": "Desert Vipers",
        }
    ])
    assert batch[0] == "Desert Vipers: 6/12 (50%) vs Gulf Giants: 6/12 (50%) (H2H 6-6)"


def test_option2_balanced_top_pick_unlocks_with_3_plus_h2h_and_3_pillars(tmp_path, monkeypatch):
    """Fresh v9 SUPER_LOCK unlocks ONLY with >=5 Deep H2H (>=70%) + Away Caller convergence (never small 3-1 H2H traps)."""
    log_path = tmp_path / "toss_results_log.json"
    locked_path = tmp_path / "toss_predictions_locked.json"

    # 4-1 H2H (5 meetings = 80% Deep H2H -> +0.8) + Alpha is Away Caller in Beta tour (+0.8), plus balanced recent non-H2H games so no 4L/5W conflict
    records = [
        {"match_date": "2026-12-12", "team_a": "Beta", "team_b": "OtherB", "actual_winner": "Beta"},
        {"match_date": "2026-12-11", "team_a": "Alpha", "team_b": "OtherA", "actual_winner": "OtherA"},
        {"match_date": "2026-12-10", "team_a": "Alpha", "team_b": "Beta", "actual_winner": "Alpha"},
        {"match_date": "2026-12-09", "team_a": "Alpha", "team_b": "Beta", "actual_winner": "Alpha"},
        {"match_date": "2026-12-08", "team_a": "Alpha", "team_b": "Beta", "actual_winner": "Alpha"},
        {"match_date": "2026-12-07", "team_a": "Alpha", "team_b": "Beta", "actual_winner": "Alpha"},
        {"match_date": "2026-12-06", "team_a": "Alpha", "team_b": "Beta", "actual_winner": "Beta"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    locked_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOG_FILE", str(log_path))
    monkeypatch.setattr(toss_load_provider, "LOCKED_PREDICTIONS_FILE", str(locked_path))
    monkeypatch.setattr(toss_load_provider, "get_memoized_tg_feed", lambda: [])

    verdict = toss_load_provider.compute_multi_source_toss_load(
        team_a="Alpha",
        team_b="Beta",
        odds_a=98,
        odds_b=80,
        tournament="Alpha tour of Beta 2026",
        match_time="01:30 PM IST",
        match_id="test_option2_3_1_h2h",
        is_post_toss=False,
        match_date="2026-12-27",
    )
    assert verdict["engine_version"] == 9
    assert verdict["action"] == "PLAY"
    assert verdict["recommended_team"] == "Alpha"
    assert verdict["verdict_tier"] == "SUPER_LOCK"
    assert 54 <= verdict["confidence_pct"] <= 56
    assert verdict["pillars_aligned"] >= 2


def test_cloud_gh_session_persistence_roundtrip(tmp_path, monkeypatch):
    """Cloud DB gh_session_cloud persists verified GamingHelper tokens across server restarts."""
    from core.database import cloud_store

    db_file = tmp_path / "cloud_sess.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    cloud_store._ENGINE_CACHE.clear()
    cloud_store._SCHEMA_READY.clear()

    assert cloud_store.cloud_save_gh_session("jwt_tok_abc", "cid_123") is True
    loaded = cloud_store.cloud_load_gh_session()
    assert loaded is not None
    assert loaded["token"] == "jwt_tok_abc"
    assert loaded["challengeId"] == "cid_123"


def test_same_day_double_header_keeps_both_matches(tmp_path, monkeypatch):
    """Two matches between the same teams on the same day (>=90m apart) must both be preserved."""
    from core.engine import toss_results_manager as trm
    from core.engine import historical_archive as ha

    res_file = tmp_path / "toss_results_log.json"
    res_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(trm, "RESULTS_FILE", str(res_file))
    monkeypatch.setattr(trm, "_TOSS_RESULTS_CACHE", {"mtime": 0, "cloud_ts": 0.0, "data": []})

    trm.save_toss_result(
        match_id="dh_morning",
        match_name="Indonesia Women vs Philippines women",
        tournament="Philippines Women tour of Indonesia 2026",
        toss_time_ist="06:25 AM IST",
        match_date="2026-12-29",
        team_a="Indonesia Women",
        team_b="Philippines women",
        recommended_team=None,
        stake_rating="🟡 SKIP / 50-50 COIN FLIP",
        actual_winner="Indonesia Women",
        toss_decision="Bowl",
        is_manual=True,
    )
    trm.save_toss_result(
        match_id="dh_midday",
        match_name="Indonesia Women vs Philippines women",
        tournament="Philippines Women tour of Indonesia 2026",
        toss_time_ist="11:30 AM IST",
        match_date="2026-12-29",
        team_a="Indonesia Women",
        team_b="Philippines women",
        recommended_team=None,
        stake_rating="🟡 SKIP / 50-50 COIN FLIP",
        actual_winner="Philippines women",
        toss_decision="Bowl",
        is_manual=True,
    )

    loaded = trm.load_toss_results()
    assert len(loaded) == 2
    winners_by_time = {r["toss_time_ist"]: r["actual_winner"] for r in loaded}
    assert winners_by_time["06:25 AM IST"] == "Indonesia Women"
    assert winners_by_time["11:30 AM IST"] == "Philippines women"

    merged = ha.load_merged_toss_records(
        log_file=str(res_file),
        archive_file=str(tmp_path / "no_arch.json"),
        db_file=str(tmp_path / "no_db.db"),
    )
    assert len(merged) == 2


def test_parse_gaming_helper_captures_custom_extra_match_lists():
    """parse_gaming_helper_matches must capture matches across extra/upcoming lists without dropping double-headers."""
    from core.providers import gaming_helper_provider as ghp

    parsed = ghp.parse_gaming_helper_matches({
        "liveMatches": [],
        "extraTimeMatches": [{
            "id": 99001,
            "team_one_name": "Indonesia Women",
            "team_two_name": "Philippines women",
            "match_name": "Indonesia Women vs Philippines women, Philippines Women tour of Indonesia 2026",
            "match_date": "2026-12-30",
            "match_time": '["10:55","11:00"]',
            "win_ratio": '["98","80"]',
        }],
        "upcomingMatches": [{
            "id": 99002,
            "team_one_name": "Indonesia Women",
            "team_two_name": "Philippines women",
            "match_name": "Indonesia Women vs Philippines women, Philippines Women tour of Indonesia 2026",
            "match_date": "2026-12-30",
            "match_time": '["15:25","15:30"]',
            "win_ratio": '["98","80"]',
        }],
    })
    assert [str(m["id"]) for m in parsed] == ["99001", "99002"]
    assert parsed[0]["toss_time_str"] == "10:55 AM IST"
    assert parsed[1]["toss_time_str"] == "03:25 PM IST"


def test_compact_month_dated_streaks_preserve_last5_compat(tmp_path, monkeypatch):
    """evaluate_toss_pattern_rule returns Compact Month Name dated streaks without altering a_last5_str."""
    log_path = tmp_path / "toss_results_log.json"
    records = [
        {"match_date": "2026-12-30", "tournament": "T20", "team_a": "Alpha", "team_b": "X4", "actual_winner": "Alpha"},
        {"match_date": "2026-12-29", "tournament": "T20", "team_a": "Alpha", "team_b": "X3", "actual_winner": "Alpha"},
        {"match_date": "2026-12-26", "tournament": "T20", "team_a": "Alpha", "team_b": "X2", "actual_winner": "X2"},
        {"match_date": "2026-12-24", "tournament": "T20", "team_a": "Alpha", "team_b": "X1", "actual_winner": "X1"},
        {"match_date": "2026-12-28", "tournament": "T20", "team_a": "Beta", "team_b": "Y3", "actual_winner": "Beta"},
        {"match_date": "2026-12-27", "tournament": "T20", "team_a": "Beta", "team_b": "Y2", "actual_winner": "Beta"},
        {"match_date": "2026-12-25", "tournament": "T20", "team_a": "Beta", "team_b": "Y1", "actual_winner": "Y1"},
    ]
    log_path.write_text(json.dumps(records), encoding="utf-8")
    monkeypatch.setattr(pattern_engine, "LOG_FILE", str(log_path))

    pat = pattern_engine.evaluate_toss_pattern_rule("Alpha", "Beta", "T20")
    assert pat["a_last5_str"] == "L-L-W-W"
    assert pat["a_last5_dated_str"] == "L (24 Dec) - L (26 Dec) - W (29 Dec) - W (30 Dec)"
    assert pat["b_last5_str"] == "L-W-W"
    assert pat["b_last5_dated_str"] == "L (25 Dec) - W (27 Dec) - W (28 Dec)"
    assert pat["date_win_badge"] in ("⚖️ Neutral Date Rotation (50-50)",) or pat["date_win_badge"].startswith("📅 Date Win Edge:")
    assert "Pattern" not in pat["date_win_badge"]
    assert pat["date_win_summary"].startswith("30d:")


def test_gh_payout_not_misread_as_odds_and_captain_law13_tracking(tmp_path, monkeypatch):
    """GH payout [95, 80] must not trigger false market odds divergence; Law 13 & Captain tracking work cleanly."""
    from core.providers import gaming_helper_provider as ghp
    from core.engine import captain_law13 as cl13

    parsed = ghp.parse_gaming_helper_matches([{
        "id": "gh_payout_test_1",
        "team_one_name": "Adelaide Strikers",
        "team_two_name": "Melbourne Stars",
        "match_title": "Adelaide Strikers vs Melbourne Stars, Big Bash League 2026",
        "match_time": '["13:25","13:30"]',
        "win_ratio": '["95","80"]',
        "match_date": "2027-01-02",
        "match_address": "Adelaide Oval",
    }])
    assert parsed[0]["gh_payout_normal"] == 95
    assert parsed[0]["gh_payout_extra"] == 80
    assert parsed[0]["odds_a"] == 98
    assert parsed[0]["odds_b"] == 80
    assert parsed[0]["clues_matched"] is False

    reg_file = tmp_path / "captain_registry.json"
    monkeypatch.setattr(cl13, "REGISTRY_FILE", str(reg_file))
    monkeypatch.setattr(cl13, "_REG_CACHE", {"mtime": 0.0, "data": None})

    info = cl13.evaluate_captain_and_law13(
        "Adelaide Strikers", "Melbourne Stars",
        tournament="Big Bash League 2026", venue="Adelaide Oval", match_id="gh_payout_test_1"
    )
    assert info["home_team"] == "Adelaide Strikers"
    assert info["away_team"] == "Melbourne Stars"
    assert info["role_a"] == "🪙 Flipper (Home)"
    assert info["role_b"] == "🗣️ Caller (Away)"

    cl13.save_match_captains_and_home(
        "gh_payout_test_1", "Adelaide Strikers", "Melbourne Stars",
        captain_a="Matthew Short", captain_b="Marcus Stoinis", tournament="Big Bash League 2026"
    )
    cl13.record_captain_toss_outcome(
        "gh_payout_test_1", "Adelaide Strikers", "Melbourne Stars",
        actual_winner="Adelaide Strikers", tournament="Big Bash League 2026", venue="Adelaide Oval", match_date="2027-01-02"
    )
    info2 = cl13.evaluate_captain_and_law13(
        "Adelaide Strikers", "Melbourne Stars",
        tournament="Big Bash League 2026", venue="Adelaide Oval", match_id="gh_payout_test_1"
    )
    assert info2["captain_a"] == "Matthew Short"
    assert info2["captain_a_stats"]["wins"] == 1
    assert info2["captain_a_stats"]["total"] == 1
    assert info2["captain_b"] == "Marcus Stoinis"
    assert info2["captain_b_stats"]["wins"] == 0
    assert info2["captain_b_stats"]["total"] == 1


def test_cricbuzz_venue_auto_enrichment_unlocks_law13_over_placeholder_gv(monkeypatch):
    """Placeholder GH venue 'Gv' must auto-enrich from Cricbuzz schedule so MCC Law 13 detects Home vs Away."""
    from core.providers import cricbuzz_toss_provider as ctp
    from core.providers import gaming_helper_provider as ghp
    from core.engine import captain_law13 as cl13

    monkeypatch.setattr(
        ctp,
        "fetch_cricbuzz_live_venues",
        lambda force_refresh=False: [
            {"match_id": "1", "team_a": "Sydney Thunder", "team_b": "Perth Scorchers", "date": "2027-01-02", "venue": "Sydney Showground Stadium, Sydney"},
            {"match_id": "2", "team_a": "Wellington", "team_b": "Northern Districts", "date": "2027-01-04", "venue": "Basin Reserve, Wellington"},
        ],
    )
    resolved = ghp._resolve_live_venue("Gv", "Sydney Thunder", "Perth Scorchers", "2027-01-02")
    assert resolved == "Sydney Showground Stadium, Sydney"
    h_team, a_team, basis = cl13.infer_home_and_away_teams("Sydney Thunder", "Perth Scorchers", tournament="BBL", venue=resolved)
    assert h_team == "Sydney Thunder"
    assert a_team == "Perth Scorchers"
    assert "Sydney Showground" in basis

    resolved_nz = ghp._resolve_live_venue("International Ground", "Northern Districts", "Wellington", "2027-01-04")
    assert resolved_nz == "Basin Reserve, Wellington"
    h_nz, a_nz, _ = cl13.infer_home_and_away_teams("Northern Districts", "Wellington", tournament="Super Smash", venue=resolved_nz)
    assert h_nz == "Wellington"
    assert a_nz == "Northern Districts"























