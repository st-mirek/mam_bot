import asyncio
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

PRAGUE_TZ = ZoneInfo("Europe/Prague")
TASKS_FILE = Path(__file__).with_name("tasks.json")
TOKEN_FILE = Path(__file__).with_name("token.txt")

# Načtení tokenu z proměnné prostředí (hosting) nebo ze souboru token.txt (lokálně)
TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
if not TOKEN and TOKEN_FILE.exists():
    TOKEN = TOKEN_FILE.read_text(encoding="utf-8").strip()
if not TOKEN:
    raise RuntimeError("Chybí DISCORD_TOKEN v proměnných prostředí i soubor token.txt.")

# Hodina ranního rozesílání DM připomínek (8 = 8:00 ráno; lze změnit např. na 9)
REMINDER_HOUR = 8

# Minimální rozestup mezi dvěma ručními urgencemi téhož úkolu (max. 1× denně)
MANUAL_REMIND_COOLDOWN = timedelta(hours=24)

# Bezpečný limit délky karty úkolu (Discord API má strop 2 000 znaků)
MAX_TASK_CARD_LENGTH = 1950

ADVANCE_REMINDERS = [
    ("14d", 14, "14 dní do deadlinu"),
    ("7d", 7, "7 dní do deadlinu"),
    ("3d", 3, "3 dny do deadlinu"),
    ("24h", 1, "1 den do deadlinu"),
]
COMPLETED_RETENTION = timedelta(days=30)

STATUSES = {
    "✅": "Hotovo",
    "🛠️": "Pracuji na tom",
    "⏳": "Nestíhám deadline",
}

PRIORITIES = {
    "nizka": {"label": "Nízká", "emoji": "`▰▱▱`"},
    "stredni": {"label": "Střední", "emoji": "`▰▰▱`"},
    "vysoka": {"label": "Vysoká", "emoji": "`▰▰▰`"},
}

# {message_id: dict}
active_tasks: dict[int, dict] = {}


def now_prague() -> datetime:
    return datetime.now(PRAGUE_TZ)


def is_morning_window(now: datetime) -> bool:
    return REMINDER_HOUR <= now.hour < 21


def get_milestone_trigger(deadline: datetime, days_before: int) -> datetime:
    target_date = deadline.date() - timedelta(days=days_before)
    return datetime(
        target_date.year,
        target_date.month,
        target_date.day,
        REMINDER_HOUR,
        0,
        0,
        tzinfo=PRAGUE_TZ,
    )


def parse_deadline(date_str: str) -> datetime:
    cleaned = date_str.strip()
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            if fmt == "%d.%m.%Y":
                dt = dt.replace(hour=23, minute=59)
            return dt.replace(tzinfo=PRAGUE_TZ)
        except ValueError:
            continue
    raise ValueError("Neplatný formát data.")


def format_deadline_str(deadline: datetime, raw_input: str) -> str:
    if ":" in raw_input:
        return deadline.strftime("%d.%m.%Y %H:%M")
    return deadline.strftime("%d.%m.%Y")


def parse_mentions(
    guild: Optional[discord.Guild], text: str
) -> tuple[list[int], list[int]]:
    if not guild:
        return [], []

    raw_role_ids = [int(rid) for rid in re.findall(r"<@&(\d+)>", text)]
    role_ids = [
        rid
        for rid in dict.fromkeys(raw_role_ids)
        if guild.get_role(rid) is not None
    ]

    raw_user_ids = [int(uid) for uid in re.findall(r"<@!?(\d+)>", text)]
    user_ids = []
    for uid in dict.fromkeys(raw_user_ids):
        member = guild.get_member(uid)
        if member is not None and not member.bot:
            user_ids.append(uid)

    return role_ids, user_ids


def get_first_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return text.strip()


def extract_title_and_links(text: str) -> tuple[str, list[str]]:
    links: list[str] = []

    def _replace_md_link(match: re.Match) -> str:
        label, url = match.group(1).strip(), match.group(2).strip()
        links.append(f"[{label}]({url})")
        return label

    cleaned = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", _replace_md_link, text)

    def _replace_raw_url(match: re.Match) -> str:
        raw = match.group(0).rstrip(".,;:!?)")
        full_url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
        links.append(full_url)
        return ""

    cleaned = re.sub(r"(https?://[^\s<>]+|www\.[^\s<>]+)", _replace_raw_url, cleaned)

    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—:|")
    cleaned = cleaned.replace("[", "(").replace("]", ")")

    if not cleaned:
        cleaned = "Otevřít úkol"

    unique_links = list(dict.fromkeys(links))
    return cleaned, unique_links


def is_task_closed(data: dict) -> bool:
    return len(data.get("statuses", {}).get("🏁", set())) > 0


def get_initial_sent_reminders(deadline: datetime, now: datetime) -> set[str]:
    return {
        key
        for key, days_before, _ in ADVANCE_REMINDERS
        if now >= get_milestone_trigger(deadline, days_before)
    }


# --- Ukládání a načítání JSON ---

def cleanup_old_tasks(now: datetime) -> bool:
    to_delete = []
    for msg_id, data in active_tasks.items():
        closed_at = data.get("closed_at")
        if is_task_closed(data) and closed_at and (now - closed_at) >= COMPLETED_RETENTION:
            to_delete.append(msg_id)
    for msg_id in to_delete:
        del active_tasks[msg_id]
    return len(to_delete) > 0


def save_tasks() -> None:
    serialized = {}
    for msg_id, data in active_tasks.items():
        serialized[str(msg_id)] = {
            "guild_id": data["guild_id"],
            "channel_id": data["channel_id"],
            "creator_id": data.get("creator_id"),
            "role_ids": data.get("role_ids", []),
            "user_ids": data.get("user_ids", []),
            "description": data["description"],
            "priority": data.get("priority", "stredni"),
            "due_date_str": data["due_date_str"],
            "deadline": data["deadline"].isoformat(),
            "sent_reminders": list(data.get("sent_reminders", set())),
            "overdue_card_updated": data.get("overdue_card_updated", False),
            "pinged_deadline": data.get("pinged_deadline", False),
            "last_overdue_ping": (
                data["last_overdue_ping"].isoformat()
                if data.get("last_overdue_ping")
                else None
            ),
            "last_manual_ping": (
                data["last_manual_ping"].isoformat()
                if data.get("last_manual_ping")
                else None
            ),
            "closed_at": (
                data["closed_at"].isoformat() if data.get("closed_at") else None
            ),
            "last_display_date": data.get("last_display_date"),
            "statuses": {
                k: list(v) for k, v in data.get("statuses", {}).items()
            },
        }
    tmp_file = TASKS_FILE.with_suffix(".json.tmp")
    tmp_file.write_text(
        json.dumps(serialized, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp_file.replace(TASKS_FILE)


def load_tasks() -> None:
    if not TASKS_FILE.exists():
        return
    raw = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    now = now_prague()
    changed = False

    for msg_id_str, item in raw.items():
        deadline = datetime.fromisoformat(item["deadline"])
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=PRAGUE_TZ)

        last_overdue = None
        if item.get("last_overdue_ping"):
            last_overdue = datetime.fromisoformat(item["last_overdue_ping"])
            if last_overdue.tzinfo is None:
                last_overdue = last_overdue.replace(tzinfo=PRAGUE_TZ)

        last_manual = None
        if item.get("last_manual_ping"):
            last_manual = datetime.fromisoformat(item["last_manual_ping"])
            if last_manual.tzinfo is None:
                last_manual = last_manual.replace(tzinfo=PRAGUE_TZ)

        closed_at = None
        if item.get("closed_at"):
            closed_at = datetime.fromisoformat(item["closed_at"])
            if closed_at.tzinfo is None:
                closed_at = closed_at.replace(tzinfo=PRAGUE_TZ)

        raw_statuses = item.get("statuses", {})
        statuses = {
            emoji: set(raw_statuses.get(emoji, []))
            for emoji in ("✅", "🛠️", "⏳", "🏁")
        }

        if len(statuses["🏁"]) > 0 and closed_at is None:
            closed_at = now
            changed = True

        pinged_deadline = item.get("pinged_deadline", False)
        active_tasks[int(msg_id_str)] = {
            "guild_id": item["guild_id"],
            "channel_id": item["channel_id"],
            "creator_id": item.get("creator_id") or item.get("author_id"),
            "role_ids": item.get("role_ids", []),
            "user_ids": item.get("user_ids", []),
            "description": item["description"],
            "priority": item.get("priority", "stredni"),
            "due_date_str": item["due_date_str"],
            "deadline": deadline,
            "sent_reminders": set(item.get("sent_reminders", [])),
            "overdue_card_updated": item.get("overdue_card_updated", pinged_deadline),
            "pinged_deadline": pinged_deadline,
            "last_overdue_ping": last_overdue,
            "last_manual_ping": last_manual,
            "closed_at": closed_at,
            "last_display_date": item.get("last_display_date", now.strftime("%Y-%m-%d")),
            "statuses": statuses,
        }

    if cleanup_old_tasks(now) or changed:
        save_tasks()


# --- Formátování zprávy a pojistka délky ---

def format_remaining_time(deadline: datetime, now: datetime) -> tuple[str, str]:
    diff_seconds = (deadline - now).total_seconds()
    if diff_seconds > 0:
        days_left = (deadline.date() - now.date()).days
        if days_left == 0:
            time_str = f"dnes do {deadline.strftime('%H:%M')}"
        elif days_left == 1:
            time_str = "zbývá 1 den"
        elif 2 <= days_left <= 4:
            time_str = f"zbývají {days_left} dny"
        else:
            time_str = f"zbývá {days_left} dní"

        emoji = "🟢" if diff_seconds > 86400 else "🟡"
        return emoji, time_str

    overdue_days = max(1, (now.date() - deadline.date()).days)
    if overdue_days == 1:
        overdue_str = "po deadlinu o 1 den"
    elif 2 <= overdue_days <= 4:
        overdue_str = f"po deadlinu o {overdue_days} dny"
    else:
        overdue_str = f"po deadlinu o {overdue_days} dní"
    return "🔴", overdue_str


def format_more_people_suffix(hidden_count: int) -> str:
    if hidden_count == 1:
        return "… a další 1 člověk"
    if 2 <= hidden_count <= 4:
        return f"… a další {hidden_count} lidé"
    return f"… a dalších {hidden_count} lidí"


def format_user_mentions_list(user_ids: list[int], limit: Optional[int] = None) -> str:
    if not user_ids:
        return "—"
    if limit is None or limit >= len(user_ids):
        return ", ".join(f"<@{uid}>" for uid in user_ids)
    if limit <= 0:
        return f"celkem {len(user_ids)} lidí"
    shown = ", ".join(f"<@{uid}>" for uid in user_ids[:limit])
    hidden = len(user_ids) - limit
    return f"{shown} {format_more_people_suffix(hidden)}"


def format_target_mentions_list(
    role_ids: list[int], user_ids: list[int], limit: Optional[int] = None
) -> str:
    all_mentions = [f"<@&{rid}>" for rid in role_ids] + [
        f"<@{uid}>" for uid in user_ids
    ]
    if not all_mentions:
        return "—"
    if limit is None or limit >= len(all_mentions):
        return " ".join(all_mentions)
    if limit <= 0:
        return f"celkem {len(all_mentions)} rolí/lidí"
    shown = " ".join(all_mentions[:limit])
    hidden = len(all_mentions) - limit
    return f"{shown} ({format_more_people_suffix(hidden)})"


def build_task_message(data: dict) -> str:
    now = now_prague()
    closed = is_task_closed(data)
    overdue = not closed and now >= data["deadline"]

    priority_info = PRIORITIES.get(
        data.get("priority", "stredni"), PRIORITIES["stredni"]
    )
    time_emoji, time_text = format_remaining_time(data["deadline"], now)

    role_ids = data.get("role_ids", [])
    user_ids = data.get("user_ids", [])
    total_targets = len(role_ids) + len(user_ids)

    sorted_statuses = {
        emoji: sorted(data["statuses"].get(emoji, set()))
        for emoji in STATUSES
    }
    status_limits: dict[str, int] = {
        emoji: len(uids) for emoji, uids in sorted_statuses.items()
    }
    target_limit: int = total_targets
    desc_text: str = data["description"]

    def _render() -> str:
        if closed:
            header = f"## 🏁 UKONČENO: {desc_text}"
            deadline_line = f"⏰ **Termín:** {data['due_date_str']} (✅ **uzavřeno**)"
        elif overdue:
            header = f"# 🚨 PO DEADLINU: {desc_text}"
            deadline_line = (
                f"⏰ **Do kdy:** {data['due_date_str']} ({time_emoji} **{time_text}**)"
            )
        else:
            header = f"## 📌 Úkol: {desc_text}"
            deadline_line = (
                f"⏰ **Do kdy:** {data['due_date_str']} ({time_emoji} **{time_text}**)"
            )

        target_mentions = format_target_mentions_list(role_ids, user_ids, target_limit)

        status_lines = []
        for emoji, label in STATUSES.items():
            user_list = format_user_mentions_list(
                sorted_statuses[emoji], status_limits[emoji]
            )
            status_lines.append(f"{emoji} **{label}:** {user_list}")

        status_block = "\n".join(status_lines)
        return (
            f"{header}\n"
            f"**Priorita:** {priority_info['emoji']} {priority_info['label']}\n"
            f"{deadline_line}\n"
            f"👥 **Týká se:** {target_mentions}\n\n"
            f"{status_block}\n\n"
            f"*Stav přepínejte tlačítky níže (`✅ Hotovo` vypne vaše pingy; `🏁 Ukončit` uzavře úkol pro všechny).*"
        )

    message = _render()
    if len(message) <= MAX_TASK_CARD_LENGTH:
        return message

    # 1. Zkracovat nejdelší seznamy jmen ve stavech (ponechat alespoň 3 jména, je-li místo)
    while len(message) > MAX_TASK_CARD_LENGTH:
        longest_emoji = max(status_limits, key=lambda k: status_limits[k])
        if status_limits[longest_emoji] <= 3:
            break
        status_limits[longest_emoji] -= 1
        message = _render()

    # 2. Pokud je zpráva stále dlouhá, zkrátit i výpis v řádku „Týká se:“
    while len(message) > MAX_TASK_CARD_LENGTH and target_limit > 3:
        target_limit -= 1
        message = _render()

    # 3. Další zkrácení seznamů jmen až na souhrnný počet, pokud je extrémně dlouhé zadání
    while len(message) > MAX_TASK_CARD_LENGTH:
        longest_emoji = max(status_limits, key=lambda k: status_limits[k])
        if status_limits[longest_emoji] <= 0:
            break
        status_limits[longest_emoji] -= 1
        message = _render()

    while len(message) > MAX_TASK_CARD_LENGTH and target_limit > 1:
        target_limit -= 1
        message = _render()

    # 4. Nouzová pojistka, pokud samotný text zadání přesahuje limit Discordu (2 000 znaků)
    if len(message) > MAX_TASK_CARD_LENGTH:
        overflow = len(message) - MAX_TASK_CARD_LENGTH + 1
        if overflow < len(desc_text):
            desc_text = desc_text[:-overflow].rstrip() + "…"
            message = _render()

    if len(message) > 2000:
        message = message[:1999] + "…"

    return message


def get_remaining_members(guild: discord.Guild, data: dict) -> list[discord.Member]:
    target_users: dict[int, discord.Member] = {}

    for rid in data.get("role_ids", []):
        role = guild.get_role(rid)
        if role:
            for member in role.members:
                if not member.bot:
                    target_users[member.id] = member

    for uid in data.get("user_ids", []):
        member = guild.get_member(uid)
        if member and not member.bot:
            target_users[member.id] = member

    completed_ids = data["statuses"].get("✅", set())
    return [
        member for uid, member in target_users.items() if uid not in completed_ids
    ]


# --- Upozornění zadavateli při kliknutí na [⏳ Nestíhám] ---

async def notify_creator_delayed(
    interaction: discord.Interaction,
    data: dict,
) -> None:
    if not interaction.message:
        return

    creator_id = data.get("creator_id") or data.get("author_id")
    if not creator_id:
        meta = getattr(interaction.message, "interaction_metadata", None)
        if meta and getattr(meta, "user", None):
            creator_id = meta.user.id
        else:
            legacy_inter = getattr(interaction.message, "interaction", None)
            if legacy_inter and getattr(legacy_inter, "user", None):
                creator_id = legacy_inter.user.id
        if creator_id:
            data["creator_id"] = creator_id
            save_tasks()

    if not creator_id or creator_id == interaction.user.id:
        return

    creator: Optional[discord.abc.User] = None
    if interaction.guild:
        creator = interaction.guild.get_member(creator_id)
    if creator is None:
        creator = bot.get_user(creator_id)
    if creator is None:
        try:
            creator = await bot.fetch_user(creator_id)
        except discord.HTTPException:
            return

    jump_url = (
        f"https://discord.com/channels/{data['guild_id']}/{data['channel_id']}/{interaction.message.id}"
    )
    title_line = get_first_line(data["description"])
    dm_text = (
        f"⏳ **Řešitel hlásí, že nestíhá deadline:**\n"
        f"👤 **Řešitel:** {interaction.user.mention} ({interaction.user.display_name})\n"
        f"📌 **Úkol:** {title_line}\n"
        f"⏰ **Aktuální termín:** {data['due_date_str']}\n"
        f"👉 **Otevřít úkol:** {jump_url}\n"
        f"*Termín můžeš případně posunout příkazem `/upravit_ukol`.*"
    )

    try:
        await creator.send(dm_text)
        await interaction.followup.send(
            f"📩 Zadavatel úkolu (<@{creator_id}>) dostal upozornění do soukromé zprávy.",
            ephemeral=True,
        )
    except discord.HTTPException:
        try:
            await interaction.followup.send(
                f"⏳ {interaction.user.mention} hlásí, že nestíhá úkol **{title_line}** "
                f"(<@{creator_id}> má vypnuté DM, proto upozorňuji zde).",
                allowed_mentions=discord.AllowedMentions(
                    users=[discord.Object(id=creator_id)]
                ),
            )
        except discord.HTTPException:
            pass


# --- Ruční připomenutí mimo harmonogram ([🔔 Urgovat] / /urgovat) ---

async def send_manual_reminder(
    interaction: discord.Interaction,
    msg_id: int,
    data: dict,
    custom_note: Optional[str] = None,
) -> None:
    if is_task_closed(data):
        await interaction.response.send_message(
            "Tento úkol je již ukončený, není koho urgovat.", ephemeral=True
        )
        return

    now = now_prague()
    last_manual = data.get("last_manual_ping")
    if last_manual is not None and (now - last_manual) < MANUAL_REMIND_COOLDOWN:
        total_mins = max(
            1, int((MANUAL_REMIND_COOLDOWN - (now - last_manual)).total_seconds() // 60)
        )
        hours, mins = divmod(total_mins, 60)
        if hours and mins:
            wait_str = f"{hours} h {mins} min"
        elif hours:
            wait_str = f"{hours} h"
        else:
            wait_str = f"{mins} min"
        await interaction.response.send_message(
            f"⏳ Tento úkol už byl dnes ručně urgován (limit je 1× za den). "
            f"Další urgenci bude možné poslat za **{wait_str}**.",
            ephemeral=True,
        )
        return

    guild = interaction.guild or bot.get_guild(data["guild_id"])
    if not guild:
        await interaction.response.send_message(
            "Nepodařilo se načíst server tohoto úkolu.", ephemeral=True
        )
        return

    all_remaining = get_remaining_members(guild, data)
    if not all_remaining:
        await interaction.response.send_message(
            "🎉 Všichni přiřazení řešitelé už mají tento úkol označený jako **✅ Hotovo**!",
            ephemeral=True,
        )
        return

    remaining_members = [m for m in all_remaining if m.id != interaction.user.id]
    if not remaining_members:
        await interaction.response.send_message(
            "🎉 Všichni ostatní řešitelé už mají tento úkol označený jako **✅ Hotovo** (zbýváš už jen ty)!",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)

    data["last_manual_ping"] = now
    save_tasks()

    time_emoji, time_text = format_remaining_time(data["deadline"], now)
    title_line = get_first_line(data["description"])
    jump_url = (
        f"https://discord.com/channels/{data['guild_id']}/{data['channel_id']}/{msg_id}"
    )
    cleaned_note = custom_note.strip() if custom_note else ""
    note_block = f"\n💬 **Zpráva:** {cleaned_note}" if cleaned_note else ""

    dm_text = (
        f"🔔 **Připomenutí úkolu od {interaction.user.display_name}:**\n"
        f"📌 **Úkol:** {title_line}\n"
        f"⏰ **Termín:** {data['due_date_str']} ({time_emoji} {time_text})"
        f"{note_block}\n"
        f"👉 **Otevřít úkol a odkliknout stav:** {jump_url}"
    )

    dm_sent: list[discord.Member] = []
    dm_failed: list[discord.Member] = []
    for member in remaining_members:
        try:
            await member.send(dm_text)
            dm_sent.append(member)
        except discord.HTTPException:
            dm_failed.append(member)

    if dm_failed:
        channel = bot.get_channel(data["channel_id"])
        if not channel:
            try:
                channel = await bot.fetch_channel(data["channel_id"])
            except discord.HTTPException:
                channel = None
        if channel and isinstance(channel, discord.abc.Messageable):
            fallback_mentions = " ".join(m.mention for m in dm_failed)
            note_inline = f" — *{cleaned_note}*" if cleaned_note else ""
            try:
                await channel.send(
                    f"🔔 **Připomenutí úkolu ({title_line}) od {interaction.user.display_name}:**{note_inline}\n"
                    f"Stále chybí dokončení od: {fallback_mentions}",
                    allowed_mentions=discord.AllowedMentions(users=True),
                )
            except discord.HTTPException:
                pass

    report_lines = []
    if dm_sent:
        sent_list = ", ".join(m.display_name for m in dm_sent)
        report_lines.append(
            f"📩 **Soukromá zpráva odeslána ({len(dm_sent)}):** {sent_list}"
        )
    if dm_failed:
        failed_list = ", ".join(m.display_name for m in dm_failed)
        report_lines.append(
            f"📢 **Vypnuté DM — označeno v kanálu ({len(dm_failed)}):** {failed_list}"
        )

    await interaction.followup.send("\n".join(report_lines), ephemeral=True)


# --- Nativní tlačítka (discord.ui.View) ---

class TaskActionView(discord.ui.View):
    def __init__(self, closed: bool = False):
        super().__init__(timeout=None)
        self.btn_done.disabled = closed
        self.btn_working.disabled = closed
        self.btn_delayed.disabled = closed
        self.btn_remind.disabled = closed
        if closed:
            self.btn_toggle_close.label = "Znovu otevřít"
            self.btn_toggle_close.emoji = "🔓"
            self.btn_toggle_close.style = discord.ButtonStyle.secondary
        else:
            self.btn_toggle_close.label = "Ukončit"
            self.btn_toggle_close.emoji = "🏁"
            self.btn_toggle_close.style = discord.ButtonStyle.danger

    async def _handle_status_click(
        self, interaction: discord.Interaction, status_key: str
    ) -> None:
        if not interaction.message:
            return

        data = active_tasks.get(interaction.message.id)
        if not data:
            await interaction.response.send_message(
                "Tento úkol už nebyl nalezen mezi aktivními úkoly.", ephemeral=True
            )
            return

        if is_task_closed(data):
            await interaction.response.send_message(
                "Tento úkol je již ukončený.", ephemeral=True
            )
            return

        user_id = interaction.user.id
        statuses = data["statuses"]
        already_selected = user_id in statuses[status_key]

        # Vzájemné vyloučení: smaže uživatele ze všech 3 stavů a případně nastaví nový
        for key in STATUSES:
            statuses[key].discard(user_id)
        if not already_selected:
            statuses[status_key].add(user_id)

        save_tasks()
        await interaction.response.edit_message(
            content=build_task_message(data),
            view=TaskActionView(closed=False),
            allowed_mentions=discord.AllowedMentions(roles=True, users=False),
        )

        if status_key == "⏳" and not already_selected:
            await notify_creator_delayed(interaction, data)

    @discord.ui.button(
        label="Hotovo",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="mam_task:done",
        row=0,
    )
    async def btn_done(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self._handle_status_click(interaction, "✅")

    @discord.ui.button(
        label="Pracuji",
        emoji="🛠️",
        style=discord.ButtonStyle.primary,
        custom_id="mam_task:working",
        row=0,
    )
    async def btn_working(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self._handle_status_click(interaction, "🛠️")

    @discord.ui.button(
        label="Nestíhám",
        emoji="⏳",
        style=discord.ButtonStyle.secondary,
        custom_id="mam_task:delayed",
        row=0,
    )
    async def btn_delayed(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self._handle_status_click(interaction, "⏳")

    @discord.ui.button(
        label="Urgovat",
        emoji="🔔",
        style=discord.ButtonStyle.secondary,
        custom_id="mam_task:remind",
        row=1,
    )
    async def btn_remind(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if not interaction.message:
            return

        data = active_tasks.get(interaction.message.id)
        if not data:
            await interaction.response.send_message(
                "Tento úkol už nebyl nalezen mezi aktivními úkoly.", ephemeral=True
            )
            return

        await send_manual_reminder(interaction, interaction.message.id, data)

    @discord.ui.button(
        label="Ukončit",
        emoji="🏁",
        style=discord.ButtonStyle.danger,
        custom_id="mam_task:toggle_close",
        row=1,
    )
    async def btn_toggle_close(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if not interaction.message:
            return

        data = active_tasks.get(interaction.message.id)
        if not data:
            await interaction.response.send_message(
                "Tento úkol už nebyl nalezen.", ephemeral=True
            )
            return

        closed_set = data["statuses"].setdefault("🏁", set())
        if not is_task_closed(data):
            closed_set.add(interaction.user.id)
            data["closed_at"] = now_prague()
            save_tasks()
            await interaction.response.edit_message(
                content=build_task_message(data),
                view=TaskActionView(closed=True),
                allowed_mentions=discord.AllowedMentions(roles=True, users=False),
            )
            await interaction.followup.send(
                f"🏁 **Úkol uzavřel {interaction.user.mention}** — všechny další připomínky jsou vypnuty.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            closed_set.clear()
            data["closed_at"] = None
            save_tasks()
            await interaction.response.edit_message(
                content=build_task_message(data),
                view=TaskActionView(closed=False),
                allowed_mentions=discord.AllowedMentions(roles=True, users=False),
            )
            await interaction.followup.send(
                f"🔓 **Úkol znovu otevřel {interaction.user.mention}.**",
                allowed_mentions=discord.AllowedMentions.none(),
            )


# --- Inicializace bota ---

class MamTaskBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        self.add_view(TaskActionView())
        await self.tree.sync()


bot = MamTaskBot()


@bot.event
async def on_ready():
    if not check_deadlines.is_running():
        check_deadlines.start()
    print(f"Přihlášen jako {bot.user} (načteno úkolů: {len(active_tasks)})")


async def update_message(channel_id: int, message_id: int) -> None:
    data = active_tasks.get(message_id)
    if not data:
        return
    channel = bot.get_channel(channel_id)
    if not channel:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.HTTPException:
            return
    try:
        msg = await channel.fetch_message(message_id)
        await msg.edit(
            content=build_task_message(data),
            view=TaskActionView(closed=is_task_closed(data)),
            allowed_mentions=discord.AllowedMentions(roles=True, users=False),
        )
    except discord.HTTPException:
        pass


# --- Lomítkové příkazy ---

@bot.tree.command(
    name="ukol",
    description="Zadá úkol s tlačítky stavů, prioritou a časovanými připomínkami",
)
@app_commands.describe(
    zadani="Text úkolu (první řádek se zobrazí jako nadpis v přehledu)",
    do_kdy="Termín ve formátu DD.MM.RRRR nebo DD.MM.RRRR HH:MM (např. 15.12.2026)",
    komu="Označte @role a/nebo konkrétní @uživatele (např. @TeXař @Honza)",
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
    komu: str,
    priorita: str = "stredni",
):
    try:
        deadline = parse_deadline(do_kdy)
    except ValueError:
        await interaction.response.send_message(
            "Špatný formát času. Použijte `DD.MM.RRRR` nebo `DD.MM.RRRR HH:MM`, např. `15.12.2026`.",
            ephemeral=True,
        )
        return

    now = now_prague()
    if deadline < now:
        await interaction.response.send_message(
            "Neplatný čas, nelze zadávat úkol do minulosti.",
            ephemeral=True,
        )
        return

    role_ids, user_ids = parse_mentions(interaction.guild, komu)

    if not role_ids and not user_ids:
        await interaction.response.send_message(
            "Nebyla nalezena žádná platná role ani uživatel. Označte je pomocí `@` z nabídky.",
            ephemeral=True,
        )
        return

    data = {
        "guild_id": interaction.guild_id,
        "channel_id": interaction.channel_id,
        "creator_id": interaction.user.id,
        "role_ids": role_ids,
        "user_ids": user_ids,
        "description": zadani,
        "priority": priorita,
        "due_date_str": format_deadline_str(deadline, do_kdy),
        "deadline": deadline,
        "sent_reminders": get_initial_sent_reminders(deadline, now),
        "overdue_card_updated": False,
        "pinged_deadline": False,
        "last_overdue_ping": None,
        "last_manual_ping": None,
        "closed_at": None,
        "last_display_date": now.strftime("%Y-%m-%d"),
        "statuses": {emoji: set() for emoji in ("✅", "🛠️", "⏳", "🏁")},
    }

    await interaction.response.send_message(
        content=build_task_message(data),
        view=TaskActionView(closed=False),
        allowed_mentions=discord.AllowedMentions(roles=True, users=True),
    )
    message = await interaction.original_response()
    active_tasks[message.id] = data
    save_tasks()


async def active_task_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    choices = []
    for msg_id, data in active_tasks.items():
        if data["guild_id"] != interaction.guild_id or is_task_closed(data):
            continue
        title_line = get_first_line(data["description"])
        label = f"{title_line} ({data['due_date_str']})"
        if current.lower() in label.lower():
            choices.append(app_commands.Choice(name=label[:100], value=str(msg_id)))
    return choices[:25]


async def all_task_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    choices = []
    for msg_id, data in active_tasks.items():
        if data["guild_id"] != interaction.guild_id:
            continue
        prefix = "🏁 " if is_task_closed(data) else ""
        title_line = get_first_line(data["description"])
        label = f"{prefix}{title_line} ({data['due_date_str']})"
        if current.lower() in label.lower():
            choices.append(app_commands.Choice(name=label[:100], value=str(msg_id)))
    return choices[:25]


@bot.tree.command(
    name="urgovat",
    description="Jednorázově pošle DM připomínku všem zbývajícím řešitelům vybraného úkolu (max. 1× denně)",
)
@app_commands.describe(
    ukol="Vyberte aktivní úkol ze seznamu",
    zprava="Volitelná doplňující zpráva nebo poznámka pro řešitele",
)
@app_commands.autocomplete(ukol=active_task_autocomplete)
async def remind_task_command(
    interaction: discord.Interaction,
    ukol: str,
    zprava: Optional[str] = None,
):
    match = re.search(r"(\d{17,20})$", ukol.strip())
    if not match:
        await interaction.response.send_message(
            "Neplatný úkol. Vyberte prosím aktivní úkol z nabídky.", ephemeral=True
        )
        return

    msg_id = int(match.group(1))
    data = active_tasks.get(msg_id)
    if not data or data["guild_id"] != interaction.guild_id:
        await interaction.response.send_message(
            "Tento úkol nebyl nalezen.", ephemeral=True
        )
        return

    await send_manual_reminder(interaction, msg_id, data, custom_note=zprava)


@bot.tree.command(
    name="upravit_ukol",
    description="Upraví zadání, termín, řešitele nebo prioritu existujícího úkolu",
)
@app_commands.describe(
    ukol="Vyberte úkol ze seznamu",
    zadani="Nový text úkolu (nepovinné)",
    do_kdy="Nový termín ve formátu DD.MM.RRRR nebo DD.MM.RRRR HH:MM (nepovinné)",
    komu="Nové @role a/nebo @uživatelé, kterých se úkol týká (nepovinné)",
    priorita="Nová priorita úkolu (nepovinné)",
)
@app_commands.autocomplete(ukol=active_task_autocomplete)
@app_commands.choices(
    priorita=[
        app_commands.Choice(name="▰▱▱ Nízká", value="nizka"),
        app_commands.Choice(name="▰▰▱ Střední", value="stredni"),
        app_commands.Choice(name="▰▰▰ Vysoká", value="vysoka"),
    ]
)
async def edit_task(
    interaction: discord.Interaction,
    ukol: str,
    zadani: Optional[str] = None,
    do_kdy: Optional[str] = None,
    komu: Optional[str] = None,
    priorita: Optional[str] = None,
):
    match = re.search(r"(\d{17,20})$", ukol.strip())
    if not match:
        await interaction.response.send_message(
            "Neplatný úkol. Vyberte prosím úkol z nabídky.", ephemeral=True
        )
        return

    msg_id = int(match.group(1))
    data = active_tasks.get(msg_id)
    if not data or data["guild_id"] != interaction.guild_id:
        await interaction.response.send_message(
            "Tento úkol nebyl nalezen.", ephemeral=True
        )
        return

    if not any([zadani, do_kdy, komu, priorita]):
        await interaction.response.send_message(
            "Nevyplnil jsi žádnou změnu.", ephemeral=True
        )
        return

    now = now_prague()
    changes = []

    if zadani:
        data["description"] = zadani
        changes.append(f"**Zadání:** {zadani}")

    if do_kdy:
        try:
            new_deadline = parse_deadline(do_kdy)
        except ValueError:
            await interaction.response.send_message(
                "Špatný formát času. Použijte `DD.MM.RRRR` nebo `DD.MM.RRRR HH:MM`.",
                ephemeral=True,
            )
            return
        if new_deadline < now:
            await interaction.response.send_message(
                "Neplatný čas, nelze nastavit deadline do minulosti.", ephemeral=True
            )
            return
        data["deadline"] = new_deadline
        data["due_date_str"] = format_deadline_str(new_deadline, do_kdy)
        data["sent_reminders"] = get_initial_sent_reminders(new_deadline, now)
        data["overdue_card_updated"] = False
        data["pinged_deadline"] = False
        data["last_overdue_ping"] = None
        changes.append(f"**Termín:** {data['due_date_str']}")

    if komu:
        role_ids, user_ids = parse_mentions(interaction.guild, komu)
        if not role_ids and not user_ids:
            await interaction.response.send_message(
                "Nebyla nalezena žádná platná role ani uživatel.", ephemeral=True
            )
            return
        data["role_ids"] = role_ids
        data["user_ids"] = user_ids
        mentions = [f"<@&{rid}>" for rid in role_ids] + [
            f"<@{uid}>" for uid in user_ids
        ]
        changes.append("**Týká se:** " + " ".join(mentions))

    if priorita:
        data["priority"] = priorita
        changes.append(
            f"**Priorita:** {PRIORITIES[priorita]['emoji']} {PRIORITIES[priorita]['label']}"
        )

    data["last_display_date"] = now.strftime("%Y-%m-%d")
    save_tasks()
    await update_message(data["channel_id"], msg_id)

    reply_text = (
        f"✏️ **Úkol upraven:** {get_first_line(data['description'])}\n"
        + "\n".join(changes)
    )
    if len(reply_text) > 2000:
        reply_text = reply_text[:1999] + "…"

    await interaction.response.send_message(
        reply_text,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(
    name="smazat_ukol",
    description="Smaže úkol ze seznamu i z kanálu",
)
@app_commands.describe(ukol="Vyberte úkol ke smazání")
@app_commands.autocomplete(ukol=all_task_autocomplete)
async def delete_task(interaction: discord.Interaction, ukol: str):
    match = re.search(r"(\d{17,20})$", ukol.strip())
    if not match:
        await interaction.response.send_message(
            "Neplatný úkol. Vyberte prosím úkol z nabídky.", ephemeral=True
        )
        return

    msg_id = int(match.group(1))
    data = active_tasks.get(msg_id)
    if not data or data["guild_id"] != interaction.guild_id:
        await interaction.response.send_message(
            "Tento úkol nebyl nalezen.", ephemeral=True
        )
        return

    del active_tasks[msg_id]
    save_tasks()

    channel = bot.get_channel(data["channel_id"])
    if channel:
        try:
            msg = await channel.fetch_message(msg_id)
            await msg.delete()
        except discord.HTTPException:
            pass

    await interaction.response.send_message(
        f"🗑️ Úkol **{get_first_line(data['description'])}** byl smazán.",
        ephemeral=True,
    )


@bot.tree.command(
    name="prehled",
    description="Zobrazí soukromý přehled otevřených úkolů seřazených podle termínu",
)
@app_commands.describe(
    jen_moje="Zobrazit pouze nesplněné úkoly přiřazené tobě nebo tvým rolím",
    pocet="Kolik posledních zadaných úkolových zpráv vypsat (výchozí: 10)",
    vypsat_cele="Vypsat celé zadání úkolu místo jen prvního řádku (výchozí: Ne)",
)
async def overview(
    interaction: discord.Interaction,
    jen_moje: bool = False,
    pocet: app_commands.Range[int, 1, 500] = 10,
    vypsat_cele: bool = False,
):
    now = now_prague()
    user_role_ids = {r.id for r in getattr(interaction.user, "roles", [])}
    user_id = interaction.user.id

    tasks_list = []
    for msg_id, data in active_tasks.items():
        if data["guild_id"] != interaction.guild_id or is_task_closed(data):
            continue
        if jen_moje:
            is_assigned = any(
                rid in user_role_ids for rid in data.get("role_ids", [])
            ) or (user_id in data.get("user_ids", []))
            already_done = user_id in data["statuses"].get("✅", set())
            if not is_assigned or already_done:
                continue
        tasks_list.append((msg_id, data))

    if not tasks_list:
        msg = (
            "🎉 Nemáš žádné nedokončené úkoly!"
            if jen_moje
            else "📭 Momentálně nejsou zadané žádné aktivní úkoly."
        )
        await interaction.response.send_message(msg, ephemeral=True)
        return

    total_tasks = len(tasks_list)

    tasks_list.sort(key=lambda item: item[0])
    target_tasks = tasks_list[-pocet:]
    target_tasks.sort(key=lambda item: item[1]["deadline"])

    chunks: list[list[str]] = []
    current_lines: list[str] = []
    current_length = 0

    for idx, (msg_id, data) in enumerate(target_tasks, start=1):
        time_emoji, time_text = format_remaining_time(data["deadline"], now)
        p_emoji = PRIORITIES.get(
            data.get("priority", "stredni"), PRIORITIES["stredni"]
        )["emoji"]
        task_url = f"https://discord.com/channels/{data['guild_id']}/{data['channel_id']}/{msg_id}"
        mentions = [f"<@&{rid}>" for rid in data.get("role_ids", [])] + [
            f"<@{uid}>" for uid in data.get("user_ids", [])
        ]
        target_mentions = " ".join(mentions) if mentions else "—"
        done_note = (
            " *(už máš ✅)*"
            if (not jen_moje and user_id in data["statuses"].get("✅", set()))
            else ""
        )

        desc_lines = [
            line.strip()
            for line in data["description"].splitlines()
            if line.strip()
        ]
        first_line = desc_lines[0] if desc_lines else data["description"].strip()
        rest_lines = desc_lines[1:]

        clean_title, extra_links = extract_title_and_links(first_line)
        if not vypsat_cele and rest_lines:
            clean_title = f"{clean_title} …"

        links_line = f"\n   🔗 {' | '.join(extra_links)}" if extra_links else ""
        body_block = ""
        if vypsat_cele and rest_lines:
            quoted_rest = "\n".join(f"   > {line}" for line in rest_lines)
            body_block = f"\n{quoted_rest}"

        entry = (
            f"**{idx}.** {time_emoji} **[{clean_title}]({task_url})** {p_emoji}{done_note}"
            f"{body_block}\n"
            f"   ⏰ `{data['due_date_str']}` (**{time_text}**) | 👥 {target_mentions}"
            f"{links_line}"
        )

        sep_len = 1 if current_lines else 0
        if current_lines and current_length + sep_len + len(entry) > 3900:
            chunks.append(current_lines)
            current_lines = [entry]
            current_length = len(entry)
        else:
            current_lines.append(entry)
            current_length += sep_len + len(entry)

    if current_lines:
        chunks.append(current_lines)

    if len(target_tasks) < total_tasks:
        chunks[-1].append(
            f"\n*Zobrazeno posledních **{len(target_tasks)}** z celkových {total_tasks} aktivních úkolů.*"
        )

    base_title = (
        f"📋 Moje nedokončené úkoly ({total_tasks})"
        if jen_moje
        else f"📋 Přehled aktivních úkolů ({total_tasks})"
    )
    total_chunks = len(chunks)

    for chunk_idx, chunk_lines in enumerate(chunks):
        title = (
            f"{base_title} — část {chunk_idx + 1}/{total_chunks}"
            if total_chunks > 1
            else base_title
        )
        embed = discord.Embed(
            title=title,
            description="\n".join(chunk_lines),
            color=discord.Color.blurple(),
        )

        if chunk_idx == 0:
            await interaction.response.send_message(embed=embed, ephemeral=True)
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)


# --- Odesílání připomínek (DM + záloha v kanálu) ---

async def notify_remaining_members(
    guild: discord.Guild,
    channel: discord.abc.Messageable,
    msg_id: int,
    data: dict,
    members: list[discord.Member],
    subject: str,
) -> None:
    if not members:
        return

    jump_url = (
        f"https://discord.com/channels/{data['guild_id']}/{data['channel_id']}/{msg_id}"
    )
    dm_text = (
        f"{subject}: **{get_first_line(data['description'])}**\n"
        f"⏰ Termín: **{data['due_date_str']}**\n"
        f"👉 Otevřít úkol a odkliknout stav: {jump_url}"
    )

    fallback_mentions = []
    for member in members:
        try:
            await member.send(dm_text)
        except discord.HTTPException:
            fallback_mentions.append(member.mention)

    if fallback_mentions:
        await channel.send(
            f"{subject}: **{get_first_line(data['description'])}** ({data['due_date_str']})\n"
            f"Stále chybí dokončení od: {' '.join(fallback_mentions)}",
            allowed_mentions=discord.AllowedMentions(users=True),
        )


# --- Smyčka kontroly deadlinů ---

@tasks.loop(seconds=30)
async def check_deadlines():
    now = now_prague()
    dirty = cleanup_old_tasks(now)
    today_str = now.strftime("%Y-%m-%d")
    morning_ok = is_morning_window(now)

    for msg_id, data in list(active_tasks.items()):
        if is_task_closed(data):
            continue

        guild = bot.get_guild(data["guild_id"])
        channel = bot.get_channel(data["channel_id"])
        if not guild or not channel:
            continue

        # Denní aktualizace odpočtu dnů po půlnoci (s pauzou proti rate limitu)
        if data.get("last_display_date") != today_str:
            data["last_display_date"] = today_str
            dirty = True
            await update_message(data["channel_id"], msg_id)
            await asyncio.sleep(1.5)

        remaining_members = get_remaining_members(guild, data)

        # 1. Předběžné připomínky (14d, 7d, 3d, 1d předem) v ranním okně od REMINDER_HOUR
        due_reminders = [
            (key, label)
            for key, days_before, label in ADVANCE_REMINDERS
            if key not in data["sent_reminders"]
            and get_milestone_trigger(data["deadline"], days_before) <= now < data["deadline"]
        ]
        if due_reminders:
            for key, _ in due_reminders:
                data["sent_reminders"].add(key)
            dirty = True
            _, latest_label = due_reminders[-1]
            await notify_remaining_members(
                guild,
                channel,
                msg_id,
                data,
                remaining_members,
                f"⏳ **Připomínka ({latest_label})**",
            )

        # 2. Okamžité přepnutí karty při vypršení deadlinu (23:59)
        if now >= data["deadline"] and not data.get("overdue_card_updated", False):
            data["overdue_card_updated"] = True
            dirty = True
            await update_message(data["channel_id"], msg_id)
            await asyncio.sleep(1.5)

        # 3. Oznámení o vypršení deadlinu až v ranním okně (od REMINDER_HOUR)
        if now >= data["deadline"] and not data["pinged_deadline"] and morning_ok:
            data["pinged_deadline"] = True
            data["last_overdue_ping"] = now
            dirty = True
            if remaining_members:
                await notify_remaining_members(
                    guild,
                    channel,
                    msg_id,
                    data,
                    remaining_members,
                    "⏰ **Vypršel deadline úkolu**",
                )
            else:
                await channel.send(
                    f"🎉 **Deadline úkolu vypršel a všichni mají hotovo:** {get_first_line(data['description'])}"
                )

        # 4. Opakované denní urgence po deadlinu vždy v ranním okně (od REMINDER_HOUR)
        elif (
            data["pinged_deadline"]
            and remaining_members
            and morning_ok
            and data["last_overdue_ping"] is not None
            and now.date() > data["last_overdue_ping"].date()
        ):
            data["last_overdue_ping"] = now
            dirty = True
            await notify_remaining_members(
                guild,
                channel,
                msg_id,
                data,
                remaining_members,
                "🚨 **Úkol je po deadlinu**",
            )

    if dirty:
        save_tasks()


load_tasks()
bot.run(TOKEN)