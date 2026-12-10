import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
import discord
from discord import app_commands
from discord.ext import commands, tasks

try:
    from zoneinfo import ZoneInfo
    PRAGUE_TZ = ZoneInfo("Europe/Prague")
except Exception:
    PRAGUE_TZ = None

TOKEN_FILE = Path(__file__).with_name("token.txt")
TASKS_FILE = Path(__file__).with_name("tasks.json")

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
if not TOKEN and TOKEN_FILE.exists():
    TOKEN = TOKEN_FILE.read_text(encoding="utf-8").strip()
if not TOKEN:
    raise RuntimeError("Chybí DISCORD_TOKEN v proměnných prostředí i soubor token.txt.")

# Send reminders to DMs first, falling back to channel pings if a user has DMs disabled
SEND_DM_REMINDERS = True

# Advance reminder milestones ordered from earliest to latest
ADVANCE_REMINDERS = [
    ("14d", timedelta(days=14), "14 dní do deadlinu"),
    ("7d", timedelta(days=7), "7 dní do deadlinu"),
    ("3d", timedelta(days=3), "3 dny do deadlinu"),
    ("24h", timedelta(hours=24), "24 hodin do deadlinu"),
]

# Repeat interval after deadline
POST_DEADLINE_INTERVAL = timedelta(hours=24)
# Delete closed tasks (marked with 🏁) from tasks.json after 30 days
COMPLETED_RETENTION = timedelta(days=30)

STATUSES = {
    "✅": "Hotovo",
    "🛠️": "Pracuji na tom",
    "⏳": "Nestíhám deadline",
    "🏁": "Vše hotovo (ukončit úkol)",
}

PRIORITIES = {
    "nizka": {"label": "Nízká", "emoji": "▰▱▱"},
    "stredni": {"label": "Střední", "emoji": "▰▰▱"},
    "vysoka": {"label": "Vysoká", "emoji": "▰▰▰"},
}

intents = discord.Intents.default()
intents.members = True
intents.reactions = True

bot = commands.Bot(command_prefix="!", intents=intents)
active_tasks = {}


def get_now() -> datetime:
    """Returns current local time in Europe/Prague as naive datetime."""
    if PRAGUE_TZ is not None:
        return datetime.now(PRAGUE_TZ).replace(tzinfo=None)
    return datetime.now()


def parse_deadline_date(date_str: str) -> datetime:
    """Parses DD.MM.RRRR (optionally with spaces or trailing dot) and sets deadline to 23:59."""
    cleaned = re.sub(r"\s+", "", date_str).rstrip(".")
    parsed_date = datetime.strptime(cleaned, "%d.%m.%Y")
    return parsed_date.replace(hour=23, minute=59, second=0, microsecond=0)


def is_task_closed(data: dict) -> bool:
    """Returns True if anyone clicked the 🏁 (all done) reaction."""
    return len(data["statuses"].get("🏁", set())) > 0


def get_initial_sent_reminders(deadline: datetime, now: datetime) -> set[str]:
    """Marks reminder milestones whose window has already passed so they don't fire immediately."""
    remaining = deadline - now
    return {
        key
        for key, delta, _ in ADVANCE_REMINDERS
        if remaining <= delta
    }


def cleanup_old_tasks(now: Optional[datetime] = None) -> bool:
    """Removes tasks that have been closed (🏁) for more than COMPLETED_RETENTION."""
    if now is None:
        now = get_now()
    expired_ids = [
        msg_id
        for msg_id, data in active_tasks.items()
        if is_task_closed(data)
        and data.get("closed_at") is not None
        and (now - data["closed_at"]) >= COMPLETED_RETENTION
    ]
    for msg_id in expired_ids:
        del active_tasks[msg_id]
    if expired_ids:
        print(f"Automaticky smazáno starých ukončených úkolů: {len(expired_ids)}")
        return True
    return False


def save_tasks() -> None:
    """Saves all tasks to tasks.json so they survive bot restarts."""
    serialized = {}
    for msg_id, data in active_tasks.items():
        serialized[str(msg_id)] = {
            "guild_id": data["guild_id"],
            "channel_id": data["channel_id"],
            "role_ids": data["role_ids"],
            "description": data["description"],
            "priority": data.get("priority", "stredni"),
            "due_date_str": data["due_date_str"],
            "deadline": data["deadline"].isoformat(),
            "sent_reminders": sorted(data.get("sent_reminders", set())),
            "pinged_deadline": data["pinged_deadline"],
            "last_overdue_ping": (
                data["last_overdue_ping"].isoformat()
                if data["last_overdue_ping"] is not None
                else None
            ),
            "closed_at": (
                data["closed_at"].isoformat()
                if data.get("closed_at") is not None
                else None
            ),
            "statuses": {
                emoji: list(user_ids)
                for emoji, user_ids in data["statuses"].items()
            },
        }

    tmp_file = TASKS_FILE.with_suffix(".json.tmp")
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(serialized, f, ensure_ascii=False, indent=2)
    tmp_file.replace(TASKS_FILE)


def load_tasks() -> None:
    """Loads saved tasks from tasks.json on startup."""
    if not TASKS_FILE.exists():
        return
    try:
        with open(TASKS_FILE, "r", encoding="utf-8") as f:
            raw_data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"Chyba při načítání {TASKS_FILE}: {e}")
        return

    now = get_now()
    needs_save = False
    active_tasks.clear()
    for msg_id_str, item in raw_data.items():
        msg_id = int(msg_id_str)
        deadline = datetime.fromisoformat(item["deadline"])
        statuses = {
            emoji: set(item.get("statuses", {}).get(emoji, []))
            for emoji in STATUSES
        }

        if "sent_reminders" in item:
            sent_reminders = set(item["sent_reminders"])
        else:
            sent_reminders = get_initial_sent_reminders(deadline, now)
            if item.get("reminded_24h"):
                sent_reminders.add("24h")

        closed_at = (
            datetime.fromisoformat(item["closed_at"])
            if item.get("closed_at")
            else None
        )
        if len(statuses.get("🏁", set())) > 0 and closed_at is None:
            closed_at = now
            needs_save = True

        active_tasks[msg_id] = {
            "guild_id": item["guild_id"],
            "channel_id": item["channel_id"],
            "role_ids": item["role_ids"],
            "description": item["description"],
            "priority": item.get("priority", "stredni"),
            "due_date_str": item["due_date_str"],
            "deadline": deadline,
            "sent_reminders": sent_reminders,
            "pinged_deadline": item["pinged_deadline"],
            "last_overdue_ping": (
                datetime.fromisoformat(item["last_overdue_ping"])
                if item.get("last_overdue_ping")
                else None
            ),
            "closed_at": closed_at,
            "last_display_date": None,
            "statuses": statuses,
        }

    if cleanup_old_tasks(now) or needs_save:
        save_tasks()
    print(f"Načteno uložených úkolů: {len(active_tasks)}")


def format_czech_days(days: int) -> str:
    if days == 1:
        return "1 den"
    if 2 <= days <= 4:
        return f"{days} dny"
    return f"{days} dní"


def format_remaining_time(deadline: datetime, now: datetime) -> tuple[str, str]:
    day_diff = (deadline.date() - now.date()).days

    if now < deadline:
        if day_diff == 0:
            return "🟡", f"dnes do {deadline.strftime('%H:%M')}"
        time_str = f"zbývá {format_czech_days(day_diff)}"
        if day_diff > 3:
            return "🟢", time_str
        return "🟡", time_str

    overdue_days = abs(day_diff)
    if overdue_days == 0:
        return "🔴", f"po deadlinu (dnes v {deadline.strftime('%H:%M')})"
    return "🔴", f"po deadlinu o {format_czech_days(overdue_days)}"


def build_task_message(data: dict) -> str:
    now = get_now()
    priority_info = PRIORITIES.get(data.get("priority", "stredni"), PRIORITIES["stredni"])
    closed = is_task_closed(data)
    overdue = not closed and now >= data["deadline"]

    if closed:
        header = f"## 🏁 Úkol (UKONČENO): {data['description']}"
        deadline_line = f"⏰ **Do kdy:** {data['due_date_str']} (🏁 **Vše hotovo — úkol ukončen**)"
        footer = "*Úkol byl uzavřen kliknutím na 🏁. Bot už neposílá žádné připomínky.*"
    elif overdue:
        time_emoji, time_text = format_remaining_time(data["deadline"], now)
        header = f"# 🚨 PO DEADLINU: {data['description']}"
        deadline_line = f"⏰ **Do kdy:** {data['due_date_str']} ({time_emoji} **{time_text}**)"
        footer = "*✅ Splnil jsem svou část (vypne pingy mně) | 🏁 Vše komplet hotovo (uzavře celý úkol a vypne pingy všem).*"
    else:
        time_emoji, time_text = format_remaining_time(data["deadline"], now)
        header = f"## 📌 Úkol: {data['description']}"
        deadline_line = f"⏰ **Do kdy:** {data['due_date_str']} ({time_emoji} **{time_text}**)"
        footer = "*✅ Splnil jsem svou část (vypne pingy mně) | 🏁 Vše komplet hotovo (uzavře celý úkol a vypne pingy všem).*"

    role_mentions = " ".join(f"<@&{rid}>" for rid in data["role_ids"])
    status_lines = []
    for emoji, label in STATUSES.items():
        users = data["statuses"][emoji]
        user_list = ", ".join(f"<@{uid}>" for uid in users) if users else "—"
        status_lines.append(f"{emoji} **{label}:** {user_list}")

    status_block = "\n".join(status_lines)
    return (
        f"{header}\n"
        f"**Priorita:** {priority_info['emoji']} {priority_info['label']}\n"
        f"{deadline_line}\n"
        f"👥 **Týká se:** {role_mentions}\n\n"
        f"{status_block}\n\n"
        f"{footer}"
    )


def get_remaining_members(guild: discord.Guild, data: dict) -> list[discord.Member]:
    """Returns members of the task's roles who have not clicked ✅ yet."""
    target_users = {}
    for rid in data["role_ids"]:
        role = guild.get_role(rid)
        if role:
            for member in role.members:
                if not member.bot:
                    target_users[member.id] = member

    completed_ids = data["statuses"]["✅"]
    return [
        member
        for uid, member in target_users.items()
        if uid not in completed_ids
    ]


async def notify_remaining_members(
    channel: discord.abc.Messageable,
    guild_id: int,
    msg_id: int,
    members: list[discord.Member],
    message_text: str,
) -> None:
    """Sends a DM with a direct task link to remaining members; falls back to channel ping if DMs are closed."""
    if not members:
        return

    if not SEND_DM_REMINDERS:
        mentions = " ".join(m.mention for m in members)
        await channel.send(
            f"{message_text}\nZbývá dokončit (kliknout na ✅): {mentions}",
            allowed_mentions=discord.AllowedMentions(users=True),
        )
        return

    task_url = f"https://discord.com/channels/{guild_id}/{channel.id}/{msg_id}"
    failed_dm_members = []

    for member in members:
        try:
            await member.send(
                f"{message_text}\n"
                f"👉 **Odkaz na úkol (pro odkliknutí ✅):** {task_url}"
            )
        except (discord.Forbidden, discord.HTTPException):
            failed_dm_members.append(member)

    if failed_dm_members:
        mentions = " ".join(m.mention for m in failed_dm_members)
        await channel.send(
            f"{message_text}\n"
            f"Zbývá dokončit (kliknout na ✅): {mentions}",
            allowed_mentions=discord.AllowedMentions(users=True),
        )


@bot.event
async def on_ready():
    await bot.tree.sync()
    if not check_deadlines.is_running():
        check_deadlines.start()
    print(f"Přihlášen jako {bot.user}")


@bot.tree.command(
    name="ukol",
    description="Zadá úkol se stavovými reakcemi, prioritou a časovanými připomínkami",
)
@app_commands.describe(
    zadani="Text úkolu (např. 1. kolo korektur témátka 33.2)",
    do_kdy="Datum deadlinu ve formátu DD.MM.RRRR (např. 15.12.2026; čas je vždy 23:59)",
    role="Označte jednu nebo více rolí pomocí @ (např. @Odborný korektor @Jazykový korektor)",
    priorita="Priorita úkolu",
)
@app_commands.choices(
    priorita=[
        app_commands.Choice(name="▰▱▱ Nízká", value="nizka"),
        app_commands.Choice(name="▰▰▱ Střední", value="stredni"),
        app_commands.Choice(name="▰▰▰ Vysoká", value="vysoka"),
    ]
)
async def create_task(
    interaction: discord.Interaction,
    zadani: str,
    do_kdy: str,
    role: str,
    priorita: str = "stredni",
):
    try:
        deadline = parse_deadline_date(do_kdy)
    except ValueError:
        await interaction.response.send_message(
            "Špatný formát data. Použijte `DD.MM.RRRR`, např. `15.12.2026`.",
            ephemeral=True,
        )
        return

    now = get_now()
    if deadline < now:
        await interaction.response.send_message(
            "Neplatné datum, nelze zadávat úkol do minulosti.",
            ephemeral=True,
        )
        return

    raw_role_ids = [int(rid) for rid in re.findall(r"<@&(\d+)>", role)]
    role_ids = [
        rid
        for rid in dict.fromkeys(raw_role_ids)
        if interaction.guild and interaction.guild.get_role(rid) is not None
    ]

    if not role_ids:
        await interaction.response.send_message(
            "Nebyla nalezena žádná platná role. Označte role pomocí `@NázevRole` (vyberte je z nabídky).",
            ephemeral=True,
        )
        return

    normalized_due = deadline.strftime("%d.%m.%Y")
    data = {
        "guild_id": interaction.guild_id,
        "channel_id": interaction.channel_id,
        "role_ids": role_ids,
        "description": zadani,
        "priority": priorita,
        "due_date_str": normalized_due,
        "deadline": deadline,
        "sent_reminders": get_initial_sent_reminders(deadline, now),
        "pinged_deadline": False,
        "last_overdue_ping": None,
        "closed_at": None,
        "last_display_date": now.date().isoformat(),
        "statuses": {emoji: set() for emoji in STATUSES},
    }

    await interaction.response.send_message(
        build_task_message(data),
        allowed_mentions=discord.AllowedMentions(roles=True, users=False),
    )
    message = await interaction.original_response()
    active_tasks[message.id] = data
    save_tasks()

    for emoji in STATUSES:
        await message.add_reaction(emoji)


async def active_task_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    choices = []
    for msg_id, data in active_tasks.items():
        if data["guild_id"] != interaction.guild_id or is_task_closed(data):
            continue
        label = f"{data['description']} ({data['due_date_str']})"
        if current.lower() in label.lower():
            choices.append(app_commands.Choice(name=label[:100], value=str(msg_id)))
    return choices[:25]


async def all_task_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    choices = []
    for msg_id, data in active_tasks.items():
        if data["guild_id"] != interaction.guild_id:
            continue
        closed_tag = " [UKONČENO]" if is_task_closed(data) else ""
        label = f"{data['description']} ({data['due_date_str']}){closed_tag}"
        if current.lower() in label.lower():
            choices.append(app_commands.Choice(name=label[:100], value=str(msg_id)))
    return choices[:25]


@bot.tree.command(
    name="upravit_ukol",
    description="Upraví zadání, datum deadlinu, role nebo prioritu existujícího úkolu",
)
@app_commands.describe(
    ukol="Vyberte aktivní úkol ze seznamu (nebo vložte ID / odkaz na zprávu)",
    zadani="Nový text úkolu (nechte prázdné, pokud nechcete měnit)",
    do_kdy="Nové datum deadlinu ve formátu DD.MM.RRRR (čas je vždy 23:59; nechte prázdné, pokud nechcete měnit)",
    role="Nové role pomocí @ (nahradí původní role; nechte prázdné, pokud nechcete měnit)",
    priorita="Nová priorita úkolu (nechte prázdné, pokud nechcete měnit)",
)
@app_commands.choices(
    priorita=[
        app_commands.Choice(name="▰▱▱ Nízká", value="nizka"),
        app_commands.Choice(name="▰▰▱ Střední", value="stredni"),
        app_commands.Choice(name="▰▰▰ Vysoká", value="vysoka"),
    ]
)
@app_commands.autocomplete(ukol=active_task_autocomplete)
async def edit_task(
    interaction: discord.Interaction,
    ukol: str,
    zadani: Optional[str] = None,
    do_kdy: Optional[str] = None,
    role: Optional[str] = None,
    priorita: Optional[str] = None,
):
    if zadani is None and do_kdy is None and role is None and priorita is None:
        await interaction.response.send_message(
            "Nevyplnil jste žádnou změnu. Zadejte alespoň jeden parametr k úpravě (`zadani`, `do_kdy`, `role` nebo `priorita`).",
            ephemeral=True,
        )
        return

    match = re.search(r"(\d{17,20})$", ukol.strip())
    if not match:
        await interaction.response.send_message(
            "Neplatný úkol. Vyberte prosím aktivní úkol z nabídky.",
            ephemeral=True,
        )
        return

    msg_id = int(match.group(1))
    data = active_tasks.get(msg_id)
    if not data or data["guild_id"] != interaction.guild_id:
        await interaction.response.send_message(
            "Tento úkol nebyl nalezen mezi aktivními úkoly.",
            ephemeral=True,
        )
        return

    now = get_now()
    new_deadline = None
    if do_kdy is not None:
        try:
            new_deadline = parse_deadline_date(do_kdy)
        except ValueError:
            await interaction.response.send_message(
                "Špatný formát data. Použijte `DD.MM.RRRR`, např. `15.12.2026`.",
                ephemeral=True,
            )
            return
        if new_deadline < now:
            await interaction.response.send_message(
                "Neplatné datum, nelze nastavit deadline do minulosti.",
                ephemeral=True,
            )
            return

    new_role_ids = None
    if role is not None:
        raw_role_ids = [int(rid) for rid in re.findall(r"<@&(\d+)>", role)]
        new_role_ids = [
            rid
            for rid in dict.fromkeys(raw_role_ids)
            if interaction.guild and interaction.guild.get_role(rid) is not None
        ]
        if not new_role_ids:
            await interaction.response.send_message(
                "Nebyla nalezena žádná platná role. Označte role pomocí `@NázevRole` (vyberte je z nabídky).",
                ephemeral=True,
            )
            return

    changes = []

    if zadani is not None and zadani != data["description"]:
        old_desc = data["description"]
        data["description"] = zadani
        changes.append(f"• **Zadání:** ~~{old_desc}~~ → **{zadani}**")

    if new_deadline is not None:
        old_due = data["due_date_str"]
        normalized_due = new_deadline.strftime("%d.%m.%Y")
        data["deadline"] = new_deadline
        data["due_date_str"] = normalized_due
        data["sent_reminders"] = get_initial_sent_reminders(new_deadline, now)
        data["pinged_deadline"] = False
        data["last_overdue_ping"] = None
        changes.append(f"• **Termín:** ~~{old_due}~~ → **{normalized_due}** (23:59)")

    if new_role_ids is not None:
        data["role_ids"] = new_role_ids
        role_mentions = " ".join(f"<@&{rid}>" for rid in new_role_ids)
        changes.append(f"• **Role:** {role_mentions}")

    if priorita is not None and priorita != data.get("priority"):
        old_p = PRIORITIES.get(data.get("priority", "stredni"), PRIORITIES["stredni"])
        new_p = PRIORITIES[priorita]
        data["priority"] = priorita
        changes.append(
            f"• **Priorita:** {old_p['emoji']} {old_p['label']} → {new_p['emoji']} **{new_p['label']}**"
        )

    if not changes:
        await interaction.response.send_message(
            "Zadané hodnoty jsou shodné se stávajícím zadáním úkolu.",
            ephemeral=True,
        )
        return

    data["last_display_date"] = now.date().isoformat()
    save_tasks()
    await update_message(data["channel_id"], msg_id)

    changes_text = "\n".join(changes)
    await interaction.response.send_message(
        f"✏️ **Úkol upraven:** {data['description']}\n{changes_text}",
        allowed_mentions=discord.AllowedMentions(roles=new_role_ids is not None, users=False),
    )


@bot.tree.command(
    name="smazat_ukol",
    description="Smaže existující úkol ze seznamu i z kanálu",
)
@app_commands.describe(
    ukol="Vyberte úkol ze seznamu (nebo vložte ID / odkaz na zprávu)",
)
@app_commands.autocomplete(ukol=all_task_autocomplete)
async def delete_task(
    interaction: discord.Interaction,
    ukol: str,
):
    match = re.search(r"(\d{17,20})$", ukol.strip())
    if not match:
        await interaction.response.send_message(
            "Neplatný úkol. Vyberte prosím úkol z nabídky.",
            ephemeral=True,
        )
        return

    msg_id = int(match.group(1))
    data = active_tasks.get(msg_id)
    if not data or data["guild_id"] != interaction.guild_id:
        await interaction.response.send_message(
            "Tento úkol nebyl nalezen.",
            ephemeral=True,
        )
        return

    del active_tasks[msg_id]
    save_tasks()

    try:
        channel = bot.get_channel(data["channel_id"]) or await bot.fetch_channel(data["channel_id"])
        msg = await channel.fetch_message(msg_id)
        await msg.delete()
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass

    await interaction.response.send_message(
        f"🗑️ **Úkol byl smazán:** {data['description']}",
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def update_message(channel_id: int, message_id: int):
    data = active_tasks.get(message_id)
    if not data:
        return
    channel = bot.get_channel(channel_id)
    if not channel:
        return
    try:
        msg = await channel.fetch_message(message_id)
        await msg.edit(
            content=build_task_message(data),
            allowed_mentions=discord.AllowedMentions(roles=True, users=False),
        )
        now = get_now()
        if is_task_closed(data) or now < data["deadline"]:
            try:
                await msg.remove_reaction("🚨", bot.user)
            except discord.HTTPException:
                pass
    except discord.HTTPException:
        pass


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    if payload.user_id == bot.user.id or payload.message_id not in active_tasks:
        return
    emoji = str(payload.emoji)
    if emoji not in STATUSES:
        return

    data = active_tasks[payload.message_id]
    was_closed = is_task_closed(data)
    data["statuses"][emoji].add(payload.user_id)

    if emoji == "✅":
        for other_emoji in ("🛠️", "⏳"):
            data["statuses"][other_emoji].discard(payload.user_id)
    elif emoji == "🏁" and data.get("closed_at") is None:
        data["closed_at"] = get_now()

    save_tasks()
    await update_message(payload.channel_id, payload.message_id)

    if emoji == "🏁" and not was_closed:
        channel = bot.get_channel(payload.channel_id)
        if channel:
            await channel.send(
                f"🏁 **Úkol uzavřel/a <@{payload.user_id}>:** {data['description']} — pingy jsou vypnuty pro všechny.",
                allowed_mentions=discord.AllowedMentions.none(),
            )


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    if payload.user_id == bot.user.id or payload.message_id not in active_tasks:
        return
    emoji = str(payload.emoji)
    if emoji not in STATUSES:
        return

    data = active_tasks[payload.message_id]
    data["statuses"][emoji].discard(payload.user_id)
    if not is_task_closed(data):
        data["closed_at"] = None

    save_tasks()
    await update_message(payload.channel_id, payload.message_id)


@tasks.loop(seconds=30)
async def check_deadlines():
    now = get_now()
    if cleanup_old_tasks(now):
        save_tasks()

    today_str = now.date().isoformat()

    for msg_id, data in list(active_tasks.items()):
        if is_task_closed(data):
            continue

        guild = bot.get_guild(data["guild_id"])
        channel = bot.get_channel(data["channel_id"])
        if not guild or not channel:
            continue

        if data.get("last_display_date") != today_str:
            data["last_display_date"] = today_str
            await update_message(data["channel_id"], msg_id)

        remaining_members = get_remaining_members(guild, data)
        remaining_time = data["deadline"] - now

        # 1. Advance reminders (14d, 7d, 3d, 24h before deadline)
        due_reminders = [
            (key, label)
            for key, delta, label in ADVANCE_REMINDERS
            if key not in data["sent_reminders"] and timedelta(0) < remaining_time <= delta
        ]
        if due_reminders:
            for key, _ in due_reminders:
                data["sent_reminders"].add(key)
            save_tasks()
            if remaining_members:
                _, latest_label = due_reminders[-1]
                await notify_remaining_members(
                    channel,
                    data["guild_id"],
                    msg_id,
                    remaining_members,
                    f"⏳ **Připomínka ({latest_label}):** {data['description']} (termín: {data['due_date_str']} do 23:59)",
                )

        # 2. Reminder right at the deadline + switch message to 🚨 overdue mode
        elif not data["pinged_deadline"] and now >= data["deadline"]:
            data["pinged_deadline"] = True
            data["last_overdue_ping"] = now
            data["last_display_date"] = today_str
            save_tasks()
            await update_message(data["channel_id"], msg_id)
            try:
                msg = await channel.fetch_message(msg_id)
                await msg.add_reaction("🚨")
            except discord.HTTPException:
                pass

            if remaining_members:
                await notify_remaining_members(
                    channel,
                    data["guild_id"],
                    msg_id,
                    remaining_members,
                    f"⏰ **Vypršel deadline úkolu:** {data['description']} ({data['due_date_str']} 23:59)",
                )
            else:
                await channel.send(
                    f"🎉 **Deadline úkolu vypršel a všichni mají hotovo:** {data['description']}"
                )

        # 3. Repeated reminder after deadline until everyone clicks ✅ or anyone clicks 🏁
        elif (
            data["pinged_deadline"]
            and remaining_members
            and data["last_overdue_ping"] is not None
            and (now - data["last_overdue_ping"]) >= POST_DEADLINE_INTERVAL
        ):
            data["last_overdue_ping"] = now
            save_tasks()
            await notify_remaining_members(
                channel,
                data["guild_id"],
                msg_id,
                remaining_members,
                f"🚨 **Úkol je po deadlinu ({data['due_date_str']}):** {data['description']}",
            )


load_tasks()
bot.run(TOKEN)