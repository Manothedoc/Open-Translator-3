import os
import json
import asyncio
import discord
from discord import app_commands
from discord.ext import commands
from deep_translator import GoogleTranslator
from langdetect import detect, DetectorFactory
from dotenv import load_dotenv

# Ensure consistent language detection results
DetectorFactory.seed = 0
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
DATA_FILE = "settings.json"

# Supported languages: (Display Label with Flag, Google Translate code)
LANGUAGES = [
    ("🇺🇸 English", "en"),
    ("🇪🇸 Spanish", "es"),
    ("🇫🇷 French", "fr"),
    ("🇩🇪 German", "de"),
    ("🇵🇹 Portuguese", "pt"),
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
    try:
        detected = detect(text)
    except Exception:
        return None, None

    # Map Chinese detection variants to GoogleTranslator codes
    if detected == "zh-cn":
        detected = "zh-CN"
    elif detected == "zh-tw":
        detected = "zh-TW"

    if detected == target_lang or detected.startswith(target_lang):
        return None, detected

    try:
        translated = GoogleTranslator(source="auto", target=target_lang).translate(text)
        return translated, detected
    except Exception as e:
        print(f"Translation error: {e}")
        return None, detected

# --- Events ---
@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    print("Slash commands synced.")

@bot.event
async def on_member_join(member: discord.Member):
    guild_id = str(member.guild.id)
    welcome_ch_id = db["welcome_channel"].get(guild_id)

    prompt_text = (
        f"Welcome to **{member.guild.name}**, {member.mention}! 🎉\n"
        f"Please set your preferred language using **`/setlang`** so our translator knows which language you prefer!"
    )

    # Try sending in the configured welcome channel first
    if welcome_ch_id:
        channel = member.guild.get_channel(int(welcome_ch_id))
        if channel:
            try:
                await channel.send(prompt_text)
                return
            except discord.Forbidden:
                pass

    # Fallback: DM the new member
    try:
        await member.send(prompt_text)
    except discord.Forbidden:
        pass

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild or not message.content:
        return

    ch_id = str(message.channel.id)
    target_lang = db["channels"].get(ch_id)

    if target_lang:
        # Run blocking translation in a thread
        translated, detected = await asyncio.to_thread(translate_text, message.content, target_lang)

        if translated and translated.strip().lower() != message.content.strip().lower():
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

# --- Slash Commands ---
LANG_CHOICES = [
    app_commands.Choice(name=label, value=code) for label, code in LANGUAGES
]

@bot.tree.command(name="setlang", description="Choose your preferred language")
@app_commands.describe(language="Pick your preferred language from the list")
@app_commands.choices(language=LANG_CHOICES)
async def setlang(interaction: discord.Interaction, language: app_commands.Choice[str]):
    user_id = str(interaction.user.id)
    db["users"][user_id] = language.value
    save_data(db)
    await interaction.response.send_message(
        f"✅ Your preferred language has been set to **{language.name}**.",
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

@bot.tree.command(name="setwelcome", description="Set the channel where new members get the /setlang welcome prompt")
@app_commands.checks.has_permissions(manage_guild=True)
async def setwelcome(interaction: discord.Interaction, channel: discord.TextChannel):
    guild_id = str(interaction.guild_id)
    db["welcome_channel"][guild_id] = str(channel.id)
    save_data(db)
    await interaction.response.send_message(
        f"👋 New member language prompts will now be sent in {channel.mention}."
    )

@bot.tree.command(name="tr", description="Quickly translate any text on demand")
@app_commands.describe(text="Text to translate", language="Target language (defaults to your saved /setlang)")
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
