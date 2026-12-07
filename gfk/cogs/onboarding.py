"""
GFK-Bot - Eingangskontrolle (Paket 2).

Neue Nutzer haben keine Rolle und sehen nur den Eingangskanal. Button "Namen ändern" -> Formular (Allianzkürzel
optional, Spielname) -> Nickname `[ALLY] Name` bzw. `Name`. Bei GFK wird der Name mit der Mitgliederliste auf
stfc.pro abgeglichen (Vorschläge bei Tippfehlern) und die Spieler-ID gemerkt; ein täglicher Abgleich zieht spätere
Namensänderungen nach. Wer noch keinen Status hat, wird Gast; die Führung bekommt in "Verwaltung" eine Nachricht mit
Buttons Freund / Mitglied / Führung.
"""
import asyncio
import logging
from typing import Dict, Optional, Set

import aiohttp
import discord
from discord.ext import commands, tasks

from botcore.access import status_of
from gfk import db, logfmt, names, settings as st, stfc
from gfk.cogs.setup import notify_verwaltung
from gfk.texts import t
from gfk.util import SafeView, guarded
from gfk.views import panels

log = logging.getLogger("gfk.onboarding")

SYNC_HOURS = 24
LEAVE_LIMIT = 5                 # mehr Austritte in einem Abgleich -> nur melden (Schutz gegen eine kaputte Liste)


async def alliance_for_status(guild_id: int, member: discord.Member) -> str:
    """Kürzel, das für Mitglied/Führung zählt: "GFK" nur, wenn der AKTUELLE Nickname mit [GFK] beginnt UND die Person
    über "Namen ändern" mit stfc.pro verknüpft ist - ein von Hand vorangestelltes [GFK] reicht nicht."""
    tag = names.tag_of_nick(member.nick) or ""
    if tag != stfc.ALLIANCE_TAG:
        return tag
    row = await db.get_member(guild_id, member.id)
    return tag if row and row[2] is not None else ""


async def _reply(interaction: discord.Interaction, text: str, view: Optional[discord.ui.View] = None):
    kwargs = {"ephemeral": True}
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(text, **kwargs)
    else:
        await interaction.response.send_message(text, **kwargs)


# ----------------- Formular und Auswahl -----------------
class NameModal(discord.ui.Modal, title=t("name_modal_title")):
    tag = discord.ui.TextInput(label=t("name_tag_label"), placeholder=t("name_tag_placeholder"), required=False,
                               max_length=8)
    name = discord.ui.TextInput(label=t("name_name_label"), required=True, max_length=32)

    def __init__(self, cog: "OnboardingCog"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        try:
            tag = names.clean_tag(self.tag.value)
            name = names.clean_name(self.name.value)
        except ValueError:
            await interaction.response.send_message(t("name_bad_input"), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if tag != stfc.ALLIANCE_TAG:
            await self.cog.apply_name(interaction, tag, name, None)
            return
        roster = await self.cog.bot.roster.get(self.cog.bot.web)
        if roster is None:   # ohne Prüfung kein GFK-Name - sonst ließe sich der Abgleich umgehen
            await _reply(interaction, t("name_stfc_down"))
            return
        player = stfc.find(roster, name)
        if player is None and (self.cog.bot.roster.age() > 120 or self.cog.bot.roster.from_store):   # frisch nachladen
            roster = await self.cog.bot.roster.get(self.cog.bot.web, max_age=0) or roster
            player = stfc.find(roster, name)
        if player is not None:
            await self.cog.apply_name(interaction, tag, player.name, player)
            return
        hints = stfc.suggestions(roster, name)
        if not hints:   # GFK nur mit einem Namen aus der stfc.pro-Liste
            await _reply(interaction, t("name_not_found_none", name=name))
            return
        await _reply(interaction, t("name_not_found", name=name),
                     view=MatchView(self.cog, interaction.user.id, tag, name, hints))


class MatchView(SafeView):
    """Auswahl aus den ähnlichen Namen der stfc.pro-Liste (GFK: nur Namen aus der Liste, kein freies Übernehmen)."""

    def __init__(self, cog, user_id: int, tag: str, name: str, hints):
        super().__init__(timeout=300)
        self.cog, self.user_id, self.tag, self.name = cog, user_id, tag, name
        self.hints = {str(p.player_id): p for p in hints}
        select = discord.ui.Select(placeholder=t("name_select_placeholder"), options=[
            discord.SelectOption(label=p.name, value=str(p.player_id), description=p.rank or None) for p in hints])
        select.callback = self.on_select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    async def on_select(self, interaction: discord.Interaction):
        player = self.hints[interaction.data["values"][0]]
        await interaction.response.edit_message(view=None)
        await self.cog.apply_name(interaction, self.tag, player.name, player)
        self.stop()


# ----------------- Status-Buttons in "Verwaltung" -----------------
class StatusButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"gfk:status:(?P<user>\d+):(?P<role>freund|mitglied|fuehrung)"):
    STYLES = {"freund": discord.ButtonStyle.secondary, "mitglied": discord.ButtonStyle.success,
              "fuehrung": discord.ButtonStyle.primary}

    def __init__(self, user_id: int, role: str):
        super().__init__(discord.ui.Button(label=st.ROLE_KEYS[role], style=self.STYLES[role],
                                           custom_id=f"gfk:status:{user_id}:{role}"))
        self.user_id, self.role = user_id, role

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["user"]), match["role"])

    @guarded
    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        config = await db.get_config(guild.id)
        target = guild.get_member(self.user_id)
        if target is None:
            await interaction.response.send_message(t("status_gone"), ephemeral=True)
            return
        current = status_of(target, config)
        if target.id == interaction.user.id:
            await interaction.response.send_message(t("status_not_self"), ephemeral=True)
            return
        if not names.may_grant(status_of(interaction.user, config), self.role, current):
            await interaction.response.send_message(t("status_denied"), ephemeral=True)
            return
        alliance = await alliance_for_status(guild.id, target)
        if not names.allowed_for_alliance(self.role, alliance, stfc.ALLIANCE_TAG):
            await interaction.response.send_message(
                t("status_gfk_only", target=target.mention, role=st.ROLE_KEYS[self.role]), ephemeral=True)
            return
        label = st.ROLE_KEYS[self.role]
        if self.role in current and len(current) == 1:
            await interaction.response.send_message(t("status_already", target=target.mention, role=label),
                                                    ephemeral=True)
            return
        await set_status(guild, config, target, self.role, interaction.user)
        await interaction.response.send_message(t("status_done", target=target.mention, role=label), ephemeral=True)
        await clear_notices(guild, target.id, interaction.message)


DECIDED = {"freund", "mitglied", "fuehrung", "admiral"}     # Status, mit dem eine Karte in Verwaltung erledigt ist


async def add_card(guild: discord.Guild, user_id: int, **kwargs):
    """Karte in Verwaltung posten und merken (verschwindet, sobald die Person einen Status bekommt)."""
    message = await notify_verwaltung(guild, **kwargs)
    if message is not None:
        await db.add_notice(guild.id, user_id, message.id)


async def clear_notices(guild: discord.Guild, user_id: int, extra: Optional[discord.Message] = None):
    """Alle Karten zu einer Person in Verwaltung löschen (extra: die Nachricht mit dem geklickten Button)."""
    ids = set(await db.pop_notices(guild.id, user_id))
    if extra is not None:
        ids.add(extra.id)
    if not ids:
        return
    channel = _verwaltung(guild, await db.get_config(guild.id))
    for message_id in ids:
        try:
            await channel.get_partial_message(message_id).delete()
        except (discord.HTTPException, AttributeError):
            pass


def _verwaltung(guild: discord.Guild, config: Dict[str, str]):
    value = config.get(st.channel_key("verwaltung"))
    return guild.get_channel(int(value)) if value else None


def unlinked_embed(missing, untagged) -> discord.Embed:
    """Liste in Verwaltung: [GFK]-Mitglieder ohne Verknüpfung mit stfc.pro (+ Mitglied/Führung ohne [GFK])."""
    e = discord.Embed(title=t("verw_unlinked_title", n=len(missing)), color=discord.Color.orange() if missing
                      else discord.Color.green())
    e.description = logfmt.clip("\n".join(f"• {m.mention} ({name})" for m, name in missing), 4000) if missing \
        else t("verw_unlinked_none")
    if missing:
        e.add_field(name=t("verw_unlinked_what"), value=t("verw_link_missing_hint"), inline=False)
    if untagged:
        e.add_field(name=t("verw_link_untagged"), inline=False,
                    value=logfmt.clip(" ".join(m.mention for m in untagged) + "\n" + t("verw_link_untagged_hint")))
    e.set_footer(text=t("verw_unlinked_footer"))
    e.timestamp = discord.utils.utcnow()
    return e


async def update_unlinked_list(guild: discord.Guild):
    """Eine Nachricht in Verwaltung, die immer den aktuellen Stand zeigt (nur bei Änderung bearbeitet)."""
    config = await db.get_config(guild.id)
    channel = _verwaltung(guild, config)
    if channel is None:
        return
    linked = {row[0] for row in await db.linked_members(guild.id)}
    missing, untagged = [], []
    for member in sorted(guild.members, key=lambda m: m.display_name.casefold()):
        if member.bot:
            continue
        if names.tag_of_nick(member.nick) == stfc.ALLIANCE_TAG:
            if member.id not in linked:
                missing.append((member, names.NICK_TAG_RE.sub("", member.nick).strip()))
        elif status_of(member, config) & {"mitglied", "fuehrung"}:
            untagged.append(member)
    digest = str(hash((tuple((m.id, n) for m, n in missing), tuple(m.id for m in untagged))))
    msg_id = config.get("verw_unlinked_msg")
    if msg_id and config.get("verw_unlinked_hash") == digest:
        return
    embed = unlinked_embed(missing, untagged)
    if msg_id:
        try:
            await channel.get_partial_message(int(msg_id)).edit(embed=embed)
            await db.set_config(guild.id, {"verw_unlinked_hash": digest})
            return
        except discord.NotFound:
            pass
    message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    await db.set_config(guild.id, {"verw_unlinked_msg": str(message.id), "verw_unlinked_hash": digest})


def status_view(user_id: int, alliance: Optional[str]) -> discord.ui.View:
    """Buttons für die Führung; ohne GFK-Kürzel nur "Freund" (Mitglied/Führung nur für GFK)."""
    view = discord.ui.View(timeout=None)
    for role in ("freund", "mitglied", "fuehrung"):
        if names.allowed_for_alliance(role, alliance, stfc.ALLIANCE_TAG):
            view.add_item(StatusButton(user_id, role))
    return view


async def set_status(guild: discord.Guild, config: Dict[str, str], member: discord.Member, target: str,
                     actor: discord.abc.User):
    """Genau eine Status-Rolle setzen (der Admiral bleibt unberührt) und protokollieren."""
    current = status_of(member, config)
    remove, add = names.status_change(current, target, st.STATUS_ROLES)
    reason = f"GFK-Bot im Auftrag von {actor} ({actor.id})"
    to_role = lambda keys: [r for k in keys if (v := config.get(st.role_key(k))) and (r := guild.get_role(int(v)))]  # noqa: E731
    if remove:
        await member.remove_roles(*to_role(remove), reason=reason)
    if add:
        await member.add_roles(*to_role(add), reason=reason)
    await db.log_role_change(guild.id, actor.id, member.id, ",".join(sorted(current)) or "-", target)


# ----------------- Spielname geändert -> Eintrag in "Namensänderungen" -----------------
async def post_name_change(guild: discord.Guild, member: discord.Member, old: str, new: str, how: str):
    """how: "sync" (vom täglichen Abgleich erkannt) oder "self" (über "Namen ändern"). Ohne eingestellten Beitrag
    oder wenn er nicht erreichbar ist: Nachricht an die Verwaltung wie bisher."""
    config = await db.get_config(guild.id)
    text = t(f"name_change_{how}", user=member.mention, old=old, new=new)
    value = config.get(st.channel_key("namen_log"))
    if value:
        target = guild.get_channel_or_thread(int(value))
        if target is None:
            try:
                target = await guild.fetch_channel(int(value))       # archivierter Forenbeitrag
            except discord.HTTPException:
                target = None
        if target is not None:
            try:
                await target.send(text, allowed_mentions=discord.AllowedMentions.none())
                return
            except discord.HTTPException as exc:
                log.warning("Namensänderungen nicht beschreibbar (%s): %s", guild.id, exc)
    await notify_verwaltung(guild, text)


# ----------------- einmaliger Abgleich der Bestandsmitglieder -----------------
async def link_existing(guild: discord.Guild, roster: Dict[int, stfc.Player]):
    """Wer schon "[GFK] Name" heißt, aber nie "Namen ändern" benutzt hat: mit stfc.pro verknüpfen. Rollen und Nicknames
    bleiben unverändert. Nicht Gefundene werden ohne Spieler-ID gespeichert - der tägliche Abgleich verknüpft sie, sobald
    sie auf stfc.pro auftauchen. Liefert (verknüpft, schon verknüpft, nicht gefunden [(Mitglied, Name)],
    Mitglied/Führung ohne [GFK] im Nickname)."""
    config = await db.get_config(guild.id)
    linked, already, missing, untagged = [], 0, [], []
    for member in guild.members:
        if member.bot:
            continue
        if names.tag_of_nick(member.nick) != stfc.ALLIANCE_TAG:
            if status_of(member, config) & {"mitglied", "fuehrung"}:
                untagged.append(member)
            continue
        row = await db.get_member(guild.id, member.id)
        if row and row[2] is not None:
            already += 1
            continue
        name = names.NICK_TAG_RE.sub("", member.nick).strip()
        player = stfc.find(roster, name) or (stfc.find_prefix(roster, name) if name.endswith("…") else None)
        if player is not None:
            await db.save_member(guild.id, member.id, stfc.ALLIANCE_TAG, player.name, player.player_id)
            linked.append(member)
        else:
            await db.save_member(guild.id, member.id, stfc.ALLIANCE_TAG, name, None)
            missing.append((member, name))
    return linked, already, missing, untagged


def link_report(linked, already: int, missing, untagged) -> discord.Embed:
    e = discord.Embed(title=t("verw_link_title"), color=discord.Color.blurple(),
                      description=t("verw_link_summary", linked=len(linked), already=already, missing=len(missing)))
    if missing:
        e.add_field(name=t("verw_link_missing"), inline=False, value=logfmt.clip(
            "\n".join(f"{m.mention} ({name})" for m, name in missing) + "\n" + t("verw_link_missing_hint")))
    if untagged:
        e.add_field(name=t("verw_link_untagged"), inline=False,
                    value=logfmt.clip(" ".join(m.mention for m in untagged) + "\n" + t("verw_link_untagged_hint")))
    return e


# ----------------- Modul -----------------
class OnboardingCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._own_renames: Set[tuple] = set()   # Nickname-Änderungen des Bots selbst (on_member_update ignoriert sie)

    async def _set_nick(self, member: discord.Member, nick: str, reason: str):
        key = (member.guild.id, member.id)
        self._own_renames.add(key)
        asyncio.get_running_loop().call_later(15, self._own_renames.discard, key)
        await member.edit(nick=nick, reason=reason)

    async def cog_load(self):
        panels.HANDLERS["lobby"] = self.open_form
        self.bot.add_dynamic_items(StatusButton)
        self.sync_names.start()

    async def cog_unload(self):
        panels.HANDLERS.pop("lobby", None)
        self.sync_names.cancel()

    async def open_form(self, interaction: discord.Interaction):
        await interaction.response.send_modal(NameModal(self))

    async def apply_name(self, interaction: discord.Interaction, tag: Optional[str], name: str,
                         player: Optional[stfc.Player], note: str = ""):
        guild, member = interaction.guild, interaction.user
        config = await db.get_config(guild.id)
        nick = names.nickname(tag, name)
        lines = [t("name_done", nick=nick)]
        try:
            if member.display_name != nick:
                await self._set_nick(member, nick, "GFK-Bot: Eingangskontrolle")
        except discord.Forbidden:
            lines = [t("name_no_nick_perm", nick=nick)]
        status = status_of(member, config)
        first_time = not status
        if first_time and config.get(st.role_key("gast")):
            await set_status(guild, config, member, "gast", self.bot.user)
            lines.append(t("name_done_guest"))
        elif names.loses_gfk_status(status, tag, stfc.ALLIANCE_TAG):
            await self.demote(guild, config, member, status, nick)
            lines.append(t("name_demoted"))
        before = await db.get_member(guild.id, member.id)
        await db.save_member(guild.id, member.id, tag or "", name, player.player_id if player else None)
        if player and before and before[2] == player.player_id and before[1] != player.name:
            await post_name_change(guild, member, before[1], player.name, "self")   # gleicher Spieler, neuer Name
        if note:
            lines.append(note)
        await _reply(interaction, "\n".join(lines))
        if first_time:
            embed = discord.Embed(title=t("verw_new_guest_title"), color=discord.Color.blurple(),
                                  description=t("verw_new_guest", user=member.mention,
                                                nick=discord.utils.escape_markdown(nick)))
            if tag == stfc.ALLIANCE_TAG:
                embed.add_field(name="stfc.pro", value=t("verw_stfc_ok", rank=player.rank or "?") if player
                                else t("verw_stfc_missing"))
            elif not tag:
                embed.add_field(name=t("verw_alliance"), value=t("verw_no_ally"))
            await add_card(guild, member.id, embed=embed, view=status_view(member.id, tag))
        if tag == stfc.ALLIANCE_TAG or (before and before[0] == stfc.ALLIANCE_TAG):
            await update_unlinked_list(guild)

    async def demote(self, guild: discord.Guild, config: Dict[str, str], member: discord.Member, status: Set[str],
                     nick: str, why: str = "demoted"):
        """GFK-Kürzel weg -> Gast; die Führung kann in Verwaltung mit einem Klick Freund daraus machen.
        why: "demoted" (Kürzel entfernt) oder "left" (laut stfc.pro nicht mehr in GFK)."""
        if not config.get(st.role_key("gast")):
            return
        old = ", ".join(st.ROLE_KEYS[s] for s in st.STATUS_ROLES if s in status)
        await set_status(guild, config, member, "gast", self.bot.user)
        embed = discord.Embed(title=t(f"verw_{why}_title"), color=discord.Color.orange(),
                              description=t(f"verw_{why}", user=member.mention,
                                            nick=discord.utils.escape_markdown(nick), old=old))
        await add_card(guild, member.id, embed=embed, view=status_view(member.id, names.tag_of_nick(nick)))
        await update_unlinked_list(guild)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        """Status vergeben (egal wie) -> Karte in Verwaltung weg. Nickname direkt in Discord geändert: ohne [GFK]
        verliert Mitglied/Führung den Status."""
        if after.bot:
            return
        if before.roles != after.roles and status_of(after, await db.get_config(after.guild.id)) & DECIDED:
            await clear_notices(after.guild, after.id)
        if before.nick == after.nick or (after.guild.id, after.id) in self._own_renames:
            return
        config = await db.get_config(after.guild.id)
        status = status_of(after, config)
        tag = names.tag_of_nick(after.nick)
        row = await db.get_member(after.guild.id, after.id)
        if row and (row[0] or "") != (tag or ""):   # gespeichertes Kürzel immer dem Nickname angleichen
            keep_id = row[2] if tag == stfc.ALLIANCE_TAG and row[0] == stfc.ALLIANCE_TAG else None
            await db.save_member(after.guild.id, after.id, tag or "", row[1], keep_id)
        if names.loses_gfk_status(status, tag, stfc.ALLIANCE_TAG):
            await self.demote(after.guild, config, after, status, after.display_name)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        await db.delete_member(member.guild.id, member.id)   # Spieler-ID nur, solange jemand auf dem Server ist
        await clear_notices(member.guild, member.id)
        await update_unlinked_list(member.guild)

    # ----------------- täglicher Abgleich mit stfc.pro -----------------
    @tasks.loop(hours=SYNC_HOURS)
    async def sync_names(self):
        for guild in self.bot.guilds:
            try:
                await self.sync_guild(guild)
            except Exception:
                log.exception("Namensabgleich fehlgeschlagen (%s)", guild.id)

    @sync_names.before_loop
    async def _before_sync(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(300)                          # nicht direkt beim Start

    async def sync_guild(self, guild: discord.Guild):
        rows = await db.linked_members(guild.id)
        unlinked = await db.unlinked_gfk_members(guild.id, stfc.ALLIANCE_TAG)
        if not rows and not unlinked:
            await update_unlinked_list(guild)
            return
        roster = await self.bot.roster.get(self.bot.web, max_age=3600)
        if roster is None:
            return
        for user_id, game_name in unlinked:   # inzwischen auf stfc.pro aufgetaucht? -> nachträglich verknüpfen
            member, player = guild.get_member(user_id), stfc.find(roster, game_name)
            if member is not None and player is not None:
                await db.save_member(guild.id, user_id, stfc.ALLIANCE_TAG, player.name, player.player_id)
        gone = []
        for user_id, alliance, game_name, player_id in rows:
            member = guild.get_member(user_id)
            if member is None:
                await db.delete_member(guild.id, user_id)
                continue
            player = roster.get(player_id)
            if player is None:
                gone.append((member, game_name))
                continue
            if player.name == game_name:
                continue
            nick = names.nickname(alliance or stfc.ALLIANCE_TAG, player.name)
            try:
                await self._set_nick(member, nick, "GFK-Bot: Name auf stfc.pro geändert")
            except discord.Forbidden:
                log.info("Nickname von %s nicht änderbar", user_id)
            await db.save_member(guild.id, user_id, alliance, player.name, player_id)
            await post_name_change(guild, member, game_name, player.name, "sync")
        if len(gone) > LEAVE_LIMIT:      # so viele auf einmal: eher eine fehlerhafte Liste -> nichts automatisch
            await notify_verwaltung(guild, t("sync_left_many", n=len(gone), people=logfmt.clip(
                ", ".join(f"{m.mention} ({name})" for m, name in gone), 1500)))
        else:
            config = await db.get_config(guild.id)
            for member, game_name in gone:
                await self.left_alliance(guild, config, member, game_name)
        await update_unlinked_list(guild)

    async def left_alliance(self, guild: discord.Guild, config: Dict[str, str], member: discord.Member,
                            game_name: str):
        """Laut stfc.pro nicht mehr in GFK: Nickname nur noch `Name`, Mitglied/Führung -> Gast (der Admiral nie)."""
        await db.save_member(guild.id, member.id, "", game_name, None)
        status = status_of(member, config)
        if "admiral" in status:
            await notify_verwaltung(guild, t("sync_left_admiral", user=member.mention, name=game_name))
            return
        nick = member.display_name
        blocked = False
        if names.tag_of_nick(member.nick) == stfc.ALLIANCE_TAG:
            try:
                nick = names.nickname(None, game_name)
                await self._set_nick(member, nick, "GFK-Bot: laut stfc.pro nicht mehr in GFK")
            except discord.Forbidden:                    # Nickname bleibt - die Rolle trotzdem zurückstufen
                log.info("Nickname von %s nicht änderbar", member.id)
                nick, blocked = member.display_name, True
        try:
            if names.loses_gfk_status(status, None, stfc.ALLIANCE_TAG):
                await self.demote(guild, config, member, status, nick, "left")
                if not blocked:
                    return
        except discord.Forbidden:
            log.info("Rollen von %s nicht änderbar", member.id)
            blocked = True
        if blocked:
            await notify_verwaltung(guild, t("sync_left_no_perm", user=member.mention, name=game_name))
            return
        await notify_verwaltung(guild, t("sync_left", user=member.mention, name=game_name, nick=nick))


async def setup(bot: commands.Bot):
    if not hasattr(bot, "web"):
        bot.web = aiohttp.ClientSession()
    if not hasattr(bot, "roster"):
        bot.roster = stfc.Roster(store=(db.save_roster, db.load_roster))   # letzte Liste übersteht Ausfälle
    await bot.add_cog(OnboardingCog(bot))
