import os
import json
import time
import asyncio
import threading
from collections import OrderedDict
import discord
from discord import app_commands
from discord.ext import commands
from deep_translator import GoogleTranslator, MyMemoryTranslator
from langdetect import detect, DetectorFactory
from dotenv import load_dotenv

# Ensure consistent language detection results
DetectorFactory.seed = 0
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
DATA_FILE = "settings.json"
UNLOCK_ROLE_NAME = "All Players"

# In-memory cache & thread-safe rate-limit pacing
TRANSLATION_CACHE = {}
MAX_CACHE_SIZE = 500
last_request_time = 0.0
translate_lock = threading.Lock()

# In-memory map for cross-channel reply tracking
# Maps any original or mirrored message_id -> shared bridge record
BRIDGE_MESSAGE_MAP = OrderedDict()
MAX_BRIDGE_HISTORY = 2000

# Supported languages: (Display Label with Flag, unique option value)
# Discord allows max 25 options in a single Select dropdown, and every value must be unique.
LANGUAGES = [
    ("🇺🇸 English", "en"),
    ("🇪🇸 Spanish", "es"),
    ("🇫🇷 French", "fr"),
    ("🇩🇪 German", "de"),
    ("🇧🇷 Portuguese (Brazil)", "pt-BR"),
    ("🇵🇹 Portuguese (Portugal)", "pt-PT"),
    ("🇮🇹 Italian", "it"),
    ("🇷🇺 Russian", "ru"),
    ("🇯🇵 Japanese", "ja"),
    ("🇰🇷 Korean", "ko"),
    ("🇨🇳 Chinese (Simplified)", "zh-CN"),
    ("🇹🇼 Chinese (Traditional)", "zh-TW"),
    ("🇸🇦 Arabic", "ar"),
    ("🇮🇳 Hindi", "hi"),
    ("🇹🇷 Turkish", "tr"),
    ("🇳🇱 Dutch", "nl"),
    ("🇵🇱 Polish", "pl"),
    ("🇻🇳 Vietnamese", "vi"),
    ("🇹🇭 Thai", "th"),
    ("🇮🇩 Indonesian", "id"),
    ("🇵🇭 Filipino (Tagalog)", "tl"),
]

LANG_NAME_MAP = {code: label for label, code in LANGUAGES}
LANG_ROLE_NAME_MAP = {code: label.split(" ", 1)[1] for label, code in LANGUAGES}
ALL_LANG_ROLE_NAMES_LOWER = {
    name.lower() for name in LANG_ROLE_NAME_MAP.values()
} | {
    label.lower() for label, _ in LANGUAGES
}
FLAG_TO_LANG = {label.split(" ", 1)[0]: code for label, code in LANGUAGES}


# Map unique UI values to Google Translate API codes
def normalize_gt_code(code: str) -> str:
    if code in ("pt-BR", "pt-PT"):
        return "pt"
    return code


# Map codes for MyMemory fallback (requires full locale codes like en-US, pt-BR, es-ES)
def normalize_mymemory_code(code: str) -> str:
    if not code:
        return "en-US"
    c = code.strip().lower()
    mapping = {
        "en": "en-US",
        "es": "es-ES",
        "fr": "fr-FR",
        "de": "de-DE",
        "pt": "pt-BR",
        "pt-br": "pt-BR",
        "pt-pt": "pt-PT",
        "it": "it-IT",
        "ru": "ru-RU",
        "ja": "ja-JP",
        "ko": "ko-KR",
        "zh-cn": "zh-CN",
        "zh-tw": "zh-TW",
        "zh": "zh-CN",
        "ar": "ar-SA",
        "hi": "hi-IN",
        "tr": "tr-TR",
        "nl": "nl-NL",
        "pl": "pl-PL",
        "vi": "vi-VN",
        "th": "th-TH",
        "id": "id-ID",
        "tl": "tl-PH",
    }
    return mapping.get(c, code)


# --- Data Persistence ---
def load_data():
    data = {}
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"Error loading {DATA_FILE}, starting fresh: {e}")
    data.setdefault("channels", {})
    data.setdefault("users", {})
    data.setdefault("welcome_channel", {})
    data.setdefault("links", {})  # {guild_id: {group_name: {channel_id: lang_code}}}
    return data


def save_data(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


db = load_data()


# --- Bridge Helper Functions ---
def find_channel_link(guild_id: str, channel_id: str):
    """Returns (group_name, source_lang, group_channels_dict) if channel is linked, else (None, None, None)."""
    guild_links = db["links"].get(guild_id, {})
    for group_name, ch_map in guild_links.items():
        if channel_id in ch_map:
            return group_name, ch_map[channel_id], ch_map
    return None, None, None


def store_bridge_record(record: dict, message_ids: list):
    """Stores a shared record indexed by all original and mirrored message IDs."""
    for mid in message_ids:
        BRIDGE_MESSAGE_MAP[mid] = record
        BRIDGE_MESSAGE_MAP.move_to_end(mid)
    while len(BRIDGE_MESSAGE_MAP) > MAX_BRIDGE_HISTORY:
        BRIDGE_MESSAGE_MAP.popitem(last=False)


# --- Shared Role Assignment Helper (All Players + Per-Language Role) ---
async def assign_user_roles(interaction: discord.Interaction, lang_code: str, reason: str) -> str:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return ""

    guild = interaction.guild
    member = interaction.user
    notes = []

    # 1. Assign "All Players" unlock role
    unlock_role = discord.utils.get(guild.roles, name=UNLOCK_ROLE_NAME)
    if unlock_role:
        if unlock_role not in member.roles:
            try:
                await member.add_roles(unlock_role, reason=reason)
                notes.append(f"🔓 You received the **{unlock_role.name}** role and can now access the server!")
            except discord.Forbidden:
                notes.append(f"⚠️ Could not assign **{unlock_role.name}** (check my role position & Manage Roles permission).")
        else:
            notes.append(f"✅ You already have the **{unlock_role.name}** role.")

    # 2. Assign per-language role (and remove any previous language roles)
    clean_lang_name = LANG_ROLE_NAME_MAP.get(lang_code)
    flagged_lang_name = LANG_NAME_MAP.get(lang_code)
    if clean_lang_name:
        target_role = None
        for r in guild.roles:
            if r.name.lower() in (clean_lang_name.lower(), (flagged_lang_name or "").lower()):
                target_role = r
                break

        # Auto-create the language role if it doesn't exist yet
        if target_role is None:
            try:
                target_role = await guild.create_role(
                    name=clean_lang_name,
                    reason="Auto-created language role for translator bot",
                )
            except discord.Forbidden:
                notes.append(f"⚠️ Could not create the **{clean_lang_name}** role (missing Manage Roles permission).")
                return ("\n" + "\n".join(notes)) if notes else ""

        # Remove old language roles so the member only sees their chosen language channel(s)
        roles_to_remove = [
            r for r in member.roles
            if r.id != target_role.id and r.name.lower() in ALL_LANG_ROLE_NAMES_LOWER
        ]
        if roles_to_remove:
            try:
                await member.remove_roles(*roles_to_remove, reason="Changed preferred language")
            except discord.Forbidden:
                pass

        if target_role not in member.roles:
            try:
                await member.add_roles(target_role, reason=reason)
                notes.append(f"🏷️ Language role assigned: **{target_role.name}**")
            except discord.Forbidden:
                notes.append(f"⚠️ Could not assign **{target_role.name}** (make sure my bot role is above it).")
        else:
            notes.append(f"🏷️ Language role kept: **{target_role.name}**")

    return ("\n" + "\n".join(notes)) if notes else ""


# --- One-Click Language Dropdown Menu (Persistent) ---
class LanguageSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label=label.split(" ", 1)[1],  # Full language name
                emoji=label.split(" ", 1)[0],  # Flag emoji
                value=code,
            )
            for label, code in LANGUAGES
        ]
        super().__init__(
            placeholder="🌍 Click here to choose your preferred language...",
            min_values=1,
            max_values=1,
            options=options[:25],
            custom_id="persistent_lang_select",
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        selected_code = self.values[0]
        user_id = str(interaction.user.id)
        db["users"][user_id] = selected_code
        save_data(db)

        lang_label = LANG_NAME_MAP.get(selected_code, selected_code)
        role_note = await assign_user_roles(interaction, selected_code, "Selected preferred language via dropdown")

        await interaction.followup.send(
            f"✅ Your preferred language has been set to **{lang_label}**!{role_note}",
            ephemeral=True,
        )


class LanguageView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)  # Never expires
        self.add_item(LanguageSelect())


# --- Bot Setup ---
intents = discord.Intents.default()
intents.message_content = True
intents.members = True  # Required for on_member_join

bot = commands.Bot(command_prefix="!", intents=intents)
webhook_cache = {}


async def get_webhook(channel: discord.TextChannel) -> discord.Webhook:
    if channel.id in webhook_cache:
        return webhook_cache[channel.id]
    webhooks = await channel.webhooks()
    for wh in webhooks:
        if wh.name == "AutoTranslatorBot":
            webhook_cache[channel.id] = wh
            return wh
    wh = await channel.create_webhook(name="AutoTranslatorBot")
    webhook_cache[channel.id] = wh
    return wh


def translate_text(text: str, target_lang: str, source_hint: str = None, force_bridge: bool = False):
    """
    Translates text into target_lang with caching, throttling, and MyMemory fallback.
    When force_bridge=True (for linked channels), bypasses langdetect skips on short words
    when the source channel language differs from the target channel language.
    """
    global last_request_time
    clean_text = text.strip()
    if not clean_text:
        return None, None
    if not force_bridge and len(clean_text) < 2:
        return None, None

    gt_target = normalize_gt_code(target_lang)
    gt_source_hint = normalize_gt_code(source_hint) if source_hint else None
    cache_key = (clean_text.lower(), gt_target)

    # 1. Return instantly from cache if seen before
    with translate_lock:
        if cache_key in TRANSLATION_CACHE:
            return TRANSLATION_CACHE[cache_key]

    detected = gt_source_hint
    if not force_bridge:
        try:
            detected = detect(clean_text)
        except Exception:
            return None, None

        if detected == "zh-cn":
            detected = "zh-CN"
        elif detected == "zh-tw":
            detected = "zh-TW"

        if detected == gt_target or detected.startswith(gt_target):
            return None, detected
    else:
        # In bridge mode, skip translation only if source and target channels share the same base language
        if gt_source_hint and gt_source_hint == gt_target:
            return clean_text, gt_source_hint
        try:
            d = detect(clean_text)
            if d == "zh-cn":
                d = "zh-CN"
            elif d == "zh-tw":
                d = "zh-TW"
            detected = d
        except Exception:
            detected = gt_source_hint or "auto"

    # 2. Thread-safe gentle throttle (at least 0.5s between API requests)
    with translate_lock:
        elapsed = time.time() - last_request_time
        if elapsed < 0.5:
            time.sleep(0.5 - elapsed)
        last_request_time = time.time()

    translated = None

    # 3. Try GoogleTranslator first
    try:
        translated = GoogleTranslator(source="auto", target=gt_target).translate(clean_text)
    except Exception as e:
        print(f"GoogleTranslator rate-limited/error: {e}")

    # 4. Fallback to MyMemoryTranslator if Google fails
    if not translated:
        try:
            src_code = source_hint if (force_bridge and source_hint) else detected
            if src_code and src_code != "auto":
                src = normalize_mymemory_code(src_code)
                tgt = normalize_mymemory_code(target_lang)
                translated = MyMemoryTranslator(source=src, target=tgt).translate(clean_text)
        except Exception as e:
            print(f"MyMemory fallback error: {e}")
            return None, detected

    # Save to cache
    if translated:
        with translate_lock:
            if len(TRANSLATION_CACHE) >= MAX_CACHE_SIZE:
                TRANSLATION_CACHE.clear()
            TRANSLATION_CACHE[cache_key] = (translated, detected)

    return translated, detected


# --- Cross-Channel Bridge Relay ---
async def relay_linked_message(message: discord.Message, source_lang: str, group_channels: dict):
    content = message.content.strip()
    attachment_urls = [att.url for att in message.attachments]

    # Nothing to relay if no text and no attachments
    if not content and not attachment_urls:
        return

    # Check if this message is replying to another message
    ref_record = None
    fallback_ref_author = None
    fallback_ref_text = None
    if message.reference and message.reference.message_id:
        ref_id = message.reference.message_id
        ref_record = BRIDGE_MESSAGE_MAP.get(ref_id)
        if not ref_record:
            # Message was sent before bot restarted; try fetching it for a quote
            try:
                ref_msg = message.reference.resolved
                if not isinstance(ref_msg, discord.Message):
                    ref_msg = await message.channel.fetch_message(ref_id)
                fallback_ref_author = ref_msg.author.display_name
                fallback_ref_text = ref_msg.content.strip() or "(attachment)"
            except Exception:
                pass

    # Prepare bridge record for future replies to this message
    record = {
        "author": message.author.display_name,
        "original_text": content or "(attachment)",
        "source_lang": source_lang,
        "copies": {
            str(message.channel.id): {
                "message_id": message.id,
                "text": content or "(attachment)",
                "jump_url": message.jump_url,
            }
        },
    }
    tracked_ids = [message.id]
    safe_name = message.author.display_name[:80]
    avatar_url = message.author.display_avatar.url
    is_bare_url = content.startswith(("http://", "https://")) and " " not in content

    for target_ch_id, target_lang in list(group_channels.items()):
        if target_ch_id == str(message.channel.id):
            continue

        target_channel = message.guild.get_channel(int(target_ch_id))
        if not isinstance(target_channel, discord.TextChannel):
            continue

        # 1. Translate body text (unless empty or bare URL)
        body_text = content
        if content and not is_bare_url:
            translated, _ = await asyncio.to_thread(
                translate_text, content, target_lang, source_lang, True
            )
            if translated:
                body_text = translated

        # 2. Build quoted reply header if applicable
        quote_header = ""
        if ref_record:
            target_copy = ref_record["copies"].get(target_ch_id)
            if target_copy:
                snippet = target_copy["text"].replace("\n", " ")[:80]
                if len(target_copy["text"]) > 80:
                    snippet += "…"
                quote_header = f"> ↩️ **{ref_record['author']}** ([jump]({target_copy['jump_url']})): {snippet}\n"
            else:
                snippet_src = ref_record["original_text"].replace("\n", " ")[:80]
                quote_header = f"> ↩️ **{ref_record['author']}:** {snippet_src}\n"
        elif fallback_ref_author:
            snippet_text = fallback_ref_text
            if snippet_text != "(attachment)":
                tr_snip, _ = await asyncio.to_thread(
                    translate_text, snippet_text[:120], target_lang, source_lang, True
                )
                if tr_snip:
                    snippet_text = tr_snip
            snippet_clean = snippet_text.replace("\n", " ")[:80]
            if len(snippet_text) > 80:
                snippet_clean += "…"
            quote_header = f"> ↩️ **{fallback_ref_author}:** {snippet_clean}\n"

        # 3. Assemble final message with attachments
        parts = []
        if quote_header:
            parts.append(quote_header.rstrip("\n"))
        if body_text:
            parts.append(body_text)
        if attachment_urls:
            parts.append("\n".join(attachment_urls))

        final_content = "\n".join(parts)[:2000]
        if not final_content:
            continue

        # 4. Send via webhook & record mirrored message ID for future replies
        try:
            wh = await get_webhook(target_channel)
            sent_msg = await wh.send(
                content=final_content,
                username=safe_name,
                avatar_url=avatar_url,
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
            record["copies"][target_ch_id] = {
                "message_id": sent_msg.id,
                "text": body_text or "(attachment)",
                "jump_url": sent_msg.jump_url,
            }
            tracked_ids.append(sent_msg.id)
        except Exception as e:
            print(f"Bridge webhook error in #{target_channel.name}: {e}")

    store_bridge_record(record, tracked_ids)


# --- Events ---
@bot.event
async def on_ready():
    bot.add_view(LanguageView())  # Keeps existing dropdowns working after restarts
    await bot.tree.sync()
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    print("Slash commands, context menus, and persistent views synced.")


@bot.event
async def on_member_join(member: discord.Member):
    guild_id = str(member.guild.id)
    welcome_ch_id = db["welcome_channel"].get(guild_id)

    prompt_text = (
        f"Welcome to **{member.guild.name}**, {member.mention}! 🎉\n"
        f"Tap the menu below to pick your preferred language and unlock the server:"
    )

    view = LanguageView()

    if welcome_ch_id:
        channel = member.guild.get_channel(int(welcome_ch_id))
        if channel:
            try:
                await channel.send(prompt_text, view=view)
                return
            except discord.Forbidden:
                pass

    # Fallback: DM the new member
    try:
        await member.send(prompt_text, view=view)
    except discord.Forbidden:
        pass


@bot.event
async def on_message(message: discord.Message):
    # Ignore bots and webhooks to prevent infinite translation loops
    if message.author.bot or message.webhook_id or not message.guild:
        return

    guild_id = str(message.guild.id)
    ch_id = str(message.channel.id)

    # 1. Check if this channel is part of a multi-channel translation bridge
    group_name, source_lang, group_channels = find_channel_link(guild_id, ch_id)
    if group_name and len(group_channels) > 1:
        await relay_linked_message(message, source_lang, group_channels)
        await bot.process_commands(message)
        return

    # 2. Otherwise, check single-channel inline auto-translation
    if not message.content:
        return

    stripped = message.content.strip()
    if len(stripped) < 4 or stripped.startswith(("http://", "https://")):
        await bot.process_commands(message)
        return

    target_lang = db["channels"].get(ch_id)
    if target_lang:
        translated, detected = await asyncio.to_thread(translate_text, stripped, target_lang)

        if translated and translated.strip().lower() != stripped.lower():
            lang_label = LANG_NAME_MAP.get(target_lang, target_lang)
            footer = f"\n-# 🌐 Translated from `{detected}` → {lang_label}"
            max_len = 2000 - len(footer)
            final_text = translated[:max_len] + footer

            try:
                wh = await get_webhook(message.channel)
                safe_name = message.author.display_name[:80]
                await wh.send(
                    content=final_text,
                    username=safe_name,
                    avatar_url=message.author.display_avatar.url,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception as e:
                print(f"Webhook error: {e}")

    await bot.process_commands(message)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    if not payload.guild_id or payload.member is None or payload.member.bot:
        return

    emoji = str(payload.emoji)
    target_code = FLAG_TO_LANG.get(emoji)
    if not target_code:
        return

    channel = bot.get_channel(payload.channel_id)
    if not channel:
        return

    try:
        message = await channel.fetch_message(payload.message_id)
    except (discord.NotFound, discord.Forbidden):
        return

    if not message.content:
        return

    translated, detected = await asyncio.to_thread(translate_text, message.content, target_code)
    if not translated:
        return

    target_name = LANG_NAME_MAP.get(target_code, target_code)
    embed = discord.Embed(
        description=translated,
        color=discord.Color.blurple(),
    )
    embed.set_author(
        name=message.author.display_name,
        icon_url=message.author.display_avatar.url,
    )
    embed.add_field(
        name="Original Message",
        value=f"[Jump to message]({message.jump_url})",
        inline=False,
    )
    embed.set_footer(text=f"Translated from {detected} → {target_name}")

    try:
        await payload.member.send(embed=embed)
    except discord.Forbidden:
        pass


# --- Context Menu (Right-Click / Long-Press → Apps → Translate Message) ---
@bot.tree.context_menu(name="Translate Message")
async def translate_context_menu(interaction: discord.Interaction, message: discord.Message):
    if not message.content:
        await interaction.response.send_message(
            "That message has no text to translate.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    user_id = str(interaction.user.id)
    target_code = db["users"].get(user_id, "en")
    target_name = LANG_NAME_MAP.get(target_code, target_code)

    translated, detected = await asyncio.to_thread(translate_text, message.content, target_code)

    if not translated:
        await interaction.followup.send(
            f"This message is already in **{target_name}** (or its language couldn't be detected).",
            ephemeral=True,
        )
        return

    embed = discord.Embed(
        description=translated,
        color=discord.Color.blurple(),
    )
    embed.set_author(
        name=message.author.display_name,
        icon_url=message.author.display_avatar.url,
    )
    embed.set_footer(text=f"Translated from {detected} → {target_name}")

    await interaction.followup.send(embed=embed, ephemeral=True)


# --- Slash Commands ---
LANG_CHOICES = [
    app_commands.Choice(name=label, value=code) for label, code in LANGUAGES
]


@bot.tree.command(name="langpanel", description="Post a permanent clickable language picker menu")
@app_commands.checks.has_permissions(manage_guild=True)
async def langpanel(interaction: discord.Interaction):
    await interaction.response.send_message(
        "🌍 **Select your preferred language below:**\n"
        "*(Choosing a language assigns your language role and unlocks the server — only you will see the confirmation.)*",
        view=LanguageView(),
    )


@bot.tree.command(name="setlang", description="Choose your preferred language")
@app_commands.describe(language="Pick your preferred language from the list")
@app_commands.choices(language=LANG_CHOICES)
async def setlang(interaction: discord.Interaction, language: app_commands.Choice[str]):
    await interaction.response.defer(ephemeral=True)
    user_id = str(interaction.user.id)
    db["users"][user_id] = language.value
    save_data(db)

    role_note = await assign_user_roles(interaction, language.value, "Selected preferred language via /setlang")

    await interaction.followup.send(
        f"✅ Your preferred language has been set to **{language.name}**!{role_note}",
        ephemeral=True,
    )


@bot.tree.command(name="linkchannel", description="Link this channel into a real-time multi-language bridge group")
@app_commands.describe(
    group="Name of the sync group (e.g. general, announcements, war-room)",
    language="The language used in this channel",
)
@app_commands.choices(language=LANG_CHOICES)
@app_commands.checks.has_permissions(manage_channels=True)
async def linkchannel(interaction: discord.Interaction, group: str, language: app_commands.Choice[str]):
    guild_id = str(interaction.guild_id)
    ch_id = str(interaction.channel_id)
    group_key = group.strip().lower()

    if not group_key:
        await interaction.response.send_message("Please provide a valid group name.", ephemeral=True)
        return

    guild_links = db["links"].setdefault(guild_id, {})

    # Remove this channel from any previous group first
    for g_name in list(guild_links.keys()):
        if ch_id in guild_links[g_name]:
            del guild_links[g_name][ch_id]
            if not guild_links[g_name]:
                del guild_links[g_name]

    group_map = guild_links.setdefault(group_key, {})
    group_map[ch_id] = language.value
    save_data(db)

    members_list = []
    for cid, lcode in group_map.items():
        ch = interaction.guild.get_channel(int(cid))
        ch_mention = ch.mention if ch else f"<#{cid}>"
        members_list.append(f"• {ch_mention} → **{LANG_NAME_MAP.get(lcode, lcode)}**")

    await interaction.response.send_message(
        f"🔗 Linked {interaction.channel.mention} to group **`{group_key}`** as **{language.name}**!\n"
        f"**Channels in `{group_key}`:**\n" + "\n".join(members_list)
    )


@bot.tree.command(name="unlinkchannel", description="Remove this channel from its multi-language bridge group")
@app_commands.checks.has_permissions(manage_channels=True)
async def unlinkchannel(interaction: discord.Interaction):
    guild_id = str(interaction.guild_id)
    ch_id = str(interaction.channel_id)
    guild_links = db["links"].get(guild_id, {})

    removed_from = None
    for g_name in list(guild_links.keys()):
        if ch_id in guild_links[g_name]:
            del guild_links[g_name][ch_id]
            removed_from = g_name
            if not guild_links[g_name]:
                del guild_links[g_name]
            break

    if removed_from:
        save_data(db)
        await interaction.response.send_message(
            f"🔓 Unlinked {interaction.channel.mention} from group **`{removed_from}`**."
        )
    else:
        await interaction.response.send_message(
            "This channel is not currently linked to any bridge group.", ephemeral=True
        )


@bot.tree.command(name="listlinks", description="Show all linked multi-language channel groups in this server")
@app_commands.checks.has_permissions(manage_channels=True)
async def listlinks(interaction: discord.Interaction):
    guild_id = str(interaction.guild_id)
    guild_links = db["links"].get(guild_id, {})

    if not guild_links:
        await interaction.response.send_message("No linked channel groups are set up yet.", ephemeral=True)
        return

    lines = []
    for g_name, ch_map in guild_links.items():
        lines.append(f"**Group `{g_name}`:**")
        for cid, lcode in ch_map.items():
            ch = interaction.guild.get_channel(int(cid))
            ch_mention = ch.mention if ch else f"<#{cid}>"
            lines.append(f"• {ch_mention} → {LANG_NAME_MAP.get(lcode, lcode)}")

    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="autotranslate", description="Auto-translate this channel inline to a target language")
@app_commands.describe(language="Target language for this channel")
@app_commands.choices(language=LANG_CHOICES)
@app_commands.checks.has_permissions(manage_channels=True)
async def autotranslate(interaction: discord.Interaction, language: app_commands.Choice[str]):
    ch_id = str(interaction.channel_id)
    db["channels"][ch_id] = language.value
    save_data(db)
    await interaction.response.send_message(
        f"🌐 Inline auto-translation enabled in {interaction.channel.mention} → **{language.name}**."
    )


@bot.tree.command(name="stoptranslate", description="Disable inline auto-translation in this channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def stoptranslate(interaction: discord.Interaction):
    ch_id = str(interaction.channel_id)
    if ch_id in db["channels"]:
        del db["channels"][ch_id]
        save_data(db)
        await interaction.response.send_message(
            f"🛑 Inline auto-translation disabled in {interaction.channel.mention}."
        )
    else:
        await interaction.response.send_message(
            "Inline auto-translation is not currently active in this channel.", ephemeral=True
        )


@bot.tree.command(name="setwelcome", description="Set the channel where new members get the welcome language menu")
@app_commands.checks.has_permissions(manage_guild=True)
async def setwelcome(interaction: discord.Interaction, channel: discord.TextChannel):
    guild_id = str(interaction.guild_id)
    db["welcome_channel"][guild_id] = str(channel.id)
    save_data(db)
    await interaction.response.send_message(
        f"👋 New member language menus will now be sent in {channel.mention}."
    )


@bot.tree.command(name="tr", description="Quickly translate any text on demand")
@app_commands.describe(text="Text to translate", language="Target language (defaults to your saved language)")
@app_commands.choices(language=LANG_CHOICES)
async def tr(
    interaction: discord.Interaction,
    text: str,
    language: app_commands.Choice[str] = None,
):
    await interaction.response.defer(ephemeral=True)
    target_code = language.value if language else db["users"].get(str(interaction.user.id), "en")
    target_name = LANG_NAME_MAP.get(target_code, target_code)

    translated, detected = await asyncio.to_thread(translate_text, text, target_code)
    if not translated:
        await interaction.followup.send(f"Already in **{target_name}** (or could not detect language).")
    else:
        await interaction.followup.send(f"**[{detected} → {target_name}]**\n{translated}")


if __name__ == "__main__":
    if not TOKEN:
        raise ValueError("DISCORD_TOKEN environment variable is missing!")
    bot.run(TOKEN)
