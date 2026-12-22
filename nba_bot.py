from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
import math
import os
import re
import time
import unicodedata
from zoneinfo import ZoneInfo
import pandas as pd
import requests

# ==========================================
# 1. KONFIGURACJA GŁÓWNA
# ==========================================
MODEL_VERSION = "v3.1"      # Wersja modelu zapisywana w history.json (fix podwójnych minut)
MIN_MINUTES = 24.0          # Minimalna średnia minut gracza w sezonie
MIN_HIT_RATE_L10 = 50.0     # Min. % meczów w L10, w których gracz przekracza swoją średnią sezonową
TOP_PER_MARKET = 3          # Liczba najlepszych propozycji dla KAŻDEGO rynku
POLY_INTERVAL_SEC = 3500    # Co ile sekund robić zbiorczy skan Polymarket / ponowić próbę rozliczenia (~60 min)

# Ustawienia Polymarket
ENABLE_POLYMARKET = True
POLY_MIN_MODEL_PROB = 47.0  # Minimalna szansa wg modelu (wycina laddery ~10-45%)
POLY_MIN_VALUE_PCT = 10.0   # Minimalne Value % na Polymarket
POLY_MIN_ODDS = 1.50        # Minimalny realny kurs Ask
POLY_MAX_ODDS = 20.0        # Maksymalny realny kurs Ask
POLY_MAX_SPREAD = 0.10      # Maksymalny spread Bid-Ask w arkuszu (10 centów)

STATE_FILE = "state.json"
HISTORY_FILE = "history.json"
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
FORCE_FULL_REPORT = os.environ.get("FORCE_FULL_REPORT", "false").lower() == "true"
FORCE_SETTLE = os.environ.get("FORCE_SETTLE", "false").lower() == "true"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


# ==========================================
# 2. PAMIĘĆ (state.json, history.json) I TELEGRAM
# ==========================================
def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                data.setdefault("game_date", "")
                data.setdefault("known_injuries", {})
                data.setdefault("alerted_poly_keys", [])
                data.setdefault("last_poly_scan_ts", 0)
                data.setdefault("last_settle_attempt_ts", 0)
                data.setdefault("last_heartbeat_hour", -1)
                data.setdefault("no_games_notified", False)
                return data
        except Exception as e:
            print(f"⚠️ Błąd odczytu state.json: {e}")
    return {
        "game_date": "",
        "known_injuries": {},
        "alerted_poly_keys": [],
        "last_poly_scan_ts": 0,
        "last_settle_attempt_ts": 0,
        "last_heartbeat_hour": -1,
        "no_games_notified": False,
    }


def save_state(state: dict):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ Błąd zapisu state.json: {e}")


def load_history() -> dict:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                data.setdefault("props_picks", [])
                data.setdefault("poly_picks", [])
                return data
        except Exception as e:
            print(f"⚠️ Błąd odczytu history.json: {e}")
    return {
        "props_picks": [],
        "poly_picks": [],
    }


def save_history(history: dict):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ Błąd zapisu history.json: {e}")


def send_telegram(text: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ Brak zmiennych TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}
    try:
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code == 200:
            print("✅ Wysłano wiadomość na Telegram.")
        else:
            print(f"⚠️ Błąd Telegrama: {r.status_code} - {r.text}")
    except Exception as e:
        print(f"⚠️ Wyjątek Telegrama: {e}")


def get_warsaw_now() -> datetime:
    try:
        return datetime.now(ZoneInfo("Europe/Warsaw"))
    except Exception:
        return datetime.now(timezone.utc) + timedelta(hours=1)


def get_nba_date() -> str:
    try:
        us_eastern = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        us_eastern = datetime.now(timezone.utc) - timedelta(hours=5)
    return us_eastern.strftime("%Y-%m-%d")


def normalize_name(name: str) -> str:
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-zA-Z0-9\s]", "", s).lower()
    return " ".join(s.split())


def parse_made_att(val: str):
    try:
        parts = str(val).split("-")
        return float(parts[0]), float(parts[1])
    except Exception:
        return 0.0, 0.0


def parse_minutes(val: str):
    try:
        s = str(val)
        if ":" in s:
            mins, secs = s.split(":")
            return float(mins) + float(secs) / 60.0
        return float(s)
    except Exception:
        return 0.0


# ==========================================
# 3. POBIERANIE DANYCH Z ESPN API
# ==========================================
def get_todays_teams(game_date: str) -> dict:
    date_compact = game_date.replace("-", "")
    sb_url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date_compact}"
    sb_data = requests.get(sb_url, headers=HEADERS, timeout=15).json()
    events = sb_data.get("events", [])
    teams_playing = {}
    for ev in events:
        comps = ev.get("competitions", [{}])[0].get("competitors", [])
        if len(comps) != 2:
            continue
        t1, t2 = comps[0]["team"], comps[1]["team"]
        id1, id2 = str(t1["id"]), str(t2["id"])
        ab1, ab2 = t1["abbreviation"], t2["abbreviation"]
        teams_playing[id1] = {
            "team_id": id1,
            "team_abbr": ab1,
            "opp_id": id2,
            "opp_abbr": ab2,
        }
        teams_playing[id2] = {
            "team_id": id2,
            "team_abbr": ab2,
            "opp_id": id1,
            "opp_abbr": ab1,
        }
    return teams_playing


def fetch_team_roster(team_info: dict):
    team_id = team_info["team_id"]
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/roster"
    active_players = []
    injured_list = []
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12)
        if resp.status_code != 200:
            return team_id, [], []
        r = resp.json()
        for athlete in r.get("athletes", []):
            name = athlete.get("fullName", "Unknown")
            injuries = athlete.get("injuries", [])
            status = injuries[0].get("status", "") if injuries else ""
            if status.lower() in ["out", "doubtful", "suspension"]:
                injured_list.append(f"{name} ({status})")
                continue
            active_players.append({
                "player_id": str(athlete["id"]),
                "name": name,
                "norm_name": normalize_name(name),
                "pos": athlete.get("position", {}).get("abbreviation", ""),
                "status": status if status else "OK",
                **team_info,
            })
    except Exception:
        pass
    return team_id, active_players, injured_list


def fetch_team_schedule_and_pace(team_id: str):
    pace = 99.0
    stats_url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/statistics"
    try:
        r = requests.get(stats_url, headers=HEADERS, timeout=12).json()
        cats = r.get("results", {}).get("stats", {}).get("categories", [])
        s_map = {
            st["name"]: float(st["value"])
            for c in cats
            for st in c.get("stats", [])
        }
        fga = s_map.get("avgFieldGoalsAttempted", 88.0)
        fta = s_map.get("avgFreeThrowsAttempted", 22.0)
        oreb = s_map.get("avgOffensiveRebounds", 10.5)
        to = s_map.get("avgTurnovers", 13.5)
        pace = round(fga + 0.44 * fta - oreb + to, 2)
    except Exception:
        pass

    recent_event_ids = []
    sched_url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/schedule"
    try:
        r = requests.get(sched_url, headers=HEADERS, timeout=12).json()
        completed = [
            ev
            for ev in r.get("events", [])
            if ev.get("competitions", [{}])[0]
            .get("status", {})
            .get("type", {})
            .get("completed")
        ]
        recent_event_ids = [str(ev["id"]) for ev in completed[-10:]]
    except Exception:
        pass

    return team_id, pace, recent_event_ids


def fetch_boxscore_team_stats(event_id: str):
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={event_id}"
    result = {}
    try:
        r = requests.get(url, headers=HEADERS, timeout=12).json()
        teams_box = r.get("boxscore", {}).get("teams", [])
        for tb in teams_box:
            tid = str(tb.get("team", {}).get("id", ""))
            s_dict = {
                st["name"]: st["displayValue"] for st in tb.get("statistics", [])
            }
            fgm, _ = parse_made_att(
                s_dict.get("fieldGoalsMade-fieldGoalsAttempted", "0-0")
            )
            fg3m, _ = parse_made_att(
                s_dict.get(
                    "threePointFieldGoalsMade-threePointFieldGoalsAttempted", "0-0"
                )
            )
            ftm, _ = parse_made_att(
                s_dict.get("freeThrowsMade-freeThrowsAttempted", "0-0")
            )
            fg2m = max(0.0, fgm - fg3m)
            pts = 2.0 * fg2m + 3.0 * fg3m + ftm
            reb = float(s_dict.get("totalRebounds", 43.0))
            ast = float(s_dict.get("assists", 25.0))
            result[tid] = {
                "PTS": pts,
                "REB": reb,
                "AST": ast,
                "3PM": fg3m,
                "2PM": fg2m,
                "FTM": ftm,
                "PRA": pts + reb + ast,
            }
    except Exception:
        pass
    return event_id, result


def fetch_player_gamelog(player: dict):
    pid = player["player_id"]
    url = f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{pid}/gamelog"
    try:
        r = requests.get(url, headers=HEADERS, timeout=12).json()
        labels = r.get("labels", [])
        if not labels or "PTS" not in labels:
            return None

        idx_min = labels.index("MIN")
        idx_pts = labels.index("PTS")
        idx_reb = labels.index("REB")
        idx_ast = labels.index("AST")
        idx_fg = labels.index("FG")
        idx_3pt = labels.index("3PT")
        idx_ft = labels.index("FT")

        games = []
        for st in r.get("seasonTypes", []):
            for cat in st.get("categories", []):
                for ev in cat.get("events", []):
                    stats = ev.get("stats", [])
                    if len(stats) <= idx_pts:
                        continue
                    mins = parse_minutes(stats[idx_min])
                    if mins <= 0:
                        continue
                    fgm, _ = parse_made_att(stats[idx_fg])
                    fg3m, _ = parse_made_att(stats[idx_3pt])
                    ftm, _ = parse_made_att(stats[idx_ft])
                    pts = float(stats[idx_pts])
                    reb = float(stats[idx_reb])
                    ast = float(stats[idx_ast])
                    games.append({
                        "MIN": mins,
                        "PTS": pts,
                        "REB": reb,
                        "AST": ast,
                        "3PM": fg3m,
                        "2PM": max(0.0, fgm - fg3m),
                        "FTM": ftm,
                        "PRA": pts + reb + ast,
                    })
            if games:
                break

        if len(games) < 5:
            return None

        df_g = pd.DataFrame(games)
        l5_df = df_g.head(5)
        szn_min = df_g["MIN"].mean()
        l5_min = l5_df["MIN"].mean()
        szn_total_min = max(float(df_g["MIN"].sum()), 1e-6)
        l5_total_min = max(float(l5_df["MIN"].sum()), 1e-6)

        res = {
            **player,
            "GP": len(df_g),
            "MIN_SZN": szn_min,
            "MIN_L5": l5_min,
            "MIN_DIFF": l5_min - szn_min,
            "gamelog_df": df_g,
        }
        for col in ["PTS", "REB", "AST", "3PM", "2PM", "FTM", "PRA"]:
            szn_val = df_g[col].mean()
            l5_val = l5_df[col].mean()
            l10_series = df_g.head(10)[col]
            hit_l10 = (l10_series >= szn_val).mean() * 100.0
            res[f"{col}_SZN"] = szn_val
            res[f"{col}_L5"] = l5_val
            # Tempo na minutę liczone z sumy (odporne na krótkie występy / urazy)
            res[f"{col}_RATE_SZN"] = float(df_g[col].sum()) / szn_total_min
            res[f"{col}_RATE_L5"] = float(l5_df[col].sum()) / l5_total_min
            res[f"{col}_HIT_L10"] = hit_l10
        return res
    except Exception:
        return None


# ==========================================
# 4. ZAPIS I AUTOMATYCZNE ROZLICZANIE TYPÓW (history.json)
# ==========================================
def record_props_picks(history: dict, game_date: str, top_rows: list):
    existing = {p["id"]: p for p in history["props_picks"]}
    for row in top_rows:
        p_id = f"{game_date}|{row['code']}|{row['norm_name']}"
        if p_id in existing:
            if not existing[p_id].get("settled"):
                existing[p_id].update({
                    "szn_avg": row["szn_avg"],
                    "proj": row["proj"],
                    "edge_pct": row["edge_pct"],
                    "match": row["match"],
                    "model_ver": MODEL_VERSION,
                })
        else:
            entry = {
                "id": p_id,
                "model_ver": MODEL_VERSION,
                "game_date": game_date,
                "market": row["code"],
                "player": row["player"],
                "norm_name": row["norm_name"],
                "match": row["match"],
                "szn_avg": row["szn_avg"],
                "proj": row["proj"],
                "edge_pct": row["edge_pct"],
                "settled": False,
                "actual": None,
                "hit_szn": None,
                "hit_proj": None,
                "status": None,
            }
            history["props_picks"].append(entry)
            existing[p_id] = entry


def record_poly_picks(history: dict, game_date: str, sent_findings: list):
    existing_ids = {p["id"] for p in history["poly_picks"]}
    for item in sent_findings:
        p_id = item["id"]
        if p_id in existing_ids:
            continue
        history["poly_picks"].append({
            "id": p_id,
            "model_ver": MODEL_VERSION,
            "game_date": game_date,
            "market": item["code"],
            "player": item["player"],
            "norm_name": item["norm_name"],
            "match": item["match"],
            "side": item["side"],
            "line": item["line"],
            "odds": item["poly_odds"],
            "ask_cents": item["poly_price_cents"],
            "model_prob": item["model_prob"],
            "value_pct": item["value_pct"],
            "proj": item["proj"],
            "settled": False,
            "actual": None,
            "won": None,
            "profit_u": None,
            "status": None,
        })
        existing_ids.add(p_id)


def fetch_boxscores_for_date(date_str: str):
    date_compact = date_str.replace("-", "")
    actuals = {}
    completed_teams = set()
    sb_url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date_compact}"
    try:
        sb = requests.get(sb_url, headers=HEADERS, timeout=15).json()
    except Exception as e:
        print(f"⚠️ Błąd pobierania scoreboard dla {date_str}: {e}")
        return date_str, actuals, completed_teams

    for ev in sb.get("events", []):
        if not ev.get("status", {}).get("type", {}).get("completed", False):
            continue

        event_abbrs = set()
        for comp in ev.get("competitions", [{}]):
            for c in comp.get("competitors", []):
                ab = c.get("team", {}).get("abbreviation", "")
                if ab:
                    event_abbrs.add(ab)

        try:
            summ = requests.get(
                f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={ev['id']}",
                headers=HEADERS,
                timeout=15,
            ).json()
        except Exception as e:
            print(f"⚠️ Błąd boxscore dla meczu {ev.get('id')}: {e}")
            continue

        players_blocks = summ.get("boxscore", {}).get("players", [])
        if not players_blocks:
            continue

        completed_teams.update(event_abbrs)

        for team_block in players_blocks:
            stats_list = team_block.get("statistics", [])
            if not stats_list:
                continue
            stat_block = stats_list[0]
            labels = stat_block.get("labels", [])
            if "PTS" not in labels:
                continue
            for ath in stat_block.get("athletes", []):
                if ath.get("didNotPlay"):
                    continue
                vals = ath.get("stats", [])
                if len(vals) != len(labels):
                    continue
                row = dict(zip(labels, vals))
                if "MIN" in row and parse_minutes(row["MIN"]) <= 0:
                    continue
                try:
                    fgm = parse_made_att(row.get("FG", "0-0"))[0]
                    fg3m = parse_made_att(row.get("3PT", "0-0"))[0]
                    ftm = parse_made_att(row.get("FT", "0-0"))[0]
                    pts = float(row.get("PTS", 0))
                    reb = float(row.get("REB", 0))
                    ast = float(row.get("AST", 0))
                except Exception:
                    continue
                norm_n = normalize_name(ath.get("athlete", {}).get("displayName", ""))
                actuals[norm_n] = {
                    "PTS": pts,
                    "REB": reb,
                    "AST": ast,
                    "3PM": fg3m,
                    "2PM": max(0.0, fgm - fg3m),
                    "FTM": ftm,
                    "PRA": pts + reb + ast,
                }
    return date_str, actuals, completed_teams


def settle_history(history: dict, current_game_date: str):
    pending_dates = sorted({
        p["game_date"]
        for p in history["props_picks"] + history["poly_picks"]
        if not p.get("settled") and p.get("game_date", "") < current_game_date
    })
    if not pending_dates:
        return [], []

    cur_dt = datetime.strptime(current_game_date, "%Y-%m-%d")
    box_by_date = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = [ex.submit(fetch_boxscores_for_date, d) for d in pending_dates]
        for f in as_completed(futures):
            d_str, act, comp_teams = f.result()
            box_by_date[d_str] = (act, comp_teams)

    newly_props = []
    for p in history["props_picks"]:
        if p.get("settled") or p.get("game_date", "") >= current_game_date:
            continue
        d_str = p["game_date"]
        act_map, comp_teams = box_by_date.get(d_str, ({}, set()))
        team_abbr = p.get("match", "").split(" vs ")[0].strip()
        is_stale = (cur_dt - datetime.strptime(d_str, "%Y-%m-%d")).days >= 3

        if team_abbr not in comp_teams:
            if is_stale:
                p.update({"settled": True, "actual": None, "hit_szn": None, "hit_proj": None, "status": "BRAK"})
                newly_props.append(p)
            continue

        actual = act_map.get(p["norm_name"], {}).get(p["market"])
        if actual is None:
            p.update({"settled": True, "actual": None, "hit_szn": None, "hit_proj": None, "status": "DNP"})
        else:
            hit_szn = actual > float(p["szn_avg"])
            hit_proj = actual >= float(p["proj"])
            p.update({
                "settled": True,
                "actual": actual,
                "hit_szn": hit_szn,
                "hit_proj": hit_proj,
                "status": "HIT" if hit_szn else "MISS",
            })
        newly_props.append(p)

    newly_poly = []
    for p in history["poly_picks"]:
        if p.get("settled") or p.get("game_date", "") >= current_game_date:
            continue
        d_str = p["game_date"]
        act_map, comp_teams = box_by_date.get(d_str, ({}, set()))
        team_abbr = p.get("match", "").split(" vs ")[0].strip()
        is_stale = (cur_dt - datetime.strptime(d_str, "%Y-%m-%d")).days >= 3

        if team_abbr not in comp_teams:
            if is_stale:
                p.update({"settled": True, "actual": None, "won": None, "profit_u": 0.0, "status": "BRAK"})
                newly_poly.append(p)
            continue

        actual = act_map.get(p["norm_name"], {}).get(p["market"])
        if actual is None:
            p.update({"settled": True, "actual": None, "won": None, "profit_u": 0.0, "status": "DNP"})
        else:
            line = float(p["line"])
            odds = float(p["odds"])
            is_over = "OVER" in p["side"].upper()
            if actual == line:
                won = None
                profit_u = 0.0
                status = "PUSH"
            elif (is_over and actual > line) or ((not is_over) and actual < line):
                won = True
                profit_u = round(odds - 1.0, 3)
                status = "WIN"
            else:
                won = False
                profit_u = -1.0
                status = "LOSS"

            p.update({
                "settled": True,
                "actual": actual,
                "won": won,
                "profit_u": profit_u,
                "status": status,
            })
        newly_poly.append(p)

    return newly_props, newly_poly


def send_settlement_summary(history: dict, newly_props: list, newly_poly: list):
    lines = ["📊 <b>ROZLICZENIE TYPÓW I BILANS ŁĄCZNY</b>\n"]

    if newly_props or newly_poly:
        dates_str = ", ".join(sorted({p["game_date"] for p in newly_props + newly_poly}))
        lines.append(f"🗓️ <b>Nowo rozliczone ({dates_str}):</b>")

        if newly_props:
            decided = [p for p in newly_props if p.get("status") in ("HIT", "MISS")]
            dnp_cnt = len(newly_props) - len(decided)
            if decided:
                hs = sum(1 for p in decided if p.get("hit_szn"))
                hp = sum(1 for p in decided if p.get("hit_proj"))
                lines.append(
                    f"• <b>Props:</b> {hs}/{len(decided)} ({hs/len(decided)*100:.1f}%) pow. śr."
                    f" | {hp}/{len(decided)} ({hp/len(decided)*100:.1f}%) przeb. proj."
                    + (f" (DNP/brak: {dnp_cnt})" if dnp_cnt else "")
                )
                if len(decided) <= 18:
                    for p in decided:
                        mark = "✅🎯" if p.get("hit_proj") else ("✅" if p.get("hit_szn") else "❌")
                        val_str = f"{p['actual']:.0f}" if float(p["actual"]).is_integer() else f"{p['actual']:.1f}"
                        lines.append(
                            f"  {mark} {p['market']} {p['player']}: <b>{val_str}</b>"
                            f" (śr {p['szn_avg']} | proj {p['proj']})"
                        )
            elif dnp_cnt:
                lines.append(f"• <b>Props:</b> brak rozegranych (DNP/brak: {dnp_cnt})")

        if newly_poly:
            decided_po = [p for p in newly_poly if p.get("status") in ("WIN", "LOSS")]
            pushes_po = sum(1 for p in newly_poly if p.get("status") == "PUSH")
            if decided_po:
                wins = sum(1 for p in decided_po if p.get("won"))
                losses = len(decided_po) - wins
                prof = sum(float(p.get("profit_u", 0.0)) for p in decided_po)
                roi = (prof / len(decided_po)) * 100.0
                lines.append(
                    f"• <b>Polymarket:</b> {wins}-{losses}"
                    + (f" (push: {pushes_po})" if pushes_po else "")
                    + f" | <b>{prof:+.2f}u</b> (ROI {roi:+.1f}%)"
                )
                for p in decided_po[:10]:
                    mark = "✅" if p.get("won") else "❌"
                    side_short = "OV" if "OVER" in p["side"].upper() else "UN"
                    val_str = f"{p['actual']:.0f}" if float(p["actual"]).is_integer() else f"{p['actual']:.1f}"
                    lines.append(
                        f"  {mark} {p['player']} {side_short} {p['line']} {p['market']}"
                        f" @{p['odds']:.2f} → {val_str} ({p['profit_u']:+.2f}u)"
                    )
        lines.append("")

    all_props = [p for p in history["props_picks"] if p.get("status") in ("HIT", "MISS")]
    all_poly = [p for p in history["poly_picks"] if p.get("status") in ("WIN", "LOSS")]
    pending_cnt = sum(1 for p in history["props_picks"] + history["poly_picks"] if not p.get("settled"))

    lines.append("📈 <b>BILANS ŁĄCZNY (od startu zapisu):</b>")
    if all_props:
        tot = len(all_props)
        hs = sum(1 for p in all_props if p.get("hit_szn"))
        hp = sum(1 for p in all_props if p.get("hit_proj"))
        lines.append(
            f"• <b>Props:</b> {hs}/{tot} (<b>{hs/tot*100:.1f}%</b>) pow. śr."
            f" | {hp}/{tot} ({hp/tot*100:.1f}%) przeb. proj."
        )
        by_mkt = {}
        for p in all_props:
            by_mkt.setdefault(p["market"], []).append(p)
        mkt_parts = []
        for mkt in ["PTS", "REB", "AST", "3PM", "2PM", "FTM"]:
            grp = by_mkt.get(mkt, [])
            if grp:
                w = sum(1 for x in grp if x.get("hit_szn"))
                mkt_parts.append(f"{mkt}: {w}/{len(grp)} ({w/len(grp)*100:.0f}%)")
        if mkt_parts:
            lines.append("  " + " | ".join(mkt_parts))
    else:
        lines.append("• <b>Props:</b> brak jeszcze rozliczonych typów.")

    if all_poly:
        wins = sum(1 for p in all_poly if p.get("won"))
        losses = len(all_poly) - wins
        prof = sum(float(p.get("profit_u", 0.0)) for p in all_poly)
        roi = (prof / len(all_poly)) * 100.0
        lines.append(
            f"• <b>Polymarket:</b> {wins}-{losses} | <b>{prof:+.2f}u</b> (ROI {roi:+.1f}%)"
        )
    else:
        lines.append("• <b>Polymarket:</b> brak jeszcze rozliczonych typów.")

    if pending_cnt:
        lines.append(f"\n⏳ Oczekujących na wynik: {pending_cnt}")

    send_telegram("\n".join(lines))


# ==========================================
# 5. SILNIK ANALIZY PROJEKCJI NBA (PER-MINUTE)
# ==========================================
def run_full_analysis(
    game_date: str,
    teams_playing: dict,
    all_players: list,
    send_report: bool = True,
    history: dict = None,
):
    print(f"📊 Przeliczam projekcje NBA {MODEL_VERSION} ({game_date}) dla {len(all_players)} aktywnych graczy...")

    team_pace = {}
    team_recent_events = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        f_sched = [
            ex.submit(fetch_team_schedule_and_pace, tid) for tid in teams_playing
        ]
        for f in as_completed(f_sched):
            tid, pace, ev_ids = f.result()
            team_pace[tid] = pace
            team_recent_events[tid] = ev_ids

    unique_events = {
        eid for ev_list in team_recent_events.values() for eid in ev_list
    }
    boxscores = {}
    with ThreadPoolExecutor(max_workers=15) as ex:
        f_boxes = [
            ex.submit(fetch_boxscore_team_stats, eid) for eid in unique_events
        ]
        for f in as_completed(f_boxes):
            eid, bdata = f.result()
            if bdata:
                boxscores[eid] = bdata

    team_opp_allowed = {}
    for tid in teams_playing:
        opp_rows = []
        for eid in team_recent_events.get(tid, []):
            bdata = boxscores.get(eid, {})
            for box_tid, stats in bdata.items():
                if box_tid != tid:
                    opp_rows.append(stats)
        if opp_rows:
            df_opp = pd.DataFrame(opp_rows)
            team_opp_allowed[tid] = df_opp.mean().to_dict()
        else:
            team_opp_allowed[tid] = {
                "PTS": 113.0,
                "REB": 43.5,
                "AST": 26.0,
                "3PM": 13.0,
                "2PM": 28.0,
                "FTM": 17.5,
                "PRA": 182.5,
            }

    avg_pace = sum(team_pace.values()) / len(team_pace)
    avg_allowed = pd.DataFrame(team_opp_allowed.values()).mean().to_dict()

    player_profiles = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        f_logs = [ex.submit(fetch_player_gamelog, p) for p in all_players]
        for f in as_completed(f_logs):
            res = f.result()
            if res:
                player_profiles.append(res)

    records = []
    stat_map = [
        ("Punkty (PTS)", "PTS", 11.0),
        ("Zbiórki (REB)", "REB", 4.5),
        ("Asysty (AST)", "AST", 3.5),
        ("Rzuty za 3 (3PM)", "3PM", 1.8),
        ("Rzuty za 2 (2PM)", "2PM", 3.5),
        ("Rzuty wolne (FTM)", "FTM", 2.5),
    ]

    for p in player_profiles:
        tid, oid = p["team_id"], p["opp_id"]
        pace_factor = ((team_pace[tid] + team_pace[oid]) / 2.0) / avg_pace

        # Prognozowane minuty bez podwójnego liczenia (0.55 sezon + 0.45 L5, bezpiecznik +/-12% od średniej sezonowej)
        raw_proj_min = 0.55 * p["MIN_SZN"] + 0.45 * p["MIN_L5"]
        proj_min = max(0.88 * p["MIN_SZN"], min(1.12 * p["MIN_SZN"], raw_proj_min))
        p["proj_min"] = proj_min

        p["projections"] = {}
        for label, code, min_vol in stat_map:
            szn_val = p[f"{code}_SZN"]
            hit_l10 = p[f"{code}_HIT_L10"]
            szn_rate = p[f"{code}_RATE_SZN"]
            l5_rate = p[f"{code}_RATE_L5"]

            opp_stat_factor = team_opp_allowed[oid][code] / avg_allowed[code]
            base_rate = 0.55 * szn_rate + 0.45 * l5_rate
            proj = base_rate * proj_min * pace_factor * opp_stat_factor
            p["projections"][code] = proj

            if p["MIN_SZN"] < MIN_MINUTES or szn_val < min_vol:
                continue
            if hit_l10 < MIN_HIT_RATE_L10:
                continue

            edge_pct = ((proj - szn_val) / szn_val) * 100.0
            if edge_pct <= 0:
                continue

            records.append({
                "Rynek": label,
                "code": code,
                "Zawodnik": p["name"],
                "norm_name": p["norm_name"],
                "Mecz": f"{p['team_abbr']} vs {p['opp_abbr']}",
                "Min_Diff": f"{p['MIN_DIFF']:+.1f}",
                "Proj_Min": round(proj_min, 1),
                "Śr_Sezon": round(szn_val, 2),
                "Hit_L10": f"{hit_l10:.0f}%",
                "Projekcja": round(proj, 2),
                "Edge_%": round(edge_pct, 1),
            })

        p["projections"]["PRA"] = (
            p["projections"]["PTS"]
            + p["projections"]["REB"]
            + p["projections"]["AST"]
        )

    if send_report and records:
        all_df = pd.DataFrame(records)
        top_per_market_df = (
            all_df.sort_values(by="Edge_%", ascending=False)
            .groupby("Rynek", sort=False)
            .head(TOP_PER_MARKET)
            .reset_index(drop=True)
        )

        msg_lines = [f"🏀 <b>NBA Player Props Radar {MODEL_VERSION} ({game_date})</b>\n"]
        top_rows_to_log = []
        for market_name, group in top_per_market_df.groupby("Rynek", sort=False):
            msg_lines.append(f"📌 <b>{market_name}</b>")
            for _, row in group.iterrows():
                msg_lines.append(
                    f"• <b>{row['Zawodnik']}</b> ({row['Mecz']} | ~{row['Proj_Min']} min, {row['Min_Diff']})"
                    f"\n  Śr: {row['Śr_Sezon']} → Proj: <b>{row['Projekcja']}</b>"
                    f" (+{row['Edge_%']}%) | Hit L10: {row['Hit_L10']}"
                )
                top_rows_to_log.append({
                    "code": row["code"],
                    "player": row["Zawodnik"],
                    "norm_name": row["norm_name"],
                    "match": row["Mecz"],
                    "szn_avg": float(row["Śr_Sezon"]),
                    "proj": float(row["Projekcja"]),
                    "edge_pct": float(row["Edge_%"]),
                })
            msg_lines.append("")

        if history is not None:
            record_props_picks(history, game_date, top_rows_to_log)

        send_telegram("\n".join(msg_lines))

    return player_profiles


# ==========================================
# 6. MODEL PRAWDOPODOBIEŃSTWA + POLYMARKET SCANNER
# ==========================================
def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def poisson_probs(lam: float, line: float):
    k_over_max = int(math.floor(line))
    k_under_max = int(math.ceil(line)) - 1
    max_k = max(k_over_max, k_under_max, 0)

    cdf = 0.0
    cdf_over = 0.0
    cdf_under = 0.0
    term = math.exp(-lam)
    for k in range(max_k + 1):
        if k > 0:
            term *= lam / k
        cdf += term
        if k == k_over_max:
            cdf_over = cdf
        if k == k_under_max:
            cdf_under = cdf

    raw_over = max(0.0, 1.0 - cdf_over)
    raw_under = cdf_under if k_under_max >= 0 else 0.0
    total = raw_over + raw_under
    if total <= 0:
        return 0.5, 0.5
    return raw_over / total, raw_under / total


def compute_line_probabilities(player_profile: dict, code: str, line: float):
    df_g = player_profile["gamelog_df"]
    s = df_g[code]
    proj = player_profile["projections"][code]

    hr_over_l10 = (s.head(10) > line).mean() * 100
    hr_under_l10 = (s.head(10) < line).mean() * 100

    if code in ["3PM", "2PM", "FTM"]:
        p_ov, p_un = poisson_probs(proj, line)
        model_over, model_under = p_ov * 100, p_un * 100
    else:
        std_dev = max(s.std(), proj * 0.22)
        if line % 1 == 0:
            raw_ov = 1.0 - norm_cdf(((line + 0.5) - proj) / std_dev)
            raw_un = norm_cdf(((line - 0.5) - proj) / std_dev)
            tot = max(1e-6, raw_ov + raw_un)
            model_over = (raw_ov / tot) * 100
            model_under = (raw_un / tot) * 100
        else:
            model_over = (1.0 - norm_cdf((line - proj) / std_dev)) * 100
            model_under = norm_cdf((line - proj) / std_dev) * 100

    prob_over = max(2.0, min(98.0, 0.60 * model_over + 0.40 * hr_over_l10))
    prob_under = max(2.0, min(98.0, 0.60 * model_under + 0.40 * hr_under_l10))

    return {
        "proj": proj,
        "prob_over": prob_over,
        "prob_under": prob_under,
        "hr_over_l10": hr_over_l10,
        "hr_under_l10": hr_under_l10,
    }


def parse_polymarket_prop(question: str):
    q = question.strip()
    stat_map = {
        "points + rebounds + assists": "PRA",
        "points+rebounds+assists": "PRA",
        "points": "PTS",
        "rebounds": "REB",
        "assists": "AST",
    }

    m_ou = re.match(
        r"^(.+?):\s*(Points\s*\+\s*Rebounds\s*\+\s*Assists|Points|Rebounds|Assists)\s*O/U\s*(\d+(?:\.\d+)?)",
        q,
        re.IGNORECASE,
    )
    if m_ou:
        p_name = normalize_name(m_ou.group(1))
        s_key = re.sub(r"\s+", " ", m_ou.group(2).lower())
        code = stat_map.get(s_key)
        return p_name, code, float(m_ou.group(3)), True

    m_plus = re.match(
        r"^(.+?):\s*(\d+)\+\s*(Points\s*\+\s*Rebounds\s*\+\s*Assists|Points|Rebounds|Assists)",
        q,
        re.IGNORECASE,
    )
    if m_plus:
        p_name = normalize_name(m_plus.group(1))
        line_val = float(m_plus.group(2)) - 0.5
        s_key = re.sub(r"\s+", " ", m_plus.group(3).lower())
        code = stat_map.get(s_key)
        return p_name, code, line_val, False

    return None, None, None, None


def scan_polymarket_value(
    player_profiles: list,
    state: dict,
    history: dict = None,
    game_date: str = "",
):
    if not ENABLE_POLYMARKET or not player_profiles:
        return

    try:
        players_by_norm = {p["norm_name"]: p for p in player_profiles}
        alerted_keys = set(state.get("alerted_poly_keys", []))

        url = "https://gamma-api.polymarket.com/events"
        params = {
            "tag_slug": "nba",
            "active": "true",
            "closed": "false",
            "limit": 100,
        }
        resp = requests.get(url, params=params, headers=HEADERS, timeout=10)
        if resp.status_code != 200:
            return

        events = resp.json()
        if not isinstance(events, list):
            return

        new_findings = []
        for ev in events:
            for m in ev.get("markets", []):
                if m.get("closed") or not m.get("active", True):
                    continue
                if m.get("acceptingOrders") is False:
                    continue

                question = m.get("question", "")
                p_norm, code, line_val, is_ou = parse_polymarket_prop(question)
                if not p_norm or not code or p_norm not in players_by_norm:
                    continue

                outcomes = m.get("outcomes", [])
                if isinstance(outcomes, str):
                    outcomes = json.loads(outcomes)
                if len(outcomes) < 2:
                    continue

                out0 = str(outcomes[0]).strip().lower()
                out1 = str(outcomes[1]).strip().lower()
                if out0 not in ["over", "yes"] or out1 not in ["under", "no"]:
                    continue

                best_bid_raw = m.get("bestBid")
                best_ask_raw = m.get("bestAsk")
                if best_bid_raw is None or best_ask_raw is None:
                    continue
                try:
                    best_bid = float(best_bid_raw)
                    best_ask = float(best_ask_raw)
                except Exception:
                    continue

                spread = round(best_ask - best_bid, 4)
                if best_bid <= 0.01 or best_ask >= 0.99 or spread <= 0 or spread > POLY_MAX_SPREAD:
                    continue

                ask_over = best_ask
                ask_under = round(1.0 - best_bid, 4)

                player_prof = players_by_norm[p_norm]
                calc = compute_line_probabilities(player_prof, code, line_val)
                mkt_id = str(m.get("id", question))

                # 1. OVER / YES
                if ask_over > 0 and calc["prob_over"] >= POLY_MIN_MODEL_PROB:
                    odds_over = round(1.0 / ask_over, 2)
                    if POLY_MIN_ODDS <= odds_over <= POLY_MAX_ODDS:
                        val_over = ((calc["prob_over"] / 100.0) / ask_over - 1.0) * 100.0
                        key_over = f"{mkt_id}_OVER"
                        if val_over >= POLY_MIN_VALUE_PCT and key_over not in alerted_keys:
                            alerted_keys.add(key_over)
                            new_findings.append({
                                "id": key_over,
                                "player": player_prof["name"],
                                "norm_name": player_prof["norm_name"],
                                "match": f"{player_prof['team_abbr']} vs {player_prof['opp_abbr']}",
                                "code": code,
                                "side": "OVER / YES",
                                "line": line_val,
                                "poly_price_cents": round(ask_over * 100, 1),
                                "spread_cents": round(spread * 100, 1),
                                "poly_odds": odds_over,
                                "proj": round(calc["proj"], 2),
                                "model_prob": round(calc["prob_over"], 1),
                                "value_pct": round(val_over, 1),
                                "hr_l10": round(calc["hr_over_l10"], 0),
                            })

                # 2. UNDER
                szn_avg = float(player_prof.get(f"{code}_SZN", calc["proj"]))
                ref_level = max(szn_avg, calc["proj"], 1.0)
                if (
                    is_ou
                    and ask_under > 0
                    and calc["prob_under"] >= POLY_MIN_MODEL_PROB
                    and line_val <= ref_level * 1.45
                ):
                    odds_under = round(1.0 / ask_under, 2)
                    if POLY_MIN_ODDS <= odds_under <= POLY_MAX_ODDS:
                        val_under = ((calc["prob_under"] / 100.0) / ask_under - 1.0) * 100.0
                        key_under = f"{mkt_id}_UNDER"
                        if val_under >= POLY_MIN_VALUE_PCT and key_under not in alerted_keys:
                            alerted_keys.add(key_under)
                            new_findings.append({
                                "id": key_under,
                                "player": player_prof["name"],
                                "norm_name": player_prof["norm_name"],
                                "match": f"{player_prof['team_abbr']} vs {player_prof['opp_abbr']}",
                                "code": code,
                                "side": "UNDER",
                                "line": line_val,
                                "poly_price_cents": round(ask_under * 100, 1),
                                "spread_cents": round(spread * 100, 1),
                                "poly_odds": odds_under,
                                "proj": round(calc["proj"], 2),
                                "model_prob": round(calc["prob_under"], 1),
                                "value_pct": round(val_under, 1),
                                "hr_l10": round(calc["hr_under_l10"], 0),
                            })

        state["alerted_poly_keys"] = list(alerted_keys)

        if new_findings:
            new_findings.sort(key=lambda x: x["value_pct"], reverse=True)
            sent_findings = new_findings[:8]
            lines = [
                f"💎 <b>POLYMARKET VALUE RADAR ({MODEL_VERSION} | Model ≥ {POLY_MIN_MODEL_PROB:.0f}% |"
                f" kurs ≥ {POLY_MIN_ODDS:.2f})</b>\n"
            ]
            for item in sent_findings:
                lines.append(
                    f"• <b>{item['player']}</b> ({item['match']})\n"
                    f"  Rynek: <b>{item['side']} {item['line']} {item['code']}</b>\n"
                    f"  Polymarket Ask: <b>{item['poly_price_cents']}¢</b> (kurs ~{item['poly_odds']:.2f} | spread {item['spread_cents']:.0f}¢) "
                    f"| Model: <b>{item['model_prob']}%</b> (Proj: {item['proj']})\n"
f"  🔥 <b>VALUE: +{item['value_pct']}%</b> | Hit L10: {item['hr_l10']:.0f}%"
                )

            if history is not None and game_date:
                record_poly_picks(history, game_date, sent_findings)

            send_telegram("\n".join(lines))

    except Exception as e:
        print(f"⚠️ Pominięto skan Polymarket: {e}")


# ==========================================
# 7. GŁÓWNY CYKL WYKONAWCZY
# ==========================================
def main():
    warsaw_now = get_warsaw_now()
    now_str = warsaw_now.strftime("%H:%M %Z")
    now_ts = time.time()
    game_date = get_nba_date()

    state = load_state()
    history = load_history()
    is_new_day = state.get("game_date") != game_date

    print(
        f"⏱️ Start cyklu ({MODEL_VERSION}): {now_str} | Dzień NBA: {game_date} | Nowy dzień: {is_new_day}"
        f" | Force report: {FORCE_FULL_REPORT} | Force settle: {FORCE_SETTLE}"
    )

    # 0. Automatyczne rozliczanie zaległych typów
    has_pending_old = any(
        (not p.get("settled") and p.get("game_date", "") < game_date)
        for p in history["props_picks"] + history["poly_picks"]
    )
    should_try_settle = FORCE_SETTLE or (
        has_pending_old
        and (is_new_day or now_ts - float(state.get("last_settle_attempt_ts", 0)) >= POLY_INTERVAL_SEC)
    )
    if should_try_settle:
        state["last_settle_attempt_ts"] = now_ts
        newly_props, newly_poly = settle_history(history, game_date)
        if newly_props or newly_poly or FORCE_SETTLE:
            send_settlement_summary(history, newly_props, newly_poly)

    teams_playing = get_todays_teams(game_date)
    if not teams_playing:
        print(f"⚠️ Brak meczów NBA w dniu {game_date}.")
        if is_new_day:
            state.update({
                "game_date": game_date,
                "known_injuries": {},
                "alerted_poly_keys": [],
                "no_games_notified": True,
            })
        save_state(state)
        save_history(history)
        return

    # 1. Aktualne składy i kontuzje
    all_players = []
    current_injuries = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = [
            ex.submit(fetch_team_roster, info) for info in teams_playing.values()
        ]
        for f in as_completed(futures):
            tid, players, injured = f.result()
            all_players.extend(players)
            current_injuries[tid] = injured

    # 2. Nowy dzień NBA lub ręczne uruchomienie raportu
    if is_new_day or FORCE_FULL_REPORT:
        state["game_date"] = game_date
        state["known_injuries"] = current_injuries
        if is_new_day:
            state["alerted_poly_keys"] = []
        state["last_poly_scan_ts"] = now_ts
        state["last_heartbeat_hour"] = warsaw_now.hour

        profiles = run_full_analysis(
            game_date,
            teams_playing,
            all_players,
            send_report=True,
            history=history,
        )
        scan_polymarket_value(profiles, state, history=history, game_date=game_date)
        save_state(state)
        save_history(history)
        return

    # 3. Standardowy cykl — sprawdzanie zmian w składach
    prev_injuries = state.get("known_injuries", {})
    new_out_alerts = []
    new_return_alerts = []

    for tid, info in teams_playing.items():
        if tid not in current_injuries:
            continue
        cur_list = current_injuries[tid]
        if not cur_list and not any(p["team_id"] == tid for p in all_players):
            continue

        prev_set = set(prev_injuries.get(tid, []))
        cur_set = set(cur_list)

        added = cur_set - prev_set
        returned = prev_set - cur_set
        abbr = info["team_abbr"]

        if added:
            new_out_alerts.append(f"• <b>{abbr}</b>: {', '.join(added)}")
        if returned:
            new_return_alerts.append(f"• <b>{abbr}</b>: {', '.join(returned)}")

        prev_injuries[tid] = list(cur_set)

    state["known_injuries"] = prev_injuries

    if new_out_alerts or new_return_alerts:
        msg_parts = [f"🚨 <b>ZMIANY W SKŁADACH NBA ({now_str})</b>"]
        if new_out_alerts:
            msg_parts.append(
                "🚑 <b>Nowe absencje (Out/Doubtful):</b>\n" + "\n".join(new_out_alerts)
            )
        if new_return_alerts:
            msg_parts.append(
                "✅ <b>Powroty do składu (zdjęci z listy Out):</b>\n" + "\n".join(new_return_alerts)
            )
        msg_parts.append("🔄 Przeliczam projekcje i wysyłam zaktualizowany raport...")
        send_telegram("\n\n".join(msg_parts))

        profiles = run_full_analysis(
            game_date,
            teams_playing,
            all_players,
            send_report=True,
            history=history,
        )
        state["last_poly_scan_ts"] = now_ts
        scan_polymarket_value(profiles, state, history=history, game_date=game_date)

    # 4. Zbiorczy skan Polymarket co ~60 minut
    elif now_ts - float(state.get("last_poly_scan_ts", 0)) >= POLY_INTERVAL_SEC:
        state["last_poly_scan_ts"] = now_ts
        profiles = run_full_analysis(
            game_date,
            teams_playing,
            all_players,
            send_report=False,
        )
        scan_polymarket_value(profiles, state, history=history, game_date=game_date)

    # 5. Heartbeat co pełną godzinę
    if warsaw_now.hour != int(state.get("last_heartbeat_hour", -1)):
        state["last_heartbeat_hour"] = warsaw_now.hour
        send_telegram(
            f"💓 <b>NBA Radar Heartbeat ({MODEL_VERSION})</b> ({now_str}) — GitHub Actions aktywny"
            f" (check co 5 min | Polymarket co 60 min)."
        )

    save_state(state)
    save_history(history)


if __name__ == "__main__":
    main()
