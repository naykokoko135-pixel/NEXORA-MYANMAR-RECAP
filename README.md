# NEXORA Studio — website + automatic recap platform

A login-protected website at **`/studio/`** with a persistent background automation engine, running inside the same Render service as the Telegram bot
(`uvicorn bot:web_app`). All existing bot commands are unchanged; `/studio` (owner chat only) reports studio status.

**How it is wired:** the studio (`studio/`) is an aiohttp app bound to loopback inside the bot process; `studio/fastapi_mount.py` proxies `/studio/*`
and `/api/*` to it. If the studio ever fails to start, the bot keeps running and `/studio` answers 503. The studio's own template helpers live in
`studio/base/` so no production module is modified.

**Pipeline (per platform, independent queues):** research -> script -> voice -> SRT -> assets -> timeline -> render -> QC -> publish -> notify.
YouTube/Facebook target 25 min (20–30 min, 16:9), TikTok 4-7 min (9:16, CTA to the YouTube/Facebook links). Distinct title and category per platform per day,
Indian titles excluded, idempotent jobs, state persisted in SQLite under `DATA_DIR` (queued/running work resumes after a restart).

## Setup on Render
1. Environment: set `NEXORA_ADMIN_PASSWORD` (12+ chars), `TELEGRAM_CHAT_ID`, and `OPENAI_API_KEY` and/or `GEMINI_API_KEY` (OpenAI is primary, Gemini the automatic fallback).
   See `.env.example` for every variable.
2. Open `https://<your-service>.onrender.com/studio/`, sign in, go to **Automation** and press **Start Auto Mode** (or **Run now**).
3. Free plan: the instance sleeps when idle. Add repository secrets `STUDIO_URL` and `NEXORA_CRON_TOKEN` (same value as on Render); the workflow
   `Studio scheduler tick` then wakes it every ~10 minutes so the daily schedule (Asia/Bangkok) fires.

## Honest limits
- **Storage:** Render Free has an ephemeral disk; projects and job history are lost when the instance is rebuilt. Use a paid plan with a persistent disk and set `DATA_DIR`. The dashboard warns about this.
- **Rendering:** 25-minute videos need sustained CPU time; Render Free may take hours and has ephemeral storage; the Settings page shows what this host can render. TikTok-length videos are feasible on small hosts.
- **Voice:** Burmese narration uses Edge TTS (needs internet). An eSpeak fallback exists but is low quality and labelled as such. Reference voice upload stores a profile; real cloning needs a GPU host (`VOICE_GPU_URL`); the UI says so.
- **Visuals:** only authorised sources (Wikimedia Commons, Internet Archive, Europeana public domain, user uploads) with license checks. No DRM bypass, no streaming-service footage.
- **Publishing:** YouTube/Facebook only through official APIs (`AUTO_UPLOAD=1` + credentials), and "published" is reported only after the platform confirms; TikTok is always a draft.

## Tests
```bash
python -m unittest discover          # production suite (520 tests)
python -m pytest studio_tests -q     # studio suite (34 tests)
python serve_acceptance.py --platform tiktok            # live end-to-end run (needs internet + AI key)
python serve_acceptance.py --offline-fixture            # sandbox run: research/script text come from a labelled fixture; the rest is real
```
API reference: `studio/API.md`.

---

# NEXORA Myanmar Recap Bot — Free Template Build

A free Telegram bot for Burmese recap-writing worksheets and English subtitle SRT export.

## Commands
- `/start`, `/status`, `/chatid`, `/help`
- `/create <topic>` — create a recap worksheet using the selected presets
- `/research <movie title>` — create a source-tracking research worksheet before writing
- `/auto <movie title>` — search public Wikipedia article summaries and source links without an API key
- `/draft <movie title>` followed by a new line of your checked research notes — create a chapter-by-chapter draft worksheet
- `/draft3 <movie title>` — create three YouTube planning worksheets using the latest matching `/auto` result, or supply checked notes on following lines
- `/allplatforms <title>` — show explicit three-part duration plans for YouTube, Facebook, and TikTok
- `/voiceover <movie title>` followed by checked notes — export one combined Burmese voice-over draft as a `.txt` file\n- `/voiceover3 <movie title>` followed by checked notes — export three separate part files as `.txt` downloads
- `/platform youtube|tiktok|facebook` — select the publishing platform
- `/duration <minutes>` — choose a duration valid for the selected platform
- `/settings` — show the current user's selections
- `/mode free|ai` — choose the free worksheet or configured AI-script mode
- `/srt` — convert creator-supplied, timestamped English subtitle lines into an SRT file; validates timestamp ranges and ordering but does not translate text automatically\n- `/srtmy` — split a supplied Burmese narration script into estimated-time Burmese SRT captions\n- `/tts <preset>` — create a Burmese MP3 using a selected delivery-style preset
- `/voices` — list Burmese voice identities and delivery-style presets
- `/tts-local` followed by Burmese text on the next line — experimental local MyanmarTTS WAV (requires optional dependencies and explicit host enablement)
- `/ttssrt <preset>` — create an MP3 and word-boundary-timed Burmese SRT together
- `/voicedemo <preset>` — audition an existing Burmese Edge TTS delivery style
- `/tts_design <voice_name>` followed by Burmese text — create a fictional synthetic voice WAV (optional compatible host only)
- `/scenedesign` followed by `[ai:story_female]` scene headers and Burmese text — create separate fictional AI voice WAV files per scene (optional compatible GPU host only)

## Optional OpenAI script drafting

The optional `/aiscript <title>` command drafts Burmese narration from creator-supplied verified research notes. Put the notes on the next line in the same Telegram message (80–3,500 characters). It does not research or verify plot facts, and it must not invent events absent from the notes.

To enable it, the account owner/parent must create and manage an OpenAI API project/key and set `OPENAI_API_KEY` in Render Environment. Never paste the key into Telegram, GitHub, or ChatGPT. `OPENAI_MODEL` defaults to `gpt-4.1-mini`. The request is bounded to 1,800 output tokens, has no automatic retry, and reports quota/auth errors without exposing provider response bodies. API usage may incur charges; configure a low project spending limit and monitor usage before enabling. Removing the Render variable disables the feature. `/create` remains the free worksheet builder.

When `GEMINI_API_KEY` is configured in Render, Gemini is used as a fallback only when the OpenAI request returns a quota/limit error. Other OpenAI errors do not trigger fallback, and the bot does not retry a failed request. `/status` reports whether each provider is configured without exposing keys. Keep both keys private. API usage may incur charges; review each provider's current terms and billing controls before enabling.

## AI script provider selection

Set `NEXORA_SCRIPT_PROVIDER=auto` (default) to prefer Gemini when `GEMINI_API_KEY` is configured and paid AI is explicitly enabled; otherwise NEXORA uses OpenAI. Set it to `gemini` or `openai` to force one provider. NEXORA does not silently call a second paid provider after the selected provider fails, avoiding unexpected duplicate charges. `/status` reports the selected provider and model. Gemini API access is separate from the Gemini app subscription.

## Burmese synopsis translation fallback

When the owner has configured `GEMINI_API_KEY` and explicitly enabled `NEXORA_ALLOW_PAID_AI=1`, NEXORA tries Gemini API first for synopsis translation, using a translation-only prompt and a Myanmar-script quality check. If Gemini is unavailable or returns unusable text, the existing keyless and optional configured translation providers remain as fallbacks. Gemini API usage is separate from a Gemini app subscription and may be billable; keep paid AI disabled unless the owner has reviewed API billing and quota settings.


When free-only synopsis preview translation is needed, NEXORA tries these providers in order:

1. Google Translate's unofficial no-key endpoint (best-effort; it can throttle or change).
2. MyMemory's no-key EN→MY API. Requests are split to stay below its documented 500-byte input limit. Set `MYMEMORY_EMAIL` in Render Environment only if you want to provide a contact email for the provider's higher published daily quota; it is optional and is not a guarantee of availability.
3. LibreTranslate, only when `NEXORA_LIBRETRANSLATE_URL` is configured. This should be an endpoint you trust or self-host. Set `NEXORA_LIBRETRANSLATE_API_KEY` only if that endpoint requires it. The hosted LibreTranslate service may require a paid key; self-hosting is the free/open-source route.
4. Microsoft Translator, only when `AZURE_TRANSLATOR_KEY` is configured. Set `AZURE_TRANSLATOR_REGION` when required by the Azure resource. Microsoft offers an F0 free tier subject to its current eligibility, region, and quota terms; it is not an unlimited anonymous API.
5. Google Cloud Translation, only when `GOOGLE_CLOUD_TRANSLATE_API_KEY` is configured. This requires a Google Cloud project and billing configuration; any free monthly allowance is subject to current Google Cloud terms and can incur charges after the allowance.

All keys and endpoint settings belong in Render Environment, never in GitHub source, Telegram messages, or ChatGPT. Optional providers are skipped unless configured. NEXORA checks that each provider actually returns Myanmar-script text before accepting it, records safe provider/error-class diagnostics without exposing secrets, and fails closed if every provider fails. It does not fabricate plot facts. A successful translation still creates only a short catalogue-synopsis preview, not an episode-by-episode or 25-minute full recap.

Public Lingva mirrors and random public translation proxies are intentionally not enabled as defaults: they are unofficial, unstable, and would send synopsis text to an unverified third party. Apertium is not enabled as an English→Burmese fallback because that language pair is not established by the available provider documentation.

TMDB movie research uses the existing `TMDB_API_READ_ACCESS_TOKEN` Render variable. The token must be created by the account owner in TMDB API settings and stored only in Render Environment. TMDB attribution is required; see https://developer.themoviedb.org/docs/faq.

## Mobile web command console

A separate mobile-friendly command console is available at `/console`. It lets the owner paste a command drafted with ChatGPT and dispatch it to the configured private Telegram chat without GPT Actions. It does **not** make this ordinary ChatGPT conversation automatically connected to Telegram.

To enable it, set `NEXORA_CONSOLE_PASSWORD` in Render Environment to a new, unique password of at least 16 characters, then redeploy. Do not reuse the Telegram Bot Token or bridge API key. Open `https://YOUR-RENDER-SERVICE.onrender.com/console`, sign in, choose an allow-listed command, enter a single-line argument, and send. The password is checked server-side; the browser receives only a short-lived HttpOnly, Secure, SameSite=Strict signed session cookie. Requests are restricted to same-origin and the existing command allow-list. Sessions expire after eight hours.

The console uses the existing `CHATGPT_BRIDGE_CHAT_ID` as its fixed destination and requires the Telegram bot to be ready. It does not expose the bridge API key, accept arbitrary chat IDs, or send arbitrary Telegram methods. Multi-line narration and interactive media workflows still need Telegram directly. A successful dispatch response does not mean a recap video was generated.

## ChatGPT to Telegram command bridge

NEXORA exposes an optional authenticated bridge for a supported Custom GPT Action:

- `GET /chatgpt/bridge-health` reports readiness/configuration presence only; it never returns secret values or the private chat ID.
- `POST /chatgpt/command` dispatches one allow-listed, single-line command to the configured private Telegram chat.
- `POST /chatgpt/send-file` sends a supported creator-owned file (maximum 20 MB) to that same private chat.
- The canonical OpenAPI schema is `chatgpt_action_openapi.yaml`; setup details are in [CHATGPT_TELEGRAM_BRIDGE.md](CHATGPT_TELEGRAM_BRIDGE.md).

This bridge does not automatically connect the ordinary ChatGPT conversation to Telegram. It works only when a supported GPT Action is configured and invoked in an eligible GPT editor. Availability depends on the ChatGPT account/workspace and current product features.

To enable it after the code is deployed:
1. In Telegram, open @NexoraMyanmarRecapBot and run `/chatid`; use the returned private chat ID only in Render Environment.
2. In Render Environment, set `CHATGPT_BRIDGE_CHAT_ID` to that ID and `CHATGPT_BRIDGE_API_KEY` to a long, random private secret (at least 32 characters). Never commit or share the secret in chat.
3. In a supported GPT editor, import `chatgpt_action_openapi.yaml`, replace the placeholder server URL with the Render service URL, and configure API-key authentication with header `X-Nexora-Bridge-Key` and the same secret.
4. Save the Action and test `checkNexoraBridge`, then send a low-risk `status` command.

The bridge accepts only the explicit command allow-list in the OpenAPI schema. Arguments must be single-line; commands needing narration text across multiple lines or interactive follow-up still need Telegram. A successful HTTP response means the command was dispatched, not that a video or media asset was successfully generated. Keep the API key private and rotate it if exposed.

## Three-part YouTube worksheets
Use `/draft3 <movie title>` and put your checked research notes on the following lines in the same Telegram message. NEXORA creates three distinct planning worksheets:
1. Part 1 — introduction, setting, and main characters
2. Part 2 — central problem, conflict, and turning points
3. Part 3 — climax, ending, and original commentary

The selected YouTube duration is divided approximately across the three parts. These are editable planning worksheets, not three finished scripts or videos. The bot only uses the notes supplied by the creator; it does not invent missing plot facts or independently verify them. Check all notes against the film and reliable sources before publishing.

## Platform duration presets
- YouTube: exactly `25` minutes. Default: `25`.
- Facebook: exactly `25` minutes. Default: `25`.
- TikTok: `4-7` minutes. Default: `4-7`.
- YouTube and Facebook render 25-minute 720p landscape recaps; TikTok renders 4–7-minute 720p vertical clips.

YouTube long-form worksheets include chapter-based story development, character/background prompts, plot progression, turning points, climax, ending, and review. Duration presets guide the outline; they do not automatically write a timed or fact-checked script. Platform and duration selections are stored in Telegram's per-user session data and may reset when the service restarts.

## Movie research workflow
Use `/research <movie title>` to record release details, plot checkpoints, uncertain facts, and two source references. This command creates an offline worksheet only; it does not browse the web, verify sources, or generate factual plot summaries. Review your notes against reliable sources before using them in a recap.

## Automatic source discovery
Use `/auto Avatar` to search English Wikipedia for up to three article summaries and source links. The lookup prioritizes a page whose title matches the requested movie name, then labels other matches as related results. The lookup uses the public MediaWiki API and requires no API key or paid AI service. Wikipedia is community-edited, results may be incomplete or unrelated, and this feature does not verify facts against the movie or official sources. Treat results as research leads and cross-check them before writing.

## Daily platform category and title rotation

The Daily Auto selector rotates each platform through the five editorial categories (Anime, 3D Animation, Cartoon, Donghua, International Movies) every Thailand-local day. YouTube, Facebook and TikTok use separate cycle offsets, so their categories and titles are distinct on the same day and each platform changes category on the next day. Wikipedia pageviews rank sampled titles only inside the category already assigned to that platform; they cannot override the rotation. When a category has fewer than two valid sampled titles, the curated title catalogue is used to avoid repeating a single sampled title on each return to that category. This is a deterministic rotation and does not claim to measure YouTube, Facebook or TikTok views.

## Anime synopsis research with AniList

Use `/animesynopsis <Anime title>` to look up an exact-title Anime entry through the public AniList GraphQL API. NEXORA returns the title, format, year, episode count (when available), source link, and a short synopsis. No API key or paid AI provider is required.

AniList search results are not treated as exact matches unless the requested title matches an official title or listed synonym. Ambiguous and fuzzy matches are rejected. Indian-origin entries are excluded. AniList synopsis text is a series-level overview, not an episode-by-episode plot summary; it is shown only as a research lead and is not passed to the automatic MP4 recap renderer. It is not automatically translated into Burmese, so verify the facts and language before using it.

## Multi-source International Movie research

Use `/moviemultisourceresearch <movie title>` to compare TMDB movie metadata with Wikidata. TMDB is optional and requires the private `TMDB_API_READ_ACCESS_TOKEN` environment variable; without it, the command reports TMDB as not configured and still shows Wikidata metadata. Searches explicitly set `include_adult=false`, require an exact title match, and reject ambiguous results. Add a release year as `Title (YYYY)` when same-title films need disambiguation. Known India production-country records are excluded; missing country data is reported as unknown.

TMDB may return an IMDb identifier through its external-ID field. NEXORA does not query IMDb directly. TMDB API access requires an API Read Access Token. TMDB's official FAQ says free API use is for non-commercial use and requires attribution; commercial use requires contacting TMDB. Review the current TMDB terms before using this source for a monetized channel. TMDB metadata is not a media license and does not authorize reuse of posters, footage, or other assets.

## Multi-source Anime research

Use `/multisourceresearch <Anime title>` to compare exact-title results from AniList, Tenrai's public MyAnimeList catalogue, and Wikidata metadata. Tenrai is used instead of the discontinued public Jikan service. The lookup uses Tenrai's strict-SFW filter, rejects ambiguous title matches, and does not assume an origin country when metadata is missing. It reports year conflicts rather than silently choosing one source.

Tenrai is an unofficial, community-operated MyAnimeList catalogue API and is currently documented as beta. It may be unavailable or contain stale/incomplete data. AniList and Tenrai synopsis text is a series-level overview, not an episode-by-episode plot. Wikidata is used only for structured metadata cross-checks. None of these sources grants footage reuse rights or proves that a Commons clip depicts a specific scene. The command is a research worksheet only and does not automatically feed the video renderer.

Jikan's public API was discontinued on 1 October 2026, so NEXORA does not depend on the old `api.jikan.moe` public endpoint.

## Free animation catalogue expansion

The universal `/multisourceresearch <title>` report now includes a separate Cartoon / Donghua / 3D Animation catalogue section.

- **Bangumi public API**: an East-Asian animation catalogue searched by exact title and animation subject type. It is a discovery source, not a Donghua-only database. A Bangumi match is labelled as a Donghua candidate only when Wikidata independently reports China as a production country. Bangumi's current v0 search API is experimental and may change; this integration uses its optional-auth, read-only search endpoint without a private token or write scopes.
- **BCDB (The Big Cartoon DataBase)**: a free reference catalogue of 166,000+ cartoons, shorts, films, TV episodes and specials. The bot reads only the robots-allowed `/most-popular` page, caches it for one hour, and enforces a five-second crawl delay. It does not use `/search`, which BCDB disallows for automated access. BCDB facts and its compilation are CC BY 4.0; attribute BCDB and do not reuse its artwork/posters without separate permission. Its page-view ranking is not YouTube/Facebook/TikTok trend data.
- **Blender Studio Open Movies**: a small curated 3D subset (including Elephants Dream, Big Buck Bunny, Sintel, Spring, Sprite Fright, and others) provides a dedicated production-source lead for 3D animation. 2D, hybrid, and live-action/VFX works are excluded from the 3D subset. It is not a comprehensive 3D catalogue.
- **Wikidata**: public CC0 structured open data provides country and descriptive cross-checks. Cartoon classification requires an explicit animated/cartoon description. 3D classification requires an explicit 3D/computer-animation description or a curated Blender Open Movie match; the bot does not infer 3D from the generic Animation genre.
- **TVmaze**: remains a free, general TV-series catalogue with Animation genre and episode data, not a dedicated Cartoon or Donghua catalogue.

Catalogue gaps are reported as not verified, not as proof that a title does not exist. Bangumi and Wikidata records are research leads only; they do not provide episode plot summaries, footage, or reuse permission. For current API details, see https://github.com/bangumi/server/blob/master/openapi/v0.yaml and https://www.wikidata.org/wiki/Wikidata:Data_access.

## Cartoon and Donghua series research

Use `/seriesresearch <title>` to request an exact-title TVmaze show match. NEXORA only displays the summary when TVmaze marks the entry with the Animation genre and rejects Indian-origin shows. The returned summary is a series-level overview, not an episode plot. TVmaze records are community-maintained; the command does not infer whether an animated work is 2D or 3D, and it does not create a recap video.

## Animated series episode research

Use `/animationepisodes <title>` to retrieve up to five short episode-summary excerpts from an exact TVmaze series match. The series must be tagged with the Animation genre and have a known non-Indian country. Each excerpt is capped at 240 characters and includes its TVmaze source link. This is episode-level research material, not a complete recap script, scene transcript, or studio-verified account. TVmaze data is community-maintained and must be checked before use.

## International movie plot research

Use `/movieplotresearch <title>` to require an exact Wikidata title match, exclude Indian-origin entries and entries with animation-related genres, then retrieve an explicitly labelled Plot/Synopsis section from the linked English Wikipedia article. The result is a research excerpt only. English Wikipedia is community-edited, a missing Plot section is rejected, and the command does not translate the text or create a recap MP4. Confirm the title is a live-action international movie and verify plot facts against reliable sources before use.

## Longer licensed recap video preview
After the MP4, NEXORA also sends `nexora_footage_attribution.txt` with the Commons file name, creator/artist, attribution text when supplied, license, usage terms, source page, and Wikidata source. Treat this as a checklist: verify the exact license version and creator details on the Commons page before publishing.
It also sends the narration as `nexora_recap_voiceover.mp3` and the standalone, UTF-8 Burmese captions as `nexora_recap_subtitles.srt`; the MP4 retains its embedded selectable subtitle track too.


Use `/dailyrecap` to run the titles selected for the current Bangkok calendar day through the same licensed recap workflow. It defaults to all three platform picks in sequence; pass `youtube`, `facebook`, or `tiktok` to run one platform only. This command does not download protected streaming-service movies: it requires verified metadata, a usable plot source, and title-matched reusable footage, and safely stops when any required source is missing.

Use `/recapvideo <exact title>` followed by an optional preset line and creator-written Burmese narration. If narration is omitted, NEXORA first tries the exact Burmese Wikipedia Plot section linked from Wikidata. If that source is missing or unusable, it may fall back to the exact English Wikipedia Plot section linked from Wikidata and draft Burmese narration through the configured OpenAI API. This English-source fallback requires `OPENAI_API_KEY` and can incur API charges; it does not run if the key is absent. English Wikipedia is community-edited, not studio-verified canon, and the narration labels uncertain details for fact-checking. NEXORA still requires an exact Wikidata title record with known non-Indian country metadata, then searches Wikimedia Commons and proceeds only when a strong title metadata match has an allowed CC0/CC BY/CC BY-SA/Public Domain license. It generates Burmese narration, word-aligned SRT, and an MP4 recap in the selected platform ratio: YouTube and Facebook target 25 minutes (20–30 minute range). TikTok targets 4–7 minutes. Long narration is synthesized in bounded TTS chunks. The OpenAI script provider rejects unusually short long-form drafts instead of padding them with invented plot. Long renders may take substantially longer and can be limited by the Render instance and Telegram upload-size limits. Longer automatic scripts use more OpenAI output tokens and can cost more; the Free Builder fallback remains a worksheet, not a generated script.

Example:
```
/recapvideo Frieren: Beyond Journey's End
narrator
[ကိုယ်တိုင်ရေးပြီး Episode နှင့် ပြန်စစ်ထားသော narration]
```

The command rejects unknown country metadata and Indian-origin/co-production records. A Commons file-title match does not prove the clip depicts the correct episode or scene; inspect the finished MP4 manually and verify the license, attribution, and any Share-Alike obligations before publishing. The source footage may loop to cover narration duration. This is a source-assisted preview workflow, not a fully researched scene-accurate episode recap, and it does not infer 3D animation from a generic Animation genre.

## Recap voice + synchronized subtitles

Use `/recapvoice [preset]` followed by creator-written Burmese narration in the same Telegram message. If no preset is supplied, NEXORA uses `narrator`. It generates one MP3 and one SRT using Edge TTS word-boundary timing. Available presets are listed by `/voices`; presets reuse the two currently available Burmese neural voices (Nilar and Thiha), not separate cloned actors. The script limit is 6,000 characters.

Example:
```
/recapvoice narrator
ဒီနေ့ ဇာတ်လမ်းရဲ့ အဓိကဖြစ်ရပ်တွေကို ပြောပြပါမယ်။
```

This step does not attach footage or render an MP4. Edge TTS requires network access; proofread names and subtitle timing before publishing.

## Episode recap outline worksheet

Use `/episodeoutline <series title>` after choosing a platform with `/platform youtube|facebook|tiktok`. NEXORA requests an exact TVmaze Animation series match, requires a known non-Indian country, and selects one highest-rated episode with a valid community rating and source URL. It creates a Burmese creator worksheet with an opening hook, setup, story-beat prompts, turning point, climax, ending, original commentary, and media-rights checks.

The worksheet includes only a short TVmaze research lead. It does not translate or rewrite the episode plot, invent scene events, generate a finished script, synthesize narration, or render an MP4. Verify every plot point against the actual episode and write original commentary. TVmaze ratings are community ratings, not view counts or popularity. This command does not classify 3D animation; an Animation genre tag is not proof of 3D.

Example:
`/episodeoutline Frieren: Beyond Journey's End`

## Highest-rated animated episode research

Use `/topratedepisodes <series title>` to retrieve up to five highest-rated episodes from TVMaze for an exact title match. The command requires the Animation genre and a known non-Indian country, includes episode source links, and omits episodes without a valid rating. It does not infer whether a series is 2D or 3D.

Important: TVMaze episode ratings are community ratings, not episode view counts, audience size, or live popularity. A high rating is only one research signal; it does not prove an episode will attract more recap views. For popularity, use comparable official view/engagement data when publicly available. If those metrics are missing, report them as unavailable rather than estimating them.

Example:
`/topratedepisodes Sample Donghua`

## Channel growth and publishing pack

Use `/growthpack <category>|<title>|<verified summary optional>` after selecting a platform with `/platform youtube|facebook|tiktok`. Supported categories are Anime, 3D Animation, Cartoon, Donghua, and International Movies (live-action). The command prepares platform-specific title options, an opening hook, description, hashtags, thumbnail/cover guidance, pacing suggestions, a comment prompt, and a pre-publish quality checklist. If a verified plot summary is supplied, it is included in the description; if not, the pack leaves a placeholder instead of inventing plot details.

This is a publishing and quality-planning helper, not a live trend detector, automatic popularity ranking, thumbnail image generator, or guarantee of views/likes. Use only accurate titles/thumbnails and media you own or are licensed to use. After publishing, review impressions, CTR, audience retention, average view duration, and returning viewers to decide what to improve.

Example:
`/growthpack Anime|Frieren: Beyond Journey's End|[verified short summary]`

## Research notes to recap draft
Use `/draft Avatar` and put your checked notes on the following lines in the same Telegram message. The bot preserves those notes and organizes prompts into chapters for the selected platform and duration. It does not write a finished factual narrative, independently verify notes, browse the web, or invent missing plot details. Keep source references with your notes and review the result before publishing.

## Auto research to three-part draft

1. Send `/auto Avatar` to find up to three public Wikipedia article leads.
2. NEXORA temporarily keeps that result in the current Telegram user session.
3. Send `/draft3 Avatar` (same movie title) to place the saved research result into the three YouTube worksheets.
4. You can still send `/draft3 Avatar` followed by your own checked notes; those notes take priority over the saved result.

The saved result is matched by movie title and is only kept in the bot's in-memory Telegram session. It can be lost if the service restarts or the session is reset. A no-results lookup is not saved. Wikipedia excerpts and related search results are research leads, not verified plot facts; review the links and confirm details against the film and reliable sources before publishing. This feature does not connect ChatGPT or generate a finished recap script.


## Voice-over draft export

Send `/voiceover Avatar` and put at least six film-checked fact lines on the following lines. NEXORA rejects sparse notes and obvious placeholders instead of exporting an almost-empty draft. It divides the supplied notes, in their original order, into three balanced sections: Part 1 (setting/characters), Part 2 (conflict/turning points), and Part 3 (climax/ending). It adds generic Burmese transitions but preserves creator notes as supplied.

Example:

```text
/voiceover Avatar
[At least six checked facts, one per line]
[Keep them in story order and include source references]
```

This remains a deterministic free formatter, not an AI writer, translator, or fact-checker. It does not invent missing plot events or guarantee a 25-minute runtime. Wikipedia search snippets alone are not enough; review facts against the film and reliable sources, and add original commentary before recording.

For three separate downloads, use `/voiceover3 Avatar` as the first line and put checked facts on new lines in story order. Do not paste the complete `/auto` result as if it were a script: search headings, related results, and source links are not plot facts, and short Wikipedia excerpts alone will be rejected if fewer than six usable fact lines remain.

## Episode-level plot collection

Use `/episodeplots <exact series title>` to collect up to 10 episode-level research leads per source from TVmaze, Kitsu, and Bangumi. Each provider's episode list is shown separately; NEXORA does not merge different episode numbering systems or claim that one provider corroborates another. TVmaze applies its exact Animation-series and country checks. Kitsu and Bangumi are queried only when AniList or Wikidata independently supplies a non-Indian country signal; unknown or Indian origin blocks those Anime-only fallbacks. Episode names, numbers, dates, and short descriptions are included only when the source supplies them. Missing plot text is labelled as unavailable, never generated. Long collections are delivered as a TXT document. This is a research collection, not a full recap script, verified transcript, footage license, or permission to republish source text. Review each provider URL and independently verify plot events before production.

### Cross-source episode plot check

Use `/episodeverify <exact series title>` to compare the collected TVmaze/Kitsu/Bangumi episode records. NEXORA reports only candidate matches where episode number and normalized episode title match, plus same-slot title discrepancies. A short text-similarity ratio is displayed only when both providers supplied descriptions; it is not a factual confidence score. Different-language titles or numbering systems may remain unmatched. The command requires at least two providers with episode records to produce a comparison. It does not establish canon or independently prove plot events; verify each event against the original episode and reliable sources before scripting.

## Animation categories and three-platform recap plan

The daily title rotation includes five distinct categories: Anime, 3D Animation, Cartoon, Donghua, and International Movies (live-action only). YouTube, Facebook, and TikTok receive different categories and titles on the same day, and each platform changes category and title on the next local calendar day. Use `/allplatforms <title>` to print the recommended split: YouTube 25 minutes, Facebook 25 minutes, and TikTok one video of 4–7 minutes. Part 1 covers the hook, world, characters, and setup; Part 2 covers the central conflict and turning points; Part 3 covers the climax/resolution within the stated film/season/arc and original commentary. Create separate edits for each platform.

The daily list is a curated catalogue, not a live popularity ranking. Check recent views, upload dates, search interest, and audience response before calling a title trending. The bot does not yet automatically measure live trends.

## Daily automatic platform research (5:00 AM Thailand time)
The `.github/workflows/daily-auto.yml` workflow runs daily at 22:00 UTC (05:00 Asia/Bangkok on the following local date). It selects three different editorial categories and three different titles for YouTube, Facebook, and TikTok from five categories: Anime, 3D Animation, Cartoon, Donghua, and International Movies (live-action only). When English Wikipedia pageview samples are available, it uses them as a popularity proxy among the curated candidate titles; otherwise it falls back to a deterministic daily category rotation. Wikipedia pageviews are not YouTube/Facebook/TikTok views and this is not a comprehensive live-trending search.

The Telegram report contains a separate production brief for each platform: YouTube 25 minutes, Facebook 25 minutes, and TikTok one 4–7 minute video. TikTok's CTA invites viewers to subscribe to YouTube and follow the Facebook Page. YouTube and Facebook briefs cross-promote the other channel where applicable. The configured channel URLs are read from GitHub Actions repository variables:
- `YOUTUBE_CHANNEL_URL` — the YouTube channel URL.
- `FACEBOOK_PAGE_URL` — the Facebook Page URL.

To enable daily delivery:
1. Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` under **Settings > Secrets and variables > Actions > Repository secrets**.
2. Add `YOUTUBE_CHANNEL_URL` and `FACEBOOK_PAGE_URL` under **Settings > Secrets and variables > Actions > Repository variables**.
3. In **Actions**, enable workflows if GitHub asks, then run **Daily NEXORA Auto Research** manually once to test. Scheduled runs follow the 05:00 Thailand-time schedule.
4. Never paste tokens or private keys into chat, code, commits, or screenshots. If a token is exposed, revoke it with its provider and replace it in the relevant secret store.

Important: this workflow sends research and production briefs to Telegram. It does not generate finished MP4 files or automatically upload/publish videos to YouTube, Facebook, or TikTok. Social publishing requires separate official platform API integration, permissions, and credentials; TikTok publishing also requires the appropriate developer approval.

GitHub's scheduled workflow can start a little later than the exact minute. The bot's Render Free web service does not need to stay awake for the GitHub Actions job.






## Free Telegram backup for voice profiles

Render Free services do not provide a persistent disk. To avoid losing the only copy of a voice profile when the container restarts, NEXORA sends a fresh ZIP backup to the same Telegram chat after a profile is added, deleted, or imported. Keep the latest \`nexora_voice_profiles_latest.zip\` document in the chat (or save a private copy in Telegram Saved Messages).

After a Render restart/redeploy, the free container's local SQLite database may be empty. Send \`/voiceprofile import\`, then upload the latest ZIP document from the chat. NEXORA restores the profiles and sends a new backup. This is a manual restore workflow; Telegram Bot API does not let the bot browse old chat messages to restore a previous backup automatically. The backup is private voice data: do not share it publicly, and only store recordings you own or are authorized to use.

## Persistent voice profile storage

Voice Profile audio is stored in a per-Telegram-user SQLite database by `voice_profile_storage.py`. The default database path is `data/nexora_voice_profiles.sqlite3`. This survives process restarts only when that path is on persistent storage; a normal Render container filesystem is ephemeral and can be replaced during redeploys.

For Render, attach a Persistent Disk to the web service, mount it at `/var/data`, and set the private environment variable `VOICE_PROFILE_DB_PATH=/var/data/nexora_voice_profiles.sqlite3`. Redeploy after the disk and environment variable are configured. Do not point the database into the Git checkout or another ephemeral directory. Without the mounted disk, the SQLite integration works during the current container lifetime but does **not** guarantee survival across redeploys.

Each Telegram user ID has an isolated profile collection. The database stores audio BLOBs; keep the disk and exported ZIP backups private. Only upload recordings you own or are authorized to use. SQLite is included with Python, so no extra package is required. `/voiceprofile export` remains available as an additional manual backup.

## Burmese MP3 voice-over

Send \`/tts female\` or \`/tts male\`, then put the Burmese narration text on the next line. NEXORA can generate an MP3 using the Burmese neural voices \`my-MM-NilarNeural\` (female) or \`my-MM-ThihaNeural\` (male). The command accepts up to 6,000 characters and returns an MP3 file.

This uses the third-party \`edge-tts\` Python package to access Microsoft Edge's **online** text-to-speech service without an API key. It requires outbound internet access; it is not an offline model or a guaranteed/official Azure Speech API. The text you submit with \`/tts\` is sent to that online speech service for synthesis. Do not submit private or confidential text. Service availability, voice availability, and usage limits can change. Review the generated pronunciation and audio quality before publishing.

## Burmese subtitle draft export

Send `/srtmy` and put the Burmese narration script on the following lines. NEXORA splits it into readable caption chunks and creates a UTF-8 SRT download with estimated sequential timestamps. The estimate uses character count and a default reading-speed assumption; it is **not speech recognition or audio alignment**. Play the final narration and adjust caption timing before publishing. The command does not translate English into Burmese.

## Basic MP4 rendering from Telegram

The first rendering step is a simple slideshow: send `/render`, upload 1–12 JPG/PNG/WEBP images and one narration audio file (MP3/M4A/WAV/OGG, up to 20 MB and 10 minutes), then send `/render finish`. NEXORA returns a 720p MP4 with the images timed across the narration. Use `/render cancel` to clear the current session. The media is held in the running bot session and is not a permanent project archive.

This is not automatic text-to-speech, movie-footage generation, AI scene selection, or social auto-upload. Provide images/audio that you own or are licensed to use. Keep a human review step before publishing.

## Important limitations
- `/auto` automates initial public-source discovery only; it does not create a complete verified plot summary or finished recap script.
- This bot is not automatically connected to the ordinary ChatGPT conversation. The optional OpenAI/Gemini script providers require their own Render environment keys and may incur API charges.
- SRT export does not translate. `/srtmy` can draft Burmese captions from Burmese text, but its estimated timestamps must be synchronized manually to the final narration.
- Burmese MP3 synthesis is available through the optional online Edge TTS command; it requires internet access and sends the submitted script to the remote speech service. It is not offline or guaranteed.\n- The daily GitHub Actions workflow schedules research briefs only; it does not create a finished scheduled video queue or auto-publish to social platforms.
- AI script generation is optional and provider-key dependent; Gemini fallback is limited to OpenAI quota/limit errors when the Gemini key is configured.
- Free hosting may sleep or restart; per-user session selections are not permanent storage.

## Deploy
1. Connect the repository to Render using **New + > Blueprint**.
2. Select the Free web service plan.
3. Add `TELEGRAM_BOT_TOKEN` in Render Environment.
4. Let the Blueprint generate `TELEGRAM_WEBHOOK_SECRET`.
5. Deploy and check the service URL and Telegram `/status`.

## Safe use
- Never put bot tokens or secrets in GitHub, chat messages, or screenshots.
- Use footage, images, music, and source material that you own, have permission to use, or are licensed to use.
- Write original commentary and verify movie facts before publishing.
- Keep a human review step before uploading.


## Three separate voice-over files
Send `/voiceover3 <movie title>` followed by at least six creator-checked fact lines. NEXORA exports Part 1, Part 2, and Part 3 as three separate UTF-8 text downloads. The original note order and wording are preserved, with brief generic transitions. This is still a formatter—not an AI scriptwriter, translator, or fact-checker—and it does not guarantee a target runtime.


## Automatic privacy-safe GitHub error reports
NEXORA can create a GitHub Issue automatically when a Telegram update handler raises an unhandled exception.

To enable it:
1. Create a fine-grained GitHub personal access token restricted to this repository, with **Issues: Read and write** permission only.
2. In Render, open the NEXORA web service's **Environment** settings and add `ERROR_REPORT_TOKEN` with that token as its value. Do not use the `GITHUB_` prefix; GitHub reserves it for its own variables.
3. Add `GITHUB_REPOSITORY` with value `naykokoko135-pixel/NEXORA-MYANMAR-RECAP` (optional for this repository).
4. Save changes and let Render redeploy.

The token is stored only in Render Environment; never paste it into Telegram, ChatGPT, GitHub source files, or screenshots. The reporter excludes Telegram message text, user/chat IDs, exception messages, and environment values. Duplicate errors with the same code fingerprint are limited to one report per 10 minutes per running process. If the token is not configured, normal bot operation continues and no GitHub report is sent. This reports unhandled Telegram handler exceptions; it does not automatically diagnose or modify code.


## Comment reply assistant

NEXORA includes a conservative comment-reply module:
- YouTube and Facebook Page: official API adapters can reply to short, unambiguous positive comments only.
- Questions, complaints, long/unclear comments, links, and contact details are left for human review.
- TikTok: reply text drafts only. TikTok's public Research API documents reading comments, not posting creator replies.
- Duplicate protection: YouTube threads with existing replies and Facebook comments already replied to by the Page are skipped.
- Safety defaults: `COMMENT_AUTOREPLY_ENABLED` is OFF unless explicitly enabled; at most 3 replies per platform per polling cycle.

Telegram commands:
- `/commentstatus` — show whether platform configuration is present (never displays tokens).
- `/commentdraft youtube|facebook|tiktok <comment>` — preview a safe reply draft; it does not post.

Render environment configuration (enter values privately in Render; never paste tokens into chat or commit them):
- `COMMENT_AUTOREPLY_ENABLED=true` — explicit master switch (leave unset/false until tested).
- `COMMENT_POLL_SECONDS=300` — polling interval; the app clamps it to 120–3600 seconds.
- YouTube: `YOUTUBE_COMMENT_ACCESS_TOKEN`, `YOUTUBE_CHANNEL_ID`, `YOUTUBE_COMMENT_VIDEO_IDS` (comma-separated video IDs). OAuth authorization needs the YouTube comment scope.
- Facebook Page: `FACEBOOK_PAGE_ACCESS_TOKEN`, `FACEBOOK_PAGE_ID`, `FACEBOOK_POST_IDS` (comma-separated post IDs), and the Page's approved comment read/reply permissions.
- TikTok has no auto-posting adapter in this release.

The module is disabled by default. Configure and test one platform at a time. API permissions, valid tokens, and platform approval are required; a configured variable alone does not prove that replies are working. The current reply text is deterministic and does not use a paid AI API.


## Burmese MP3 with word-aligned subtitles

Send `/ttssrt female` or `/ttssrt male`, then put the Burmese narration script on the next line. NEXORA streams the speech audio and word-boundary timing metadata from the online TTS service, then returns an MP3 and an SRT built from those timing events. This is more closely aligned than the estimated timestamps from `/srtmy`, but still review the SRT against the finished audio before publishing. The service may change its metadata behavior, and punctuation or unusual pronunciations can require manual correction. The same online-service privacy and availability cautions as `/tts` apply.


## Burmese voice style presets

The current no-key Burmese TTS voice list provides two Burmese neural speaker identities: Nilar (female) and Thiha (male). NEXORA therefore offers selectable delivery-style presets, not additional native speakers. Presets adjust speaking rate and pitch while retaining one of those two base voices:

- female, male — standard voices
- narrator — measured story narration
- hero — brighter, quicker male delivery
- villain — slower, lower male delivery
- elder — slower male character style
- youth — brighter, quicker female delivery
- emotional — slower, softer female delivery
- energetic — faster action delivery
- mystery — slower, lower female delivery
- comedy — quicker, brighter female delivery
- calm — slower, lower male delivery

Use `/voices` in Telegram to list them. Then use `/tts <preset>` for MP3 or `/ttssrt <preset>` for MP3 plus timed SRT. These settings change rate and pitch only; they do not create separate actors or guarantee emotional acting. Listen and review before publishing.
\n\n## Scene-based Burmese voice tracks\n\nUse `/scenetts` to create separate MP3 and word-aligned SRT files for up to 8 scenes. Start each scene with a supported preset header such as `[narrator]`, `[hero]`, `[villain]`, `[emotional]`, or `[mystery]`, then put that scene's Burmese text on the following lines. Each scene is exported as its own MP3/SRT pair so the editor can arrange the tracks. The current free Edge TTS integration still has only two Burmese speaker identities (Nilar and Thiha); presets change delivery rate/pitch, not the underlying speaker identity.\n

## Optional AI-designed Burmese character voices

VoxCPM2 can design a fictional synthetic voice from a natural-language description and supports Burmese text. NEXORA exposes this as an optional backend through `/tts_design <voice_name>`, with these built-in fictional profiles: `story_male`, `story_female`, `young_male`, `young_female`, `elder_male`, `villain`, `comic`, and `mystery`. Put the Burmese narration on the next line. The command returns a WAV file. These are generated character voices, not real actors or cloned identities.

This backend is **off by default** and is not part of the standard Render build. It requires a compatible GPU host, Python 3.10–3.12, PyTorch 2.5+, CUDA 12+, and approximately 8 GB of VRAM for VoxCPM2. On that host, install `requirements-voxcpm.txt` and set `NEXORA_VOXCPM_ENABLED=1`. Do not enable it on Render Free; its hardware is not suitable for this 2B-parameter model. The model repository is Apache-2.0 licensed. See the upstream [VoxCPM2 documentation](https://github.com/OpenBMB/VoxCPM) for current runtime requirements.

For a preview of existing Edge TTS delivery styles, use `/voicedemo <preset>`. This uses only the two existing Burmese voices (Nilar and Thiha) and changes delivery settings; it does not create a new speaker identity. The optional VoxCPM2 voice-design path is separate.

## Custom voice recordings

Use /voiceprofile <name>, then send your own MP3/M4A/WAV/OGG recording (up to 20 MB). Use /voiceprofile list to view saved clips and /voiceprofile delete <name> to remove one. Clips are stored per Telegram user in SQLite. To keep them across Render redeploys, attach a Persistent Disk and configure VOICE_PROFILE_DB_PATH as described in the Persistent voice profile storage section. Without that mounted disk, the database remains on ephemeral container storage. This stores prerecorded audio only; it does not clone a voice or synthesize new words. Use only your own recordings or recordings with clear permission. Use /voiceprofile export to download a ZIP backup and /voiceprofile import to restore it; import merges and validates file names, types, sizes, and archive contents. Keep the backup private because it contains audio recordings.


### Use saved character voices in MP4

Start a render with `/render`, send your authorized still images, then add saved recordings in order with `/render voice narrator`, `/render voice hero`, `/render voice villain`, etc. Up to 12 audio clips are concatenated sequentially into one narration track. The combined audio is limited to 20 MB and 10 minutes. Finish with `/render finish`. A normal narration audio upload remains supported when no saved voice tracks are selected. 

## Character-role scene voice presets

Use `/scenetts` and give each scene a role header. Character aliases make scripts easier to organize:
- `[narrator]` — narrator
- `[protagonist]` or `[male_lead]` — hero delivery
- `[heroine]` or `[female_lead]` — standard female delivery
- `[antagonist]` — villain delivery
- `[supporting]` — calm delivery
- `[elder]`, `[child]`, `[comic]`, `[suspense]`, `[action]` — matching existing style presets

Example:
```text
/scenetts
[narrator]
ဇာတ်လမ်းကို မိတ်ဆက်ကြမယ်။
[protagonist]
ငါ ဒီအခက်အခဲကို ကျော်ဖြတ်မယ်။
[antagonist]
မင်း ငါ့ကို တားနိုင်မှာ မဟုတ်ဘူး။
[heroine]
ငါတို့ အတူတူ ဖြေရှင်းကြမယ်။
```

Each scene still produces its own MP3/SRT pair. These aliases select existing delivery presets only; the free Burmese TTS service has two speaker identities (Nilar and Thiha). They do not create new actors or clone a voice. For actual recorded character audio, use creator-owned or authorized recordings with `/voiceprofile`; those recordings are reused as-is, not converted into new spoken text.

The clips are concatenated, not automatically synchronized to character dialogue or subtitles.


### မြန်မာ Role ခေါင်းစဉ်များ

`/scenetts` တွင် English မရေးဘဲ မြန်မာလိုလည်း ခေါင်းစဉ်တပ်နိုင်သည်။

- `[ဇာတ်ကြောင်း]` — Narrator
- `[မင်းသား]` — Hero delivery
- `[မင်းသမီး]` — Female delivery
- `[ဗီလိန်]` — Villain delivery
- `[လူကြီး]` — Elder delivery
- `[ကလေး]` — Youth delivery
- `[ဟာသ]` — Comedy delivery
- `[လျှို့ဝှက်]` — Mystery delivery
- `[အက်ရှင်]` — Energetic delivery

မြန်မာ Role များသည် ရှိပြီးသား preset များသို့ ချိတ်ဆက်ထားခြင်းသာဖြစ်သည်။ သီးခြားအသံသရုပ်ဆောင်အသစ် သို့မဟုတ် Voice Cloning မဟုတ်ပါ။


## Optional local Burmese TTS experiment

NEXORA keeps the existing Edge TTS commands unchanged. An additional experimental `/tts-local` command can run MyanmarTTS inference inside the NEXORA process; the narration text is not sent to a hosted TTS inference API. The upstream package downloads its model assets from Hugging Face on first initialization, so the host needs outbound access for model files. This is not the third-party public Hugging Face Space.

This backend is **off by default** and is intentionally excluded from the default Render Free dependencies. To try it on a separate machine or a host with sufficient memory and CPU:

1. Install the optional dependencies with `pip install -r requirements-local-tts.txt`.
2. Set `NEXORA_LOCAL_TTS_ENABLED=1` in that host's environment.
3. Start NEXORA and send `/tts-local` followed by Burmese text on the next line.
4. To test the actual model independently of Telegram, run `NEXORA_LOCAL_TTS_ENABLED=1 python smoke_local_myanmar_tts.py` from the repository folder. On Windows PowerShell, use `$env:NEXORA_LOCAL_TTS_ENABLED="1"; python smoke_local_myanmar_tts.py`.
5. The smoke test writes `local_myanmar_tts_smoke.wav` locally and reports the WAV duration/sample rate. Play the file to review pronunciation and audio quality; delete it when finished if it is no longer needed.

The smoke test uses a short default Burmese phrase. To change it, set `NEXORA_LOCAL_TTS_SMOKE_TEXT` in the same shell. It requires the optional model dependencies and may download model assets on first run. It is an opt-in real-model check, not part of normal Render deployment or the lightweight unit-test workflow.

The first request may take longer while the model assets are downloaded and loaded. CPU inference can be slow; the default test limits scripts to 1,200 characters and exports WAV. The default Render Free service is not enabled for this feature because PyTorch/model memory and CPU requirements have not been validated there.

MyanmarTTS currently uses a single default reference voice in its simple package interface; it is **not** a library of multiple named character actors. Do not use another person's reference recording unless you have their clear permission. This optional experiment does not alter or replace Nilar/Thiha, does not change existing `/tts`, `/ttssrt`, or `/scenetts` behavior, and does not provide word-aligned SRT.

Model information and upstream license notes: [MyanmarTTS on PyPI](https://pypi.org/project/MyanmarTTS/) and [model card](https://huggingface.co/freococo/MyanmarTTS). The model weights and generated samples are CC0; supporting code and vocoder retain their stated MIT licenses. Review the upstream NOTICE before redistribution.


### Run the real-model smoke test with GitHub Actions

You can run the optional MyanmarTTS model test without installing the dependencies on your phone or changing Render:

1. Open the repository's **Actions** tab.
2. Select **Manual Local MyanmarTTS Smoke Test**.
3. Choose **Run workflow**. The default sample is a short generic Burmese sentence; do not enter private or personal text.
4. Wait for the job to finish. Open the completed run and download the `nexora-local-myanmar-tts-smoke` artifact.
5. Extract and play `local_myanmar_tts_smoke.wav` to review pronunciation and audio quality.

This workflow is manually triggered only. It installs the optional dependencies on a temporary GitHub-hosted runner, may download model assets from Hugging Face, and uploads the generated WAV as a short-lived artifact (3-day retention). It does not use repository secrets, change Render settings, or enable local TTS on the production bot. Runner memory/CPU limits may prevent the model from completing; a successful unit-test run does not prove that the real model has generated audio.

## Optional VoxCPM2 real-model smoke test

To verify actual synthetic Burmese audio on a separate compatible machine (not the Render Free service):

1. Install the optional dependencies with `pip install -r requirements-voxcpm.txt` in Python 3.10–3.12.
2. Make sure the machine has a compatible runtime and sufficient memory. For NVIDIA GPU inference, the upstream requirements include PyTorch 2.5+ and CUDA 12+; model VRAM use is approximately 8 GB.
3. Set `NEXORA_VOXCPM_ENABLED=1` in the local shell.
4. Run `python smoke_voxcpm_voice_design.py --voice story_female`.
5. Play `voxcpm_voice_design_smoke.wav` and review Burmese pronunciation and voice quality.

You can choose any name listed by `python smoke_voxcpm_voice_design.py --help`, pass a short script with `--text`, and change the output path with `--output`. The smoke test loads the model and generates a real sample; first startup may take time to download model weights. This script does not upload audio, change Render settings, or enable the bot backend. Keep the generated audio private if the script contains personal information.


## AI-designed voices per scene

Use `/scenedesign` and put each scene under an `[ai:voice_name]` header. Example:

```text
/scenedesign
[ai:story_female]
ဒီနေ့ ဇာတ်လမ်းကို စတင်မိတ်ဆက်ပါမယ်။
[ai:young_male]
ကျွန်တော် ဒီနေရာကို ပထမဆုံး ရောက်ဖူးတာပါ။
[ai:villain]
မင်း ဒီအကြောင်းကို ဘယ်သူ့ကိုမှ မပြောရဘူး။
[ai:mystery]
ဒါပေမဲ့ အဲဒီညမှာ ထူးဆန်းတဲ့အရာတစ်ခု ဖြစ်လာခဲ့တယ်။
```

The bot sends one WAV per scene. It accepts up to 4 scenes, up to 1,500 characters per scene and 6,000 characters total. This feature uses the optional VoxCPM2 backend and therefore requires a compatible GPU host with `NEXORA_VOXCPM_ENABLED=1`; it is not enabled on Render Free by default. These are fictional prompt-designed synthetic voices, not recordings or copies of real actors. Audio generation is sequential and may take time. This command does not create aligned SRT files; use the existing `/scenetts` command for the Edge TTS MP3 + SRT workflow.


## Recap editorial quality preflight

Use `/recapqa <category>|<title>` followed by the creator-written Burmese recap script on the next line(s). The command checks the selected category, excluded project titles, basic script length, presence of a hook/story/turning-point/ending/original-commentary structure, source URLs, repeated paragraphs, and a media-rights note. It returns a conservative checklist and flags missing elements before publication.

Supported categories: Anime, 3D Animation, Cartoon, Donghua, and International Movies. Indian-origin titles are excluded by the existing metadata research safeguards; this deterministic preflight also blocks the project's explicitly excluded title list.

**Important:** This is a structure-only preflight. It does not fact-check plot events, verify that URLs support claims, determine whether footage/music is legally reusable, translate text, or predict views/likes. A clean report means only that the checked editorial signals are present; human review remains required.


## Measured audio duration QA

After generating or exporting a narration, send its MP3/WAV/M4A/OGG file to the bot (up to 20 MB), then reply to that file with `/audioqa youtube`, `/audioqa facebook`, or `/audioqa tiktok`. NEXORA downloads the replied file temporarily, uses the repository's bundled FFmpeg to decode the audio stream, reads the media duration, compares it with the platform target (YouTube/Facebook 25 minutes (20–30 range); TikTok 4–7 minutes), and deletes the temporary file afterward. This measures the supplied audio file rather than estimating runtime from script character count.

The command does not upload the file elsewhere, retain it as a user library item, inspect plot facts, evaluate narration quality, or verify word-level subtitle synchronization. It is a duration/decode preflight only; listen to the narration and review SRT timing before publishing. The existing `/productionqa` command remains useful for script-part structure and SRT checks.

## Platform script, duration, and subtitle QA

Use Telegram `/productionqa <category>|<title>|<platform>` and include explicit `[PART 1]`, `[PART 2]`, and `[PART 3]` sections for YouTube/Facebook, or only `[PART 1]` for TikTok, followed by an `[SRT]` block containing the SRT text. YouTube and Facebook are checked against a 25-minute target (20–30 minute allowed range); TikTok is checked against one 4–7 minute part. TikTok is checked against one 4–7 minute part. The checker estimates script duration using 12 characters/second (the existing subtitle-builder planning rate), checks SRT sequence numbers, timestamp order/overlaps, caption line length (42 characters), and compares the final SRT timestamp with the estimated script length.

The duration estimate is a planning heuristic, not a measured voice recording. The command does not inspect an MP3/WAV file, prove that the SRT matches spoken words, fact-check plot events, or determine copyright status. Listen to the final narration and review subtitles before publishing. The separate `/recapqa` command remains available for editorial structure, source URL, and media-rights-note checks.

## Animated episode production pack

Use Telegram `/episodepack <exact animated series title>` to collect up to five highest-rated episodes from an exact TVmaze Animation-genre match, then search Wikimedia Commons for a strongly title-matched CC0, CC BY, CC BY-SA, or Public Domain video candidate. The pack includes episode rating, short synopsis lead, air date, TVmaze source, and any candidate file's license/creator/Commons page.

TVmaze ratings are community ratings, not views or popularity. This is an editorial research brief, not an automatically written recap or finished MP4. Commons title matching does not establish that a file depicts the actual episode scene; inspect it before use. Follow the specific license attribution/share-alike terms. TVmaze Animation genre does not distinguish 2D from 3D, so do not classify an item as 3D Animation from this command alone. Unknown country or India-origin titles are rejected by the existing TVmaze research guard.


## Universal free cross-category research (v2)

Use `/multisourceresearch <title>` to query independent Anime/Animation catalogues (AniList, Tenrai/MAL, Wikidata), movie metadata (TMDB when its optional owner-managed token is configured, Wikidata and Gemini when configured), TV-series metadata (TVmaze), and a free Wikimedia cross-category discovery search. The Wikimedia track can surface additional leads for Donghua, Cartoon, 3D Animation, films and series; it is not a dedicated catalogue for every format and does not prove format, origin, rights or plot. Each provider can fail independently without hiding other results.

The new discovery track uses public/free endpoints and Python's standard library. No new paid API, API key, GPU or package is required. Existing optional TMDB/Gemini/OpenAI integrations may incur costs when enabled; they are not required for the free discovery path. AniList matching tolerates harmless punctuation and the common "The Movie" descriptor while still requiring a unique title/alias match. Catalogue descriptions remain research leads, never episode-by-episode plot facts.


## Free-only cost protection

NEXORA now blocks OpenAI and Gemini API requests by default, even if API keys remain configured in Render. This prevents accidental paid AI calls from recap script generation and Gemini Search research. The normal free research/worksheet/TTS/render workflow continues. Paid AI can only be deliberately enabled by setting `NEXORA_ALLOW_PAID_AI=true` in Render; leave it unset for the requested free-only operation. This switch does not make an API free: it only makes any potentially chargeable use explicit. No new paid service or package is introduced.


## Additional free anime source and report QA

The universal anime track now includes Kitsu's public read-only JSON:API alongside AniList, Tenrai/MyAnimeList and Wikidata. Kitsu public GET catalogue reads do not require an API key; the integration accepts only a unique exact title/alias match, rejects R18/R age ratings, and labels synopsis as series-level research only. See the [official Kitsu API documentation](https://hummingbird-me.github.io/api-docs/) for public anime search and API semantics. The universal report also emits real line breaks, and Wikimedia excerpts are whitespace-normalized correctly. No new dependency, paid key, GPU or paid service is added.


### Bangumi Episode metadata fallback

`/animationepisodes <title>` now tries TVmaze, then Kitsu, then the public Bangumi v0 API. Bangumi is queried only after the existing independent non-Indian country check succeeds. The subject must be a unique exact animation-title/curated-alias match and NSFW results are excluded. The episode endpoint is filtered to main-story episodes (`type=0`) and returns title, episode number, air date, and an optional community description. If no description is present, NEXORA labels it as unavailable instead of generating a plot. This fallback is metadata research, not an episode transcript or verified plot recap. The public API is documented at [Bangumi API](https://bangumi.github.io/api/); the episode list endpoint supports `subject_id`, `type`, and pagination.

### Kitsu Episode Research fallback

`/animationepisodes <Anime/Cartoon/Donghua title>` checks TVmaze first. If TVmaze has no usable result, it can use Kitsu's public episode relationship data only after an independent Anime/Wikidata country check confirms a known non-Indian origin. It returns at most five short episode synopsis excerpts and matches only episode IDs linked to the exact anime record. Missing country verification or missing episode summaries fails closed. These excerpts are research notes, not complete scripts or scene transcripts. See [Kitsu episode resource documentation](https://hummingbird-me.github.io/api-docs/) and the TVmaze source link in the report.


## Daily Auto versus finished MP4 production

The scheduled GitHub Actions workflow `.github/workflows/daily-auto.yml` runs `daily_auto.py`: it selects three distinct platform/category/title research briefs and delivers them to Telegram. It does **not** invoke the Telegram `/dailyrecap all` command, does not upload videos to YouTube/Facebook/TikTok, and does not have access to a full-length movie asset. A successful daily research message is not evidence that an MP4 was rendered.

The Telegram `/dailyrecap all` command separately attempts the existing recap pipeline for today's three picks. It can produce a narration/subtitle draft when sources allow, but a final YouTube/Facebook long-form render requires a creator-owned or otherwise licensed source video long enough to cover the complete 25 minute narration. The renderer creates one 25-minute output and fails closed if the source is too short. TikTok uses one 4–7 minute output. Short Commons clips are not stretched or looped to fake a full-length recap.

To render from your own or licensed full-length media:
1. Select the platform with `/platform youtube`, `/platform facebook`, or `/platform tiktok`.
2. Send `/sourcevideo` and follow the bot's prompts to provide the source video, Burmese narration MP3, and matching SRT.
3. Send `/sourcevideo finish`. YouTube/Facebook return three separate MP4 links; TikTok returns one.
4. Review rights, attribution, narration, subtitle timing, and the rendered files before publishing.

Render Free uses temporary storage; download links expire after 24 hours and can stop working after a restart or deploy. For reliable long-term media storage, configure an appropriate persistent storage/hosting setup. Never provide streaming-service credentials or attempt DRM bypass.


### Automatic three-part output from fully licensed source footage

For YouTube/Facebook, `/recapvideo <exact title>` now attempts a complete automatic render when all gates pass: verified title/country and plot research, narration/SRT within 25 minutes, a strong exact-title Commons video match with an allowed CC0/CC BY/CC BY-SA/Public Domain license, and an HTTPS Render public URL. NEXORA downloads that Commons file server-side, checks that the actual source video covers the entire narration, then renders a 25-minute MP4 with matching narration and SRT. It also sends the source attribution note and short-lived download links.

This automatic path is intentionally narrow. A trailer, short clip, Europeana record, or YouTube CC search result is not treated as a downloadable full movie. Europeana and YouTube CC are fallback discovery leads only; obtain the original file and confirm the uploader/provider's rights before using it. If no full-length reusable source is found, or the source is too short, NEXORA sends the MP3/SRT draft and explains why it did not create an MP4. It never loops short footage or downloads DRM-protected Netflix/Crunchyroll streams. TikTok remains a single 4–7 minute output.


Internet Archive is also queried as a discovery-only fallback when Commons has no exact reusable match. NEXORA requires an exact title, `mediatype=movies`, an explicit CC0/CC BY/CC BY-SA/Public Domain Mark `licenseurl`, and an original video file within the metadata size limit. It does **not** auto-download Internet Archive items: license metadata is uploader supplied and is not a guarantee of copyright ownership. Inspect the item page and obtain rights confirmation before manually supplying any file. See the [Internet Archive Metadata API](https://doc-tools.readthedocs.io/en/ia-test-gsod/md-read.html) and [metadata field guidance](https://internetarchive.readthedocs.io/en/stable/metadata.html).


### Enable the scheduled Render production trigger

The daily GitHub Actions workflow sends its research report first, then calls the authenticated Render endpoint `POST /internal/daily-recap` and polls `GET /internal/daily-recap/status` while the three-platform run is active. The status polling also keeps a sleeping Render Free web service awake during a long background run.

Configure these values without posting secrets in chat:

- Render environment variable: `NEXORA_DAILY_RECAP_TOKEN` — a randomly generated secret of at least 32 characters.
- GitHub Actions secret: `NEXORA_DAILY_RECAP_TOKEN` — the exact same value as the Render variable.
- GitHub Actions variable: `NEXORA_DAILY_RECAP_URL` — the Render service base URL, for example `https://your-service.onrender.com` (no endpoint path).
- GitHub Actions secret: `TELEGRAM_CHAT_ID` — the destination chat ID already used by Daily Auto.
- Existing GitHub Actions secret `TELEGRAM_BOT_TOKEN` remains required for the research report.

If the trigger URL/token/chat ID is missing, the workflow still sends the research report but skips production and emits a warning. The internal trigger uses constant-time token comparison, rejects invalid chat IDs, and prevents a second run while one is active. The GitHub workflow monitors the job for up to 60 minutes; Render restarts/deploys can still interrupt an in-memory background task. Render Free has ephemeral storage, so download finished MP4s promptly.

## Free-tier operation (Gemini Free + Render Free)

- **Quota guard** (`studio/quota.py`): every AI request is counted per Pacific quota-day. The first HTTP 429 pauses that provider until the time it reports (or the next 00:00 Pacific); no request is sent while paused. Jobs become *paused*, keep all saved progress, do not use a retry attempt, and resume automatically at the reset. The dashboard's **AI quota** card shows used/estimated remaining requests, reset countdown, pending requests and extra days needed.
- **Saved progress**: each finished script section is stored immediately (keyed by its content); retries and resumes never regenerate it. Research results are cached for 14 days. Identical concurrent AI requests are sent once. The outro is fixed text and the fact-check is local, so ≈1 request per section.
- **Honest budget**: a 25 min script needs ~10–16 requests, so on Gemini Free (≈20/day) a day's three videos take several days; the pipeline pauses and resumes by itself.
- **Low-memory rendering**: ~5-minute verified segments (`NEXORA_SEGMENT_S`), frame-exact, resumable after a restart, one audio mix, stream-copy mux. Works in 512 MB RAM. Render Free's ~0.1 CPU makes a 25 min render slow (hours); that is a hosting limit, not a failure. QC fully decodes videos ≤10 min and decodes 20 s windows across longer ones (the report says which).
- **Not solved by code**: Render Free's disk is ephemeral and the instance sleeps after 15 min; attach a persistent disk (`DATA_DIR`) to keep projects/progress across restarts.
- **Subtitles**: Burmese yellow, time-synced ASS burned in (bundled Noto Sans Myanmar, OFL). Vertical videos use the reference layout (black bars, picture band, caption box). TikTok ends with a card pointing to the YouTube and Facebook links.
- **Categories**: Anime, Donghua, Cartoon, 3D Animation, International Movies, **Drama, TV Series** (key-less TVmaze + Wikipedia; Wikidata lookup for films without a TMDB key).
- **Tests never use real AI**: CI blanks the keys and the test suite blocks requests to `generativelanguage.googleapis.com` / `api.openai.com`. `python serve_acceptance.py --mock-ai` runs the real pipeline with a labelled mock provider (output is forced to draft).

## Multi-provider AI and optional Kaggle rendering

- **Providers**: Gemini, Groq, Cloudflare Workers AI, OpenRouter, DeepSeek, Cohere (and the legacy OpenAI). Set whichever keys you have as server environment variables; Studio sends each request to the first ready provider in priority order (Settings picks the primary) and falls back on HTTP errors, quota (429/402), auth failures or missing keys. A limited provider is paused until its reported reset and skipped. When **every** configured provider is limited, jobs pause with saved sections and resume automatically. Dashboard → *AI providers & fallback* shows status, usage, 24 h errors and the fallback history. Model names are defaults and editable; none of the non-Gemini providers was called with a live key by the tests (all HTTP is mocked), so verify with the **Test** button in Settings.
- **Kaggle (optional, off by default)**: Kaggle provides no permanent server or guaranteed execution, so Studio uses only its official API/CLI in a *pull* model: upload a **private** dataset (renderer code, scenes, Burmese cues, authorised images — no audio, no secrets), push a **private, internet-disabled** script kernel, poll its status, download the output. Every segment is verified (sha256, length, input signature) before use; failed or partial runs are resubmitted for the **missing segments only**, and after the attempts are used up Render renders the rest itself. Audio mixing and the final MP4 always happen on the control plane. Enable with `NEXORA_RENDER_BACKEND=kaggle`, `KAGGLE_USERNAME` plus either `KAGGLE_KEY` (legacy token) or `KAGGLE_API_TOKEN` (new API token), and `pip install kaggle`. **Not yet run against a live Kaggle account** — the tests use a fake CLI that executes the real kernel script locally.
- **Output**: 720p (1280x720 / 720x1280) at 30 fps; YouTube/Facebook target 25 min (range 20–30), TikTok 4–7 min vertical. Per-scene motion, transitions, animated titles and whoosh SFX are applied automatically.


## Optional free local Burmese TTS engines

The Studio narration engine can optionally use two local models before its existing Edge/gTTS fallbacks:

- `myanmar`: [MyanmarTTS](https://huggingface.co/freococo/MyanmarTTS), Burmese-only, CC0 model weights/output. Install `requirements-local-tts.txt`.
- `nara`: [Nara Mini v1](https://huggingface.co/YeeNyunn/nara-mini-v1), Burmese + English, Apache-2.0. Install `requirements-local-nara.txt`; the full Hugging Face repository is about 2.8 GB and is downloaded lazily on first use. Preserve its LICENSE and NOTICE when redistributing.

These engines are opt-in and are not installed in the default Render Free build. Render Free's 512 MB RAM is not a suitable target for either local inference runtime. Use a host with adequate RAM, persistent model cache storage, and enough disk. Set `NEXORA_TTS_ENGINES=myanmar,nara,edge,gtts,espeak`, then enable the engines individually with `NEXORA_LOCAL_TTS_ENABLED=1` and/or `NEXORA_NARA_TTS_ENABLED=1`. The order is per narration; Studio keeps one engine for the entire narration and measures real audio timings. Nara voice can be selected with `NEXORA_NARA_VOICE=shoon|thazin|ko-banyar|htet-myat`. These settings do not replace OpenAI/Gemini script-generation credentials or repair their quota/service errors.
