import os
import json
import time
import asyncio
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

# In-memory cache & rate-limit pacing
TRANSLATION_CACHE = {}
MAX_CACHE_SIZE = 500
last_request_time = 0.0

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
FLAG_TO_LANG = {label.split(" ", 1)[0]: code for label, code in LANGUAGES}

# Map unique UI values to Google Translate API codes
def normalize_gt_code(code: str) -> str:
    if code in ("pt-BR", "pt-PT"):
        return "pt"
    return code

# Map codes for MyMemory fallback (uses ISO codes)
def normalize_mymemory_code(code: str) -> str:
    mapping = {
        "pt-BR": "pt-BR",
        "pt-PT": "pt-PT",
        "zh-CN": "zh-CN",
        "zh-TW": "zh-TW",
    }
    return mapping.get(code, code)

# --- Data Persistence ---
def load_data():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"channels": {}, "users": {}, "welcome_channel": {}}

def save_data(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

db = load_data()

# --- Shared Role Assignment Helper ---
async def assign_unlock_role(interaction: discord.Interaction, reason: str) -> str:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return ""
    role = discord.utils.get(interaction.guild.roles, name=UNLOCK_ROLE_NAME)
    if not role:
        return ""
    if role in interaction.user.roles:
        return f"\n✅ You already have the **{role.name}** role."
    try:
        await interaction.user.add_roles(role, reason=reason)
        return f"\n🔓 You have been given the **{role.name}** role and can now access the server!"
    except discord.Forbidden:
        return f"\n⚠️ I couldn't assign the **{role.name}** role (check my role position and Manage Roles permission)."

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
        selected_code = self.values[0]
        user_id = str(interaction.user.id)
        db["users"][user_id] = selected_code
        save_data(db)

        lang_label = LANG_NAME_MAP.get(selected_code, selected_code)
        role_note = await assign_unlock_role(interaction, "Selected preferred language via dropdown")

        await interaction.response.send_message(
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

def translate_text(text: str, target_lang: str):
    global last_request_time
    clean_text = text.strip()
    if not clean_text or len(clean_text) < 2:
        return None, None

    gt_target = normalize_gt_code(target_lang)
    cache_key = (clean_text.lower(), gt_target)

    # 1. Return instantly from cache if seen before
    if cache_key in TRANSLATION_CACHE:
        return TRANSLATION_CACHE[cache_key]

    try:
        detected = detect(clean_text)
    except Exception:
        return None, None

    # Map Chinese detection variants to GoogleTranslator codes
    if detected == "zh-cn":
        detected = "zh-CN"
    elif detected == "zh-tw":
        detected = "zh-TW"

    if detected == gt_target or detected.startswith(gt_target):
        return None, detected

    # 2. Gentle throttle (at least 0.5s between API requests)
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
            src = normalize_mymemory_code(detected)
            tgt = normalize_mymemory_code(target_lang)
            translated = MyMemoryTranslator(source=src, target=tgt).translate(clean_text)
        except Exception as e:
            print(f"MyMemory fallback error: {e}")
            return None, detected

    # Save to cache
    if len(TRANSLATION_CACHE) >= MAX_CACHE_SIZE:
        TRANSLATION_CACHE.clear()
    TRANSLATION_CACHE[cache_key] = (translated, detected)

    return translated, detected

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
    if message.author.bot or not message.guild or not message.content:
        return

    # Skip very short messages and bare links to reduce unnecessary API calls
    stripped = message.content.strip()
    if len(stripped) < 4 or stripped.startswith(("http://", "https://")):
        await bot.process_commands(message)
        return

    ch_id = str(message.channel.id)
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
        "*(Choosing a language unlocks the server — only you will see the confirmation message.)*",
        view=LanguageView(),
    )

@bot.tree.command(name="setlang", description="Choose your preferred language")
@app_commands.describe(language="Pick your preferred language from the list")
@app_commands.choices(language=LANG_CHOICES)
async def setlang(interaction: discord.Interaction, language: app_commands.Choice[str]):
    user_id = str(interaction.user.id)
    db["users"][user_id] = language.value
    save_data(db)

    role_note = await assign_unlock_role(interaction, "Selected preferred language via /setlang")

    await interaction.response.send_message(
        f"✅ Your preferred language has been set to **{language.name}**!{role_note}",
        ephemeral=True,
    )

@bot.tree.command(name="autotranslate", description="Auto-translate this channel to a target language")
@app_commands.describe(language="Target language for this channel")
@app_commands.choices(language=LANG_CHOICES)
@app_commands.checks.has_permissions(manage_channels=True)
async def autotranslate(interaction: discord.Interaction, language: app_commands.Choice[str]):
    ch_id = str(interaction.channel_id)
    db["channels"][ch_id] = language.value
    save_data(db)
    await interaction.response.send_message(
        f"🌐 Auto-translation enabled in {interaction.channel.mention} → **{language.name}**."
    )

@bot.tree.command(name="stoptranslate", description="Disable auto-translation in this channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def stoptranslate(interaction: discord.Interaction):
    ch_id = str(interaction.channel_id)
    if ch_id in db["channels"]:
        del db["channels"][ch_id]
        save_data(db)
        await interaction.response.send_message(
            f"🛑 Auto-translation disabled in {interaction.channel.mention}."
        )
    else:
        await interaction.response.send_message(
            "Auto-translation is not currently active in this channel.", ephemeral=True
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
