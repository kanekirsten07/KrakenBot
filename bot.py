import os
import asyncio
from datetime import datetime, timezone
import aiohttp
import discord
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID"))

NHL_BASE = "https://api-web.nhle.com/v1"

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# Track active games: { game_id: {"thread": discord.Thread, "seen_events": set(), "players": dict} }
active_games = {}

import json

PWHL_BASE = "https://lscluster.hockeytech.com/feed/index.php"
PWHL_KEY = "446521baf8c38984"

# Track active PWHL games: { game_id: {"thread": discord.Thread, "seen_events": set()} }
active_pwhl_games = {}


def parse_hockeytech_json(raw_text: str) -> dict:
    """Strips optional JSONP wrapper parentheses from HockeyTech responses."""
    cleaned = raw_text.strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = cleaned[1:-1]
    return json.loads(cleaned)


def format_pwhl_event_embed(event: dict, game_info: dict) -> discord.Embed | None:
    """Formats PWHL play-by-play events into Discord embeds."""
    event_type = str(event.get("event", "")).lower()
    details = event.get("details", {})
    period = details.get("period", {}).get("shortName") or event.get("period", "?")
    time_str = details.get("time") or event.get("time", "00:00")

    away_abbr = game_info.get("away_abbr", "AWY")
    home_abbr = game_info.get("home_abbr", "HME")
    team_abbr = details.get("team", {}).get("abbreviation", "")

    # 1. GOAL SCORED
    if event_type == "goal":
        scorer_obj = details.get("scoredBy", {})
        scorer = f"{scorer_obj.get('firstName', '')} {scorer_obj.get('lastName', '')}".strip() or "Unknown"

        assists_list = []
        for a in details.get("assists", []):
            name = f"{a.get('firstName', '')} {a.get('lastName', '')}".strip()
            if name:
                assists_list.append(name)
        assists = ", ".join(assists_list) or "Unassisted"

        away_score = details.get("visitingGoals", game_info.get("away_score", 0))
        home_score = details.get("homeGoals", game_info.get("home_score", 0))

        embed = discord.Embed(
            title=f"🚨 PWHL {team_abbr} GOAL! ({away_abbr} {away_score} - {home_score} {home_abbr})",
            description=f"**Scorer:** {scorer}\n**Assists:** {assists}",
            color=discord.Color.purple(),
        )
        embed.set_footer(text=f"Period {period} • {time_str}")
        return embed

    # 2. PENALTY CALLED
    elif event_type == "penalty":
        taken_by = details.get("takenBy", {})
        offender = f"{taken_by.get('firstName', '')} {taken_by.get('lastName', '')}".strip() or "Team Bench"
        infraction = details.get("description", "Penalty")
        minutes = details.get("minutes", 2)

        embed = discord.Embed(
            title=f"⚠️ PWHL {team_abbr} Penalty — {infraction} ({minutes} min)",
            description=f"**Committed by:** {offender}",
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"Period {period} • {time_str}")
        return embed

    # 3. PERIOD END
    elif event_type in ("period_end", "period-end"):
        away_score = game_info.get("away_score", 0)
        home_score = game_info.get("home_score", 0)

        embed = discord.Embed(
            title=f"🛑 PWHL End of Period {period}",
            description=f"**Current Score:** {away_abbr} **{away_score}** — **{home_score}** {home_abbr}",
            color=discord.Color.blurple(),
        )
        return embed

    return None

PWHL_TEAM_ABBRS = {
    "boston": "BOS",
    "fleet": "BOS",
    "minnesota": "MIN",
    "frost": "MIN",
    "montreal": "MTL",
    "montréal": "MTL",
    "victoire": "MTL",
    "new york": "NY",
    "sirens": "NY",
    "ottawa": "OTT",
    "charge": "OTT",
    "toronto": "TOR",
    "sceptres": "TOR",
}


def resolve_pwhl_team(game: dict, side: str) -> str:
    """Extracts the PWHL team abbreviation or name from a HockeyTech scorebar game dict."""
    # Check common HockeyTech keys (Visitor* vs Visiting* vs Home*)
    prefixes = ["Visitor", "Visiting"] if side == "away" else ["Home"]
    for prefix in prefixes:
        for suffix in ("Code", "Abbrev", "NickName", "LongName", "City", "Name"):
            val = game.get(f"{prefix}{suffix}")
            if val and isinstance(val, str):
                cleaned = val.strip()
                # If it's already a short code (2-4 chars), return it directly
                if 2 <= len(cleaned) <= 4 and cleaned.isupper():
                    return cleaned
                # Match against known PWHL cities/nicknames
                lower = cleaned.lower()
                for key, abbr in PWHL_TEAM_ABBRS.items():
                    if key in lower:
                        return abbr
                return cleaned
    return "AWY" if side == "away" else "HME"


@tasks.loop(seconds=60)
async def check_todays_pwhl_games():
    """Checks today's PWHL schedule via scorebar and creates game threads."""
    channel = client.get_channel(CHANNEL_ID)
    if channel is None:
        try:
            channel = await client.fetch_channel(CHANNEL_ID)
        except Exception as exc:
            print(f"[PWHL] Could not fetch CHANNEL_ID {CHANNEL_ID}: {exc}")
            return

    today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
    params = {
        "feed": "modulekit",
        "view": "scorebar",
        "numberofdaysback": "1",
        "numberofdaysahead": "1",
        "key": PWHL_KEY,
        "client_code": "pwhl",
        "fmt": "json",
    }

    async with aiohttp.ClientSession() as session:
        async with session.get(PWHL_BASE, params=params) as resp:
            if resp.status != 200:
                print(f"[PWHL] Scorebar request failed with HTTP {resp.status}")
                return
            data = parse_hockeytech_json(await resp.text())

    # Scorebar returns actual game dicts (unlike gamesperday, which only returns date counts)
    games = data.get("SiteKit", {}).get("Scorebar", [])
    if isinstance(games, dict):
        games = list(games.values())

    for game in games:
        game_id = str(game.get("ID") or game.get("id") or "")
        game_date = str(game.get("Date") or game.get("game_date") or "")
        status = str(game.get("GameStatusString") or game.get("game_status") or "").lower()

        if not game_id or game_date != today_str:
            continue

        if game_id in active_pwhl_games or "final" in status:
            continue

        print(f"game: {game}")

        away = resolve_pwhl_team(game, "away")
        home = resolve_pwhl_team(game, "home")
        thread_name = f"🏒 PWHL GDT: {away} @ {home} ({today_str})"

        starter_msg = await channel.send(f"**PWHL Game Thread Created:** {away} @ {home}")
        thread = await starter_msg.create_thread(name=thread_name, auto_archive_duration=1440)

        active_pwhl_games[game_id] = {
            "thread": thread,
            "seen_events": set(),
            "away_abbr": away,
            "home_abbr": home,
            "away_score": game.get("VisitorGoals", 0),
            "home_score": game.get("HomeGoals", 0),
        }
        print(f"PWHL GDT Created thread for {away} @ {home} (ID: {game_id}, status: {status})")


@tasks.loop(seconds=15)
async def poll_live_pwhl_games():
    """Polls live PWHL play-by-play events every 15 seconds."""
    if not active_pwhl_games:
        return

    async with aiohttp.ClientSession() as session:
        for game_id, state in list(active_pwhl_games.items()):
            params = {
                "feed": "statviewfeed",
                "view": "gameCenter",
                "game_id": game_id,
                "tab": "pxp",
                "key": PWHL_KEY,
                "client_code": "pwhl",
            }
            async with session.get(PWHL_BASE, params=params) as resp:
                if resp.status != 200:
                    continue
                pbp = parse_hockeytech_json(await resp.text())

            # Update latest score from gameCenter header if present
            details = pbp.get("details", {})
            state["away_score"] = details.get("visitingTeam", {}).get("goals", state["away_score"])
            state["home_score"] = details.get("homeTeam", {}).get("goals", state["home_score"])

            thread: discord.Thread = state["thread"]

            for idx, event in enumerate(pbp.get("periods", []) if isinstance(pbp.get("periods"), list) else pbp.get("pxp", [])):
                # Create a deterministic key per event so goals/penalties never duplicate
                ev_details = event.get("details", {})
                event_key = ev_details.get("eventId") or f"{event.get('event')}-{ev_details.get('period', {}).get('shortName')}-{ev_details.get('time')}-{idx}"

                if event_key in state["seen_events"]:
                    continue

                state["seen_events"].add(event_key)
                embed = format_pwhl_event_embed(event, state)
                if embed:
                    await thread.send(embed=embed)

            status_str = str(details.get("status", "")).lower()
            if "final" in status_str:
                final_embed = discord.Embed(
                    title=f"🏁 PWHL FINAL: {state['away_abbr']} {state['away_score']} — {state['home_score']} {state['home_abbr']}",
                    color=discord.Color.red(),
                )
                await thread.send(embed=final_embed)
                del active_pwhl_games[game_id]


def build_roster_map(pbp_data: dict) -> dict:
    """Maps playerId -> 'First Last (#00)' from the play-by-play rosterSpots."""
    players = {}
    for p in pbp_data.get("rosterSpots", []):
        pid = p.get("playerId")
        first = p.get("firstName", {}).get("default", "")
        last = p.get("lastName", {}).get("default", "")
        num = p.get("sweaterNumber", "")
        players[pid] = f"{first} {last} (#{num})".strip()
    return players


def build_team_map(pbp_data: dict) -> dict:
    """Maps teamId -> Team Abbreviation (e.g., 'SEA', 'TOR')."""
    away = pbp_data.get("awayTeam", {})
    home = pbp_data.get("homeTeam", {})
    return {
        away.get("id"): away.get("abbrev", "AWY"),
        home.get("id"): home.get("abbrev", "HME"),
    }


def format_event_embed(play: dict, players: dict, teams: dict, pbp_data: dict) -> discord.Embed | None:
    event_type = play.get("typeDescKey")
    details = play.get("details", {})
    period = play.get("periodDescriptor", {}).get("number", "?")
    time_in_period = play.get("timeInPeriod", "00:00")
    team_abbr = teams.get(details.get("eventOwnerTeamId"), "")

    away_abbr = pbp_data.get("awayTeam", {}).get("abbrev", "AWY")
    home_abbr = pbp_data.get("homeTeam", {}).get("abbrev", "HME")

    # 1. GOAL SCORED
    if event_type == "goal":
        scorer = players.get(details.get("scoringPlayerId"), "Unknown")
        a1 = players.get(details.get("assist1PlayerId"))
        a2 = players.get(details.get("assist2PlayerId"))
        assists = ", ".join(filter(None, [a1, a2])) or "Unassisted"
        shot_type = details.get("shotType", "").capitalize()

        away_score = details.get("awayScore", 0)
        home_score = details.get("homeScore", 0)

        embed = discord.Embed(
            title=f"🚨 {team_abbr} GOAL! ({away_abbr} {away_score} - {home_score} {home_abbr})",
            description=f"**Scorer:** {scorer}\n**Assists:** {assists}\n**Shot:** {shot_type}",
            color=discord.Color.green(),
        )
        embed.set_footer(text=f"Period {period} • {time_in_period}")
        return embed

    # 2. PENALTY CALLED
    elif event_type == "penalty":
        offender = players.get(details.get("committedByPlayerId"), "Team Bench")
        infraction = details.get("descKey", "penalty").replace("-", " ").title()
        minutes = details.get("duration", 2)

        embed = discord.Embed(
            title=f"⚠️ {team_abbr} Penalty — {infraction} ({minutes} min)",
            description=f"**Committed by:** {offender}",
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"Period {period} • {time_in_period}")
        return embed

    # 3. PERIOD END
    elif event_type == "period-end":
        away_score = pbp_data.get("awayTeam", {}).get("score", 0)
        home_score = pbp_data.get("homeTeam", {}).get("score", 0)

        embed = discord.Embed(
            title=f"🛑 End of Period {period}",
            description=f"**Current Score:** {away_abbr} **{away_score}** — **{home_score}** {home_abbr}",
            color=discord.Color.blurple(),
        )
        return embed

    # 4. GAME END
    elif event_type == "game-end":
        away_score = pbp_data.get("awayTeam", {}).get("score", 0)
        home_score = pbp_data.get("homeTeam", {}).get("score", 0)

        embed = discord.Embed(
            title=f"🏁 FINAL: {away_abbr} {away_score} — {home_score} {home_abbr}",
            color=discord.Color.red(),
        )
        return embed

    return None


@tasks.loop(seconds=60)
async def check_todays_games():
    channel = client.get_channel(CHANNEL_ID)
    if channel is None:
        try:
            channel = await client.fetch_channel(CHANNEL_ID)
        except Exception as exc:
            print(f"Could not access CHANNEL_ID {CHANNEL_ID}: {exc}")
            return

    today_str = datetime.now().astimezone().strftime("%Y-%m-%d")

    async with aiohttp.ClientSession() as session:
        async with session.get(f"{NHL_BASE}/schedule/{today_str}") as resp:
            if resp.status != 200:
                print(f"Schedule fetch failed with status {resp.status}")
                return
            data = await resp.json()

    for day in data.get("gameWeek", []):
        if day.get("date") != today_str:
            continue

        for game in day.get("games", []):
            game_id = game["id"]
            state = game.get("gameState")

            if game_id in active_games or state in ("FINAL", "OFF"):
                continue

            # Include "FUT" if you want threads created before pre-game starts
            if state in ("FUT", "PRE", "LIVE", "CRIT"):
                away = game["awayTeam"]["abbrev"]
                home = game["homeTeam"]["abbrev"]
                thread_name = f"NHL GDT: {away} @ {home} ({today_str})"

                starter_msg = await channel.send(f"**Game Thread Created:** {away} @ {home}")
                thread = await starter_msg.create_thread(name=thread_name, auto_archive_duration=1440)

                active_games[game_id] = {
                    "thread": thread,
                    "seen_events": set(),
                    "players": {},
                    "teams": {},
                }
                print(f"Created thread for {away} @ {home} (ID: {game_id}, state: {state})")


@tasks.loop(seconds=15)
async def poll_live_games():
    """Polls play-by-play for all active game threads every 15 seconds."""
    if not active_games:
        return

    async with aiohttp.ClientSession() as session:
        for game_id, state in list(active_games.items()):
            url = f"{NHL_BASE}/gamecenter/{game_id}/play-by-play"
            async with session.get(url) as resp:
                if resp.status != 200:
                    continue
                pbp = await resp.json()

            # Refresh roster/team maps if not yet populated
            if not state["players"]:
                state["players"] = build_roster_map(pbp)
                state["teams"] = build_team_map(pbp)

            thread: discord.Thread = state["thread"]

            for play in pbp.get("plays", []):
                event_id = play.get("eventId")
                if event_id in state["seen_events"]:
                    continue

                state["seen_events"].add(event_id)
                embed = format_event_embed(play, state["players"], state["teams"], pbp)
                if embed:
                    await thread.send(embed=embed)

            # Clean up tracking after the game ends
            if pbp.get("gameState") in ("FINAL", "OFF"):
                print(f"Game {game_id} finished. Stopping tracking.")
                del active_games[game_id]


@client.event
async def on_ready():
    print(f"Logged in as {client.user}")
    if not check_todays_games.is_running():
        check_todays_games.start()
    if not poll_live_games.is_running():
        poll_live_games.start()
    if not check_todays_pwhl_games.is_running():
        check_todays_pwhl_games.start()
    if not poll_live_pwhl_games.is_running():
        poll_live_pwhl_games.start()


@client.event
async def on_message(message: discord.Message):
    # Ignore messages sent by bots (including this bot)
    if message.author.bot:
        return

    # Only react inside threads tracked in active_games
    tracked_thread_ids = {
        *(game["thread"].id for game in active_games.values()),
        *(game["thread"].id for game in active_pwhl_games.values()) }
    if message.channel.id not in tracked_thread_ids:
        return

    content = message.content.lower()

    if "goal" in content or "score" in content:
        await message.add_reaction("🚨")
    elif "ref" in content or "refs" in content:
        await message.add_reaction("🦓")
    elif "kraken hockey" in content:
        await message.add_reaction("🦑")
    elif "good bot" in content:
        await message.reply("gotchu fam")


client.run(TOKEN)