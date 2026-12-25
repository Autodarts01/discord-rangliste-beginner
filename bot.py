import os
import re
import io
import time
import asyncio
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
import gspread

from PIL import Image, ImageDraw, ImageFont

from discord.ext import commands, tasks
from google.oauth2.service_account import Credentials


# =========================================================
# KONFIGURATION
# =========================================================

TOKEN = os.environ["DISCORD_TOKEN"]
GOOGLE_SHEET_ID = os.environ["GOOGLE_SHEET_ID"]

TZ = ZoneInfo("Europe/Vienna")

MATCH_CHANNEL_NAME = "match-ergebnisse"
TABLE_CHANNEL_NAME = "ranglisten-tabelle"
INFO_CHANNEL_NAME = "ranglisten-info"
ADMIN_CHANNEL_NAME = "admin-chat"

UPDATE_HOURS = {8, 12, 18, 22}
CACHE_TTL_SECONDS = 5.0

# =========================================================
# MONATS-LIMITS
# =========================================================

MAX_MONTHLY_GAMES = 30
MAX_MONTHLY_HEAD_TO_HEAD = 2


# =========================================================
# GOOGLE SHEETS
# =========================================================

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

credentials = Credentials.from_service_account_info(
    {
        "type": "service_account",
        "project_id": os.environ["GOOGLE_PROJECT_ID"],
        "private_key_id": os.environ["GOOGLE_PRIVATE_KEY_ID"],
        "private_key": os.environ["GOOGLE_PRIVATE_KEY"].replace("\\n", "\n"),
        "client_email": os.environ["GOOGLE_CLIENT_EMAIL"],
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "token_uri": "https://oauth2.googleapis.com/token",
    },
    scopes=SCOPES,
)

gc = gspread.authorize(credentials)
spreadsheet = gc.open_by_key(GOOGLE_SHEET_ID)

ergebnis_sheet = spreadsheet.worksheet("Ergebnis")
tabelle_sheet = spreadsheet.worksheet("Tabelle")
final_sheet = spreadsheet.worksheet("Tabelle final")


# =========================================================
# DISCORD
# =========================================================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)


# =========================================================
# GOOGLE-SHEET ÜBERSCHRIFTEN
# =========================================================

ERGEBNIS_HEADER = [
    "Spieler A",
    "Spieler B",
    "Legs A",
    "Legs B",
    "Bot",
    "Bot",
    "Gewinner",
    "Datum",
]

TABELLE_HEADER = [
    "Rang",
    "Name",
    "Spiele",
    "Siege",
    "Niederlage",
    "Legs +",
    "Legs -",
    "Leg Dif",
    "Punkte",
]


# =========================================================
# CACHE & SCHRIFTART-STATUS
# =========================================================

_match_cache = {
    "timestamp": 0.0,
    "month": None,
    "rows": None,
}

_font_cache = {
    "regular": None,
    "title": None,
}


def invalidate_match_cache():
    _match_cache["timestamp"] = 0.0
    _match_cache["rows"] = None


# =========================================================
# HILFSFUNKTIONEN
# =========================================================

def jetzt():
    return datetime.now(TZ)


def get_channel(name):
    for guild in bot.guilds:
        channel = discord.utils.get(
            guild.text_channels,
            name=name
        )
        if channel:
            return channel
    return None


def is_admin(member):
    return (
        isinstance(member, discord.Member)
        and member.guild_permissions.administrator
    )


def normalize_name(name):
    return " ".join(
        name.strip().lower().split()
    )


# =========================================================
# MONATLICHE SPIELSTATISTIK & GEGNER-VERFÜGBARKEIT
# =========================================================

def get_monthly_player_counts(matches=None):
    """
    Gibt zurück:
    {
        "spielername": anzahl_spiele
    }
    Es werden nur Spiele des aktuellen Monats gezählt.
    """
    if matches is None:
        matches = get_match_rows()

    counts = {}

    for match in matches:
        p1 = normalize_name(match["spieler_a"])
        p2 = normalize_name(match["spieler_b"])

        counts[p1] = counts.get(p1, 0) + 1
        counts[p2] = counts.get(p2, 0) + 1

    return counts


def get_monthly_head_to_head_count(player_a, player_b, matches=None):
    """
    Zählt, wie oft zwei Spieler im aktuellen Monat gegeneinander gespielt haben.
    Die Reihenfolge ist egal.
    """
    if matches is None:
        matches = get_match_rows()

    player_a = normalize_name(player_a)
    player_b = normalize_name(player_b)

    count = 0

    for match in matches:
        match_a = normalize_name(match["spieler_a"])
        match_b = normalize_name(match["spieler_b"])

        same_pair = (
            (match_a == player_a and match_b == player_b)
            or (match_a == player_b and match_b == player_a)
        )

        if same_pair:
            count += 1

    return count


def get_player_remaining_games(player_name, counts=None):
    """
    Gibt zurück, wie viele Spiele der Spieler in diesem Monat noch machen darf.
    """
    if counts is None:
        counts = get_monthly_player_counts()

    player_key = normalize_name(player_name)
    played = counts.get(player_key, 0)
    remaining = MAX_MONTHLY_GAMES - played

    return max(remaining, 0)


def get_available_opponents_for_player(player_name, all_players, matches=None):
    """
    Gibt eine Übersicht zurück, wie viele Spiele gegen jeden anderen Spieler
    im aktuellen Monat noch absolviert werden dürfen.
    """
    if matches is None:
        matches = get_match_rows()

    player_key = normalize_name(player_name)
    h2h_counts = {}

    for match in matches:
        p1 = normalize_name(match["spieler_a"])
        p2 = normalize_name(match["spieler_b"])

        if p1 == player_key:
            h2h_counts[p2] = h2h_counts.get(p2, 0) + 1
        elif p2 == player_key:
            h2h_counts[p1] = h2h_counts.get(p1, 0) + 1

    availability = []
    seen_keys = set()

    for other_player in all_players:
        other_key = normalize_name(other_player)

        if other_key == player_key or other_key in seen_keys:
            continue

        seen_keys.add(other_key)
        played = h2h_counts.get(other_key, 0)
        remaining = max(MAX_MONTHLY_HEAD_TO_HEAD - played, 0)

        availability.append(
            {
                "name": other_player,
                "played": played,
                "remaining": remaining,
            }
        )

    return availability


# =========================================================
# GOOGLE-SHEETS ÜBERSCHRIFTEN
# =========================================================

def ensure_headers():
    ergebnis_values = ergebnis_sheet.get_all_values()

    if not ergebnis_values or len(ergebnis_values[0]) < 8:
        ergebnis_sheet.update(
            values=[ERGEBNIS_HEADER],
            range_name="A1:H1"
        )

    tabelle_sheet.update(
        values=[TABELLE_HEADER],
        range_name="A1:I1"
    )

    final_sheet.update(
        values=[TABELLE_HEADER],
        range_name="A1:I1"
    )


# =========================================================
# ERGEBNISSE LESEN (MIT CACHE)
# =========================================================

def get_match_rows(force_refresh=False):
    now_ts = time.monotonic()
    aktueller_monat = jetzt().strftime("%Y-%m")

    if (
        not force_refresh
        and _match_cache["rows"] is not None
        and _match_cache["month"] == aktueller_monat
        and (now_ts - _match_cache["timestamp"]) < CACHE_TTL_SECONDS
    ):
        return _match_cache["rows"]

    rows = ergebnis_sheet.get_all_values()

    if len(rows) <= 1:
        _match_cache["timestamp"] = now_ts
        _match_cache["month"] = aktueller_monat
        _match_cache["rows"] = []
        return []

    result = []

    for row_number, row in enumerate(rows[1:], start=2):
        if len(row) < 7:
            continue

        spieler_a = row[0].strip()
        spieler_b = row[1].strip()
        legs_a = row[2].strip()
        legs_b = row[3].strip()
        winner = row[6].strip()
        datum = row[7].strip() if len(row) >= 8 else ""

        if not spieler_a or not spieler_b:
            continue

        if datum and not datum.startswith(aktueller_monat):
            continue

        try:
            legs_a_int = int(legs_a)
            legs_b_int = int(legs_b)
        except ValueError:
            continue

        result.append(
            {
                "row": row_number,
                "spieler_a": spieler_a,
                "spieler_b": spieler_b,
                "legs_a": legs_a_int,
                "legs_b": legs_b_int,
                "winner": winner,
                "datum": datum,
            }
        )

    _match_cache["timestamp"] = now_ts
    _match_cache["month"] = aktueller_monat
    _match_cache["rows"] = result

    return result


# =========================================================
# TABELLE BERECHNEN
# =========================================================

def calculate_table(matches=None):
    if matches is None:
        matches = get_match_rows()

    stats = {}

    for match in matches:
        p1 = match["spieler_a"]
        p2 = match["spieler_b"]
        legs_a = match["legs_a"]
        legs_b = match["legs_b"]
        winner = match["winner"]

        for player in (p1, p2):
            key = normalize_name(player)
            if key not in stats:
                stats[key] = {
                    "name": player,
                    "spiele": 0,
                    "siege": 0,
                    "niederlagen": 0,
                    "legs_plus": 0,
                    "legs_minus": 0,
                }

        p1_key = normalize_name(p1)
        p2_key = normalize_name(p2)

        stats[p1_key]["spiele"] += 1
        stats[p2_key]["spiele"] += 1

        stats[p1_key]["legs_plus"] += legs_a
        stats[p1_key]["legs_minus"] += legs_b

        stats[p2_key]["legs_plus"] += legs_b
        stats[p2_key]["legs_minus"] += legs_a

        winner_key = normalize_name(winner)

        if winner_key == p1_key:
            stats[p1_key]["siege"] += 1
            stats[p2_key]["niederlagen"] += 1
        elif winner_key == p2_key:
            stats[p2_key]["siege"] += 1
            stats[p1_key]["niederlagen"] += 1

    table = []

    for data in stats.values():
        leg_dif = data["legs_plus"] - data["legs_minus"]
        punkte = data["siege"] * 3

        table.append(
            {
                "name": data["name"],
                "spiele": data["spiele"],
                "siege": data["siege"],
                "niederlagen": data["niederlagen"],
                "legs_plus": data["legs_plus"],
                "legs_minus": data["legs_minus"],
                "leg_dif": leg_dif,
                "punkte": punkte,
            }
        )

    table.sort(
        key=lambda x: (
            x["punkte"],
            x["leg_dif"],
            x["siege"],
        ),
        reverse=True,
    )

    return table


# =========================================================
# TABELLE IN GOOGLE SHEETS SCHREIBEN
# =========================================================

def write_table(matches=None):
    table = calculate_table(matches=matches)

    rows = [TABELLE_HEADER]

    for rang, player in enumerate(table, start=1):
        rows.append(
            [
                rang,
                player["name"],
                player["spiele"],
                player["siege"],
                player["niederlagen"],
                player["legs_plus"],
                player["legs_minus"],
                player["leg_dif"],
                player["punkte"],
            ]
        )

    tabelle_sheet.clear()
    tabelle_sheet.update(
        values=rows,
        range_name=f"A1:I{len(rows)}"
    )

    final_sheet.clear()
    final_sheet.update(
        values=rows,
        range_name=f"A1:I{len(rows)}"
    )

    return table


# =========================================================
# SCHRIFTART LADEN & CACHEN
# =========================================================

def load_table_fonts(font_size=16, title_font_size=18):
    if _font_cache["regular"] is not None and _font_cache["title"] is not None:
        return _font_cache["regular"], _font_cache["title"]

    font_file = "/tmp/mono.ttf"

    if not os.path.exists(font_file):
        try:
            urllib.request.urlretrieve(
                "https://github.com/google/fonts/raw/main/apache/roboto/static/RobotoMono-Regular.ttf",
                font_file
            )
        except Exception:
            font_file = None

    fallback_paths = [
        font_file,
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]

    for path in fallback_paths:
        if path and os.path.exists(path):
            try:
                reg = ImageFont.truetype(path, font_size)
                ttl = ImageFont.truetype(path, title_font_size)
                _font_cache["regular"] = reg
                _font_cache["title"] = ttl
                return reg, ttl
            except Exception:
                continue

    default_font = ImageFont.load_default()
    _font_cache["regular"] = default_font
    _font_cache["title"] = default_font
    return default_font, default_font


# =========================================================
# TABELLE ALS PNG ERSTELLEN
# =========================================================

def create_table_image(table):
    FONT_SIZE = 16
    TITLE_FONT_SIZE = 18

    PADDING = 16
    ROW_HEIGHT = 24

    BG_COLOR = (44, 47, 51)
    HEADER_COLOR = (255, 255, 255)
    ROW_COLOR = (220, 220, 220)
    ALT_ROW_COLOR = (180, 180, 180)
    SEP_COLOR = (100, 100, 100)
    TITLE_COLOR = (255, 255, 255)

    font, title_font = load_table_fonts(FONT_SIZE, TITLE_FONT_SIZE)

    columns = [
        "Rg",
        "Name",
        "Sp",
        "S",
        "N",
        "L+",
        "L-",
        "Dif",
        "Pkt",
    ]

    column_widths = [
        35,
        180,
        35,
        35,
        35,
        45,
        45,
        45,
        45,
    ]

    width = sum(column_widths) + PADDING * 2
    number_of_rows = len(table)

    height = (
        PADDING
        + 30
        + ROW_HEIGHT
        + 4
        + (number_of_rows * ROW_HEIGHT)
        + PADDING
    )

    image = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(image)

    y = PADDING

    datum = jetzt().strftime("%d.%m.%Y %H:%M")
    title = f"Aktuelle Tabelle  {datum} Uhr"

    draw.text((PADDING, y), title, font=title_font, fill=TITLE_COLOR)
    y += 30

    x = PADDING
    for column, column_width in zip(columns, column_widths):
        draw.text((x, y), column, font=font, fill=HEADER_COLOR)
        x += column_width

    y += ROW_HEIGHT

    draw.line([(PADDING, y), (width - PADDING, y)], fill=SEP_COLOR, width=1)
    y += 4

    for index, player in enumerate(table):
        text_color = ALT_ROW_COLOR if index % 2 == 0 else ROW_COLOR

        values = [
            str(index + 1),
            str(player["name"]),
            str(player["spiele"]),
            str(player["siege"]),
            str(player["niederlagen"]),
            str(player["legs_plus"]),
            str(player["legs_minus"]),
            str(player["leg_dif"]),
            str(player["punkte"]),
        ]

        x = PADDING
        for value, column_width in zip(values, column_widths):
            draw.text((x, y), value, font=font, fill=text_color)
            x += column_width

        y += ROW_HEIGHT

    output = io.BytesIO()
    image.save(output, format="PNG")
    output.seek(0)

    return output


# =========================================================
# TABELLENBILD SENDEN
# =========================================================

async def send_table_image(channel, table=None, clean_old_bot_messages=False):
    if clean_old_bot_messages:
        try:
            async for message in channel.history(limit=20):
                if message.author == bot.user:
                    await message.delete()
                    await asyncio.sleep(0.35)
        except Exception as e:
            print(f"⚠️ Fehler beim Löschen alter Tabellen: {e}", flush=True)

    if table is None:
        table = write_table()

    image_data = create_table_image(table)

    await channel.send(
        file=discord.File(
            image_data,
            filename="rangliste.png"
        )
    )


# =========================================================
# AUTOMATISCHE TABELLE IN #RANGLISTEN-TABELLE
# =========================================================

async def update_discord_table(table=None):
    channel = get_channel(TABLE_CHANNEL_NAME)

    if not channel:
        print(
            f"⚠️ Kanal #{TABLE_CHANNEL_NAME} nicht gefunden. "
            f"Verfügbare Kanäle: {[c.name for g in bot.guilds for c in g.text_channels]}",
            flush=True
        )
        return

    await send_table_image(
        channel,
        table=table,
        clean_old_bot_messages=True
    )


# =========================================================
# MONATSARCHIV
# =========================================================

def get_previous_year_month():
    now = jetzt()
    year = now.year
    month = now.month - 1

    if month == 0:
        month = 12
        year -= 1

    return year, month


def archive_current_month():
    year, month = get_previous_year_month()
    archive_name = f"Archiv_{year}_{month:02d}"

    existing_names = [ws.title for ws in spreadsheet.worksheets()]

    if archive_name in existing_names:
        return archive_name

    old_values = ergebnis_sheet.get_all_values()

    archive_sheet = spreadsheet.add_worksheet(
        title=archive_name,
        rows=max(len(old_values) + 5, 10),
        cols=8
    )

    if old_values:
        archive_sheet.update(
            values=old_values,
            range_name=f"A1:H{len(old_values)}"
        )

    return archive_name


def get_previous_month_name():
    year, month = get_previous_year_month()

    months = [
        "Januar",
        "Februar",
        "März",
        "April",
        "Mai",
        "Juni",
        "Juli",
        "August",
        "September",
        "Oktober",
        "November",
        "Dezember",
    ]

    return f"{months[month - 1]} {year}"


def get_previous_month_archive():
    year, month = get_previous_year_month()
    archive_name = f"Archiv_{year}_{month:02d}"

    try:
        return spreadsheet.worksheet(archive_name)
    except gspread.WorksheetNotFound:
        return None


def calculate_archive_table(archive_sheet):
    if not archive_sheet:
        return []

    rows = archive_sheet.get_all_values()
    stats = {}

    for row in rows[1:]:
        if len(row) < 7:
            continue

        p1 = row[0].strip()
        p2 = row[1].strip()

        if not p1 or not p2:
            continue

        try:
            legs_a = int(row[2])
            legs_b = int(row[3])
        except ValueError:
            continue

        winner = row[6].strip()

        for player in (p1, p2):
            key = normalize_name(player)
            if key not in stats:
                stats[key] = {
                    "name": player,
                    "spiele": 0,
                    "siege": 0,
                    "niederlagen": 0,
                    "legs_plus": 0,
                    "legs_minus": 0,
                }

        p1_key = normalize_name(p1)
        p2_key = normalize_name(p2)

        stats[p1_key]["spiele"] += 1
        stats[p2_key]["spiele"] += 1

        stats[p1_key]["legs_plus"] += legs_a
        stats[p1_key]["legs_minus"] += legs_b

        stats[p2_key]["legs_plus"] += legs_b
        stats[p2_key]["legs_minus"] += legs_a

        winner_key = normalize_name(winner)

        if winner_key == p1_key:
            stats[p1_key]["siege"] += 1
            stats[p2_key]["niederlagen"] += 1
        elif winner_key == p2_key:
            stats[p2_key]["siege"] += 1
            stats[p1_key]["niederlagen"] += 1

    table = []

    for data in stats.values():
        leg_dif = data["legs_plus"] - data["legs_minus"]
        punkte = data["siege"] * 3

        table.append(
            {
                "name": data["name"],
                "spiele": data["spiele"],
                "siege": data["siege"],
                "niederlagen": data["niederlagen"],
                "legs_plus": data["legs_plus"],
                "legs_minus": data["legs_minus"],
                "leg_dif": leg_dif,
                "punkte": punkte,
            }
        )

    table.sort(
        key=lambda x: (
            x["punkte"],
            x["leg_dif"],
            x["siege"],
        ),
        reverse=True,
    )

    return table


# =========================================================
# MONATSSIEGER POSTEN & MONATSRESET
# =========================================================

async def send_month_winner():
    archive_sheet = get_previous_month_archive()

    if not archive_sheet:
        print("⚠️ Kein Monatsarchiv gefunden.", flush=True)
        return

    table = calculate_archive_table(archive_sheet)
    if not table:
        return

    top3 = table[:3]
    month_name = get_previous_month_name()

    text = (
        f"🏆 **MONATSSIEGER – {month_name.upper()}**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
    )

    emojis = ["🥇", "🥈", "🥉"]

    for index, player in enumerate(top3):
        text += (
            f"{emojis[index]} **{player['name']}**\n"
            f"🎮 {player['spiele']} Spiele | "
            f"🏆 {player['siege']} Siege | "
            f"💀 {player['niederlagen']} Niederlagen\n"
            f"🎯 Legs +{player['legs_plus']} | "
            f"📉 Legs -{player['legs_minus']} | "
            f"📊 Diff {player['leg_dif']}\n"
            f"⭐ **{player['punkte']} Punkte**\n\n"
        )

    winner = top3[0]

    text += (
        f"👑 **Monatssieger: {winner['name']}!**\n"
        f"⭐ **{winner['punkte']} Punkte**\n"
        "🎯 Herzlichen Glückwunsch! 🔥"
    )

    channel = get_channel(INFO_CHANNEL_NAME)
    if channel:
        await channel.send(text)


async def monthly_reset():
    print("🔄 Monatsreset wird ausgeführt...", flush=True)

    archive_current_month()
    await send_month_winner()

    ergebnis_sheet.clear()
    ergebnis_sheet.update(
        values=[ERGEBNIS_HEADER],
        range_name="A1:H1"
    )

    tabelle_sheet.clear()
    tabelle_sheet.update(
        values=[TABELLE_HEADER],
        range_name="A1:I1"
    )

    final_sheet.clear()
    final_sheet.update(
        values=[TABELLE_HEADER],
        range_name="A1:I1"
    )

    invalidate_match_cache()
    await update_discord_table(table=[])

    print("✅ Monatsreset abgeschlossen.", flush=True)


# =========================================================
# ZEITPLAN
# =========================================================

last_reset_month = None
last_table_update_slot = None


@tasks.loop(seconds=30)
async def scheduler():
    global last_reset_month
    global last_table_update_slot

    now = jetzt()
    current_month = now.strftime("%Y-%m")

    if now.day == 1 and now.hour == 0 and now.minute == 0:
        if last_reset_month != current_month:
            await monthly_reset()
            last_reset_month = current_month
            return

    if now.hour in UPDATE_HOURS and now.minute == 0:
        update_slot = now.strftime("%Y-%m-%d-%H")
        if last_table_update_slot != update_slot:
            invalidate_match_cache()
            await update_discord_table()
            last_table_update_slot = update_slot


# =========================================================
# READY
# =========================================================

@bot.event
async def on_ready():
    print(f"🤖 Mad Dog online: {bot.user}", flush=True)

    ensure_headers()
    load_table_fonts()

    # Tabelle direkt beim Start in #ranglisten-tabelle posten
    invalidate_match_cache()
    await update_discord_table()

    if not scheduler.is_running():
        scheduler.start()

    print("✅ Ranglisten-System bereit.", flush=True)


# =========================================================
# MATCH-ERGEBNIS & BEFEHLE
# =========================================================

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    content = message.content.strip()
    command = content.lower()

    # =====================================================
    # ALLGEMEINER BEFEHL: !gegner
    # =====================================================

    if command == "!gegner":
        try:
            matches = get_match_rows()
            current_table = calculate_table(matches=matches)
            all_player_names = [p["name"] for p in current_table]

            if message.guild:
                for member in message.guild.members:
                    if not member.bot:
                        all_player_names.append(member.display_name)

            user_name = message.author.display_name
            opponents = get_available_opponents_for_player(
                user_name,
                all_player_names,
                matches=matches
            )

            if not opponents:
                await message.channel.send(
                    "⚠️ Es wurden noch keine anderen Spieler gefunden."
                )
                return

            lines = [
                f"🎯 **Mögliche Gegner für {message.author.mention} in diesem Monat:**",
                "━━━━━━━━━━━━━━━━━━━━\n",
            ]

            available_list = []
            blocked_list = []

            for opp in opponents:
                if opp["remaining"] > 0:
                    available_list.append(
                        f"✅ **{opp['name']}**: noch **{opp['remaining']}×** spielbar "
                        f"({opp['played']}/{MAX_MONTHLY_HEAD_TO_HEAD})"
                    )
                else:
                    blocked_list.append(
                        f"⛔ **{opp['name']}**: Limit erreicht "
                        f"({MAX_MONTHLY_HEAD_TO_HEAD}/{MAX_MONTHLY_HEAD_TO_HEAD})"
                    )

            if available_list:
                lines.append("**Offene Duelle:**")
                lines.extend(available_list)
                lines.append("")
            else:
                lines.append("❌ Du hast gegen alle registrierten Spieler das Limit erreicht!\n")

            if blocked_list:
                lines.append("**Bereits ausgespielt:**")
                lines.extend(blocked_list)

            chunk = ""
            for line in lines:
                if len(chunk) + len(line) + 1 > 1900:
                    await message.channel.send(chunk)
                    chunk = line + "\n"
                else:
                    chunk += line + "\n"

            if chunk.strip():
                await message.channel.send(chunk)

        except Exception as e:
            print(f"❌ Fehler bei !gegner: {e}", flush=True)
            await message.channel.send(f"⚠️ Fehler bei `!gegner`: `{e}`")
        return

    # =====================================================
    # MATCH-KANAL
    # =====================================================

    if message.channel.name == MATCH_CHANNEL_NAME:
        mention_matches = re.findall(r"<@!?(\d+)>", content)

        if len(mention_matches) != 2:
            await message.channel.send(
                "Ohne @ bin ich blind. Ich bin ein Bot, kein Hellseher 🔮\n"
                "⚠️ **Bitte Spieler mit @ markieren!**\n"
                "Beispiel: `@spieler vs @spieler 3:2`"
            )
            return

        player_a = bot.get_user(int(mention_matches[0]))
        player_b = bot.get_user(int(mention_matches[1]))

        if player_a is None and message.guild:
            player_a = message.guild.get_member(int(mention_matches[0]))

        if player_b is None and message.guild:
            player_b = message.guild.get_member(int(mention_matches[1]))

        if player_a is None or player_b is None:
            await message.channel.send(
                "⚠️ **Spieler konnte nicht gefunden werden.**"
            )
            return

        if player_a.id == player_b.id:
            await message.channel.send(
                "⚠️ **Ein Spieler kann nicht gegen sich selbst spielen.**"
            )
            return

        format_match = re.search(
            r"<@!?\d+>\s+vs\s+<@!?\d+>\s+(\d+)\s*[:\-]\s*(\d+)",
            content,
            re.IGNORECASE
        )

        if not format_match:
            await message.channel.send(
                "⚠️ **Bitte genau dieses Format verwenden:**\n"
                "`@spieler vs @spieler 3:2`"
            )
            return

        legs_a = int(format_match.group(1))
        legs_b = int(format_match.group(2))

        if legs_a == legs_b:
            await message.channel.send(
                "⚠️ **Ein Unentschieden ist bei der Rangliste nicht möglich.**"
            )
            return

        if legs_a > 20 or legs_b > 20:
            await message.channel.send(
                "⚠️ **Das Ergebnis ist ungültig.**"
            )
            return

        player_a_name = player_a.display_name
        player_b_name = player_b.display_name

        matches = get_match_rows()
        monthly_counts = get_monthly_player_counts(matches=matches)

        player_a_key = normalize_name(player_a_name)
        player_b_key = normalize_name(player_b_name)

        player_a_games = monthly_counts.get(player_a_key, 0)
        player_b_games = monthly_counts.get(player_b_key, 0)

        if player_a_games >= MAX_MONTHLY_GAMES:
            await message.channel.send(
                f"⛔ **{player_a.mention} hat bereits {MAX_MONTHLY_GAMES} Spiele "
                f"in diesem Monat absolviert.**\n"
                f"📅 Für diesen Monat sind keine weiteren Spiele möglich."
            )
            return

        if player_b_games >= MAX_MONTHLY_GAMES:
            await message.channel.send(
                f"⛔ **{player_b.mention} hat bereits {MAX_MONTHLY_GAMES} Spiele "
                f"in diesem Monat absolviert.**\n"
                f"📅 Für diesen Monat sind keine weiteren Spiele möglich."
            )
            return

        head_to_head_count = get_monthly_head_to_head_count(
            player_a_name,
            player_b_name,
            matches=matches
        )

        if head_to_head_count >= MAX_MONTHLY_HEAD_TO_HEAD:
            await message.channel.send(
                f"⛔ **{player_a.mention} und {player_b.mention} haben bereits "
                f"{MAX_MONTHLY_HEAD_TO_HEAD}× in diesem Monat gegeneinander gespielt.**\n\n"
                f"📅 Gegen denselben Spieler sind maximal "
                f"**{MAX_MONTHLY_HEAD_TO_HEAD} Spiele pro Monat** erlaubt."
            )
            return

        winner = player_a if legs_a > legs_b else player_b
        datum = jetzt().strftime("%Y-%m-%d %H:%M:%S")

        ergebnis_sheet.append_row(
            [
                player_a_name,
                player_b_name,
                legs_a,
                legs_b,
                player_b_name,
                player_a_name,
                winner.display_name,
                datum,
            ],
            value_input_option="USER_ENTERED"
        )

        invalidate_match_cache()
        updated_matches = get_match_rows(force_refresh=True)
        updated_table = write_table(matches=updated_matches)
        updated_counts = get_monthly_player_counts(matches=updated_matches)

        player_a_remaining = get_player_remaining_games(
            player_a_name,
            counts=updated_counts
        )
        player_b_remaining = get_player_remaining_games(
            player_b_name,
            counts=updated_counts
        )

        await message.channel.send(
            f"📊 **Match Update:**\n"
            f"{player_a.mention} vs {player_b.mention}\n\n"
            f"🏆 **Sieger: {winner.mention} ({legs_a}:{legs_b})**\n\n"
            f"📅 **Monatliches Limit:** {MAX_MONTHLY_GAMES} Spiele\n"
            f"{player_a.mention} **{player_a_remaining} Spiele übrig**\n"
            f"{player_b.mention} **{player_b_remaining} Spiele übrig**"
        )

        await update_discord_table(table=updated_table)
        return

    # =====================================================
    # ADMIN COMMANDS
    # =====================================================

    if command in ("!hilfe", "!tabelle", "!undo", "!resettest"):
        if message.channel.name != ADMIN_CHANNEL_NAME:
            return

        if not is_admin(message.author):
            return

        if command == "!resettest":
            print("🧪 TEST-MONATSRESET wird ausgeführt...", flush=True)

            table = calculate_table()

            if table:
                top3 = table[:3]
                text = (
                    "🧪 **TEST – MONATSSIEGER**\n"
                    "━━━━━━━━━━━━━━━━━━━━\n\n"
                )
                emojis = ["🥇", "🥈", "🥉"]

                for index, player in enumerate(top3):
                    text += (
                        f"{emojis[index]} **{player['name']}**\n"
                        f"🎮 {player['spiele']} Spiele | "
                        f"🏆 {player['siege']} Siege | "
                        f"💀 {player['niederlagen']} Niederlagen\n"
                        f"🎯 Legs +{player['legs_plus']} | "
                        f"📉 Legs -{player['legs_minus']} | "
                        f"📊 Diff {player['leg_dif']}\n"
                        f"⭐ **{player['punkte']} Punkte**\n\n"
                    )

                winner = top3[0]
                text += (
                    f"👑 **Monatssieger: {winner['name']}!**\n"
                    f"⭐ **{winner['punkte']} Punkte**\n"
                    "🎯 Herzlichen Glückwunsch! 🔥"
                )

                info_channel = get_channel(INFO_CHANNEL_NAME)
                if info_channel:
                    await info_channel.send(text)
            else:
                await message.channel.send(
                    "⚠️ Keine Ergebnisse im aktuellen Monat vorhanden."
                )

            await message.channel.send(
                "🧪 **Test-Monatsreset abgeschlossen.**\n"
                "✅ Die aktuelle Rangliste und Ergebnisse wurden **nicht verändert**."
            )
            return

        if command == "!hilfe":
            await message.channel.send(
                "🛠️ **Mad Dog – Admin Hilfe**\n\n"
                "`!tabelle` – aktuelle Rangliste in `#ranglisten-tabelle` aktualisieren\n"
                "`!undo` – letztes Ergebnis löschen\n"
                "`!resettest` – Monatsreset testen\n\n"
                f"📅 **Monatslimit:** {MAX_MONTHLY_GAMES} Spiele pro Spieler\n"
                f"⚔️ **Direktes Duell:** max. {MAX_MONTHLY_HEAD_TO_HEAD}× "
                f"pro Monat gegen denselben Spieler"
            )
            return

        if command == "!tabelle":
            invalidate_match_cache()
            await update_discord_table()
            await message.channel.send(
                f"✅ Tabelle wurde in **#{TABLE_CHANNEL_NAME}** aktualisiert."
            )
            return

        if command == "!undo":
            rows = ergebnis_sheet.get_all_values()

            if len(rows) <= 1:
                await message.channel.send(
                    "⚠️ **Es gibt kein Ergebnis zum Löschen.**"
                )
                return

            last_row = len(rows)
            deleted = rows[last_row - 1]

            if len(deleted) < 7:
                await message.channel.send(
                    "⚠️ **Das letzte Ergebnis konnte nicht gelesen werden.**"
                )
                return

            player_a = deleted[0]
            player_b = deleted[1]
            legs_a = deleted[2]
            legs_b = deleted[3]

            ergebnis_sheet.delete_rows(last_row)
            invalidate_match_cache()

            updated_matches = get_match_rows(force_refresh=True)
            updated_table = write_table(matches=updated_matches)
            updated_counts = get_monthly_player_counts(matches=updated_matches)

            player_a_remaining = get_player_remaining_games(
                player_a,
                counts=updated_counts
            )
            player_b_remaining = get_player_remaining_games(
                player_b,
                counts=updated_counts
            )

            await message.channel.send(
                f"🗑️ **Letztes Ergebnis gelöscht!**\n\n"
                f"**{player_a} {legs_a}:{legs_b} {player_b}**\n\n"
                f"📊 **Aktueller Monatsstand:**\n"
                f"**{player_a}:** {player_a_remaining} Spiele übrig\n"
                f"**{player_b}:** {player_b_remaining} Spiele übrig\n\n"
                f"✅ Die Rangliste wurde neu berechnet."
            )

            await update_discord_table(table=updated_table)
            return

    await bot.process_commands(message)


# =========================================================
# START
# =========================================================

print("🚀 MAD DOG RANGLISTE STARTET...", flush=True)
print(f"TOKEN VORHANDEN: {bool(TOKEN)}", flush=True)

bot.run(TOKEN)