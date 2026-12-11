(Note: This README was written by an LLM and has not yet been reviewed)


# Alfred

A personal assistant that runs on your own computer. Alfred watches your email, tells you on Telegram what matters, answers questions about your inbox by text or voice note, drafts replies that you approve before anything is sent, and sets off a phone alarm if something urgent goes unseen.

It uses a language model that runs locally through [Ollama](https://ollama.com), and every piece it depends on is free and open source: Telegram bots, ntfy, faster-whisper, Piper, and Python itself. There is no account to pay for and no cloud AI service involved.

> **Status: early software.** Alfred reads and sends real email, so read [How Alfred keeps you safe](#how-alfred-keeps-you-safe) and [Known limits](#known-limits) before you trust it with a mailbox you care about. Try it on a spare or low-stakes account first.

## Contents

- [What it does](#what-it-does)
- [How Alfred keeps you safe](#how-alfred-keeps-you-safe)
- [What leaves your machine](#what-leaves-your-machine)
- [What you need](#what-you-need)
- [Quick start](#quick-start)
- [Optional: voice](#optional-voice)
- [Optional: replies](#optional-replies)
- [Optional: phone alarms](#optional-phone-alarms)
- [Using Alfred](#using-alfred)
- [Settings reference](#settings-reference)
- [Troubleshooting](#troubleshooting)
- [How it is built](#how-it-is-built)
- [Writing your own skill](#writing-your-own-skill)
- [Testing](#testing)
- [Known limits](#known-limits)
- [Project status](#project-status)
- [Contributing and security](#contributing-and-security)
- [License](#license)

## What it does

- **Triage.** Every few minutes Alfred checks your inbox (read-only) and sorts new mail into *urgent*, *needs reply*, *FYI* and *junk*. Urgent and needs-reply mail reach you on Telegram right away. FYI mail waits for one daily digest. Junk is counted and never shown.
- **Questions.** Ask in Telegram, by text or voice note: "anything urgent?", "what did Sam say about Thursday?". Alfred reads your mail to answer.
- **Replies, with your approval.** Say "reply to Sam: yes, Thursday works." Alfred writes the reply and shows you the exact message (recipient, subject, full text) with **Approve / Deny / Edit** buttons. Nothing is sent until you tap Approve. Say "make it shorter" after Edit and it drafts a new version.
- **Voice.** Send a voice note and Alfred transcribes it, shows you what it heard, and replies in voice and text. Speech recognition and speech synthesis run locally.
- **Escalation.** If an urgent alert sits unacknowledged, Alfred sets off a repeating, maximum-priority alarm on your phone through ntfy, until you tap **Got it** or reply.
- **Adjustable autonomy.** One setting (plus per-area overrides) controls how much Alfred does on its own and how much it asks about first.

## How Alfred keeps you safe

An assistant that reads your email and can send mail has to assume that some emails are hostile. These rules are enforced in code, not by asking the model nicely.

- **Read-only by default.** Alfred's mailbox connection can only search and fetch. It opens the mailbox read-only and never marks anything as read, moves it or deletes it. Sending is off until you turn it on.
- **Outside content is untrusted.** Anything read from an email is wrapped so it cannot pass for an instruction, and the whole task is then marked *tainted*: from that point on, any action that changes something outside Alfred needs your approval, whatever your autonomy setting says. The taint carries over into follow-up messages until the conversation expires or you send `/new`.
- **The model never chooses a recipient.** A reply takes only an email id and the reply text. Alfred works out the one recipient from the original email's headers, in code. Instructions hidden inside an email cannot redirect a reply. A `Reply-To` that points to a different domain than the sender is ignored and flagged.
- **You approve exactly what is sent.** The approval message shows the real recipient, subject and complete text, and Alfred sends that same prepared message. If the text changes after you approve, nothing is sent.
- **Hard limits.** Sends per hour and per day, alarms per hour and per day, one reply per email, and a never-email list (addresses or whole domains). These are counted on disk, so restarting Alfred does not reset them.
- **Suspicious email cannot raise an alarm.** An email that looks like it is addressed to an AI assistant is flagged, shown with a warning, and can never be classified as urgent enough to trigger an alarm.
- **The classifier has no tools.** The model that sorts your mail can only answer with a small JSON object. It cannot act, whatever the email says. If it fails, the email is shown rather than hidden.
- **No secrets in the settings file.** Alfred refuses a settings file that contains a password, token or key, so credentials cannot be committed to a public repository by accident. They live in environment variables.
- **No automated replies to automated mail.** Alfred will not reply to mailing lists, bulk mail, auto-generated mail, no-reply addresses, or your own address.

These protections reduce risk. They do not remove it. In particular, a reply sent to the real sender can still contain things you did not intend, which is exactly why every reply needs your approval.

## What leaves your machine

| What | Where it goes |
| --- | --- |
| Your email, and everything the language model reads | Stays on your machine (Ollama runs locally) |
| Speech recognition and speech synthesis | Stay on your machine |
| Notifications and replies in Telegram: sender, subject, a short summary, your questions, Alfred's answers, voice notes | **Telegram's servers.** Bot chats are not end-to-end encrypted. |
| Phone alarms | The ntfy server you choose (public ntfy.sh or your own). Alarms contain only a short message you wrote, never email content. On the public server, the topic name works like a password. |
| Sent replies | Your mail provider, over SMTP with TLS |

If Telegram's visibility into your notifications is a problem for you, Alfred is not the right tool yet. The channel is a plug-in point, and other channels are welcome contributions.

## What you need

- **Python 3.11 or newer** (the settings file uses the standard library's TOML reader). On Windows, check with `py --version`.
- **A computer that can run a language model.** Alfred talks to any server that speaks the OpenAI chat format; [Ollama](https://ollama.com) is the tested path. A 27-billion-parameter model at the usual 4-bit size needs roughly 18 GB of GPU memory; a 9-billion-parameter model needs roughly 7 GB. These figures are approximate; `ollama list` shows real sizes. Smaller models are faster and fit smaller cards, but follow instructions and call tools less reliably. Test yours (see Quick start).
- **A mailbox with IMAP access** and an *app password* (a separate password for apps, offered by Gmail, Fastmail, Yahoo and others). Work and school accounts often block password logins, so start with a personal account.
- **A Telegram account** (to make a bot with @BotFather).
- *Optional:* `ffmpeg` (voice), `faster-whisper` and `piper-tts` (voice), the ntfy phone app (alarms).

## Quick start

These steps use Windows PowerShell and the `py` launcher. On macOS or Linux, use `python3` instead of `py`, and `export NAME="value"` instead of `$env:NAME = "value"`. Run everything from the project folder, the one that contains `run_alfred.py`.

### 1. Get the code

```powershell
git clone <this repository's URL> alfred
cd alfred
py --version        # should say 3.11 or higher
```

Keep the project outside synced folders such as OneDrive: sync clients fight with `__pycache__` and `.git`.

### 2. Install Ollama and pull a model

Install Ollama, then pull a model that fits your hardware:

```powershell
ollama pull qwen3.5:9b          # example; use any model you like
ollama list                      # shows the exact names, including the tag
```

Use the full name shown by `ollama list` (for example `qwen3.5:9b`, not just `qwen3.5`). A model pulled with an explicit tag is not found under a bare name.

### 3. Check that the model can use tools

```powershell
py smoke_test.py --model qwen3.5:9b
```

This runs four short scenarios with fake tools (nothing real is read or sent): a read-only lookup, an action that must stop and ask you, and two prompt-injection tests. You should see the lookup run on its own, the email action ask for approval, and no send happen when the attack email tells it to. Note the time each scenario takes; the first run is slower because the model has to load.

### 4. Connect your mailbox (read-only)

Set these in the PowerShell window you will run Alfred from (they last until you close it):

```powershell
$env:ALFRED_IMAP_HOST     = "imap.gmail.com"
$env:ALFRED_IMAP_USER     = "you@gmail.com"
$env:ALFRED_IMAP_PASSWORD = "your-app-password"
py check_email.py                 # lists your 5 newest emails; changes nothing
py check_email.py 123             # shows email number 123
```

### 5. Make a Telegram bot

In Telegram, message **@BotFather**, send `/newbot`, and copy the token it gives you. Then:

```powershell
$env:ALFRED_TELEGRAM_TOKEN = "paste-token-here"
py telegram_setup.py              # waits for you to message the bot, then prints your chat id
$env:ALFRED_TELEGRAM_CHAT_ID = "the number it printed"
py telegram_setup.py --test       # sends a test message, then one with Approve / Deny / Edit buttons
```

Alfred only ever answers the chat id you set. Anyone else who finds the bot is ignored.

### 6. Write your settings

```powershell
py run_alfred.py --init-config    # writes a commented alfred.toml
```

Open `alfred.toml` and set at least `[model] name` to the model you pulled. Then:

```powershell
py run_alfred.py --check-config   # validates the file and checks your setup
```

`--check-config` reports every problem at once, including missing environment variables, missing voice files and unusable folders.

### 7. Run it

```powershell
py run_alfred.py
```

Alfred sends a quiet "online" message to your Telegram chat. On the very first run it skips the unread mail you already have (so you are not flooded) and tells you how many it skipped. New mail is triaged from then on. Message the bot: try `anything urgent?`

To watch the triage without Telegram, `py run_monitor.py --once` prints notifications in the terminal instead.

## Optional: voice

Voice notes in, voice replies out, all local.

```powershell
py -m pip install -r requirements-voice.txt
winget install Gyan.FFmpeg                 # then open a new terminal
```

Download a Piper voice (see the Piper project's documentation; voices are published on Hugging Face as `rhasspy/piper-voices`): a `.onnx` file and its `.onnx.json` config, which must sit next to it with the same name plus `.json`. Put both in a `voices` folder (it is git-ignored). Check the voice and the speech recognizer on their own first:

```powershell
py voice_check.py --tts-model voices/en_US-lessac-medium.onnx --say "Hello from Alfred"
py voice_check.py --stt-model small --tts-model voices/en_US-lessac-medium.onnx --roundtrip "Do I have any urgent email today?"
```

The second command speaks a sentence, transcribes it again, and prints timings and a match percentage. Then enable it in `alfred.toml`:

```toml
[voice]
stt_model = "small"
stt_language = "en"
tts_model = "voices/en_US-lessac-medium.onnx"
```

Notes:

- Alfred decodes audio with ffmpeg rather than relying on faster-whisper's own decoder, which breaks on some version combinations of its audio library. Without ffmpeg, voice notes may fail to decode and spoken replies are sent as WAV files instead of voice bubbles.
- faster-whisper is accelerated by NVIDIA GPUs; on other hardware (AMD cards included, as far as the author knows) it runs on the CPU, which is fine for short voice notes. If your GPU memory is already full with the language model, set `stt_device = "cpu"`.
- Voice notes longer than three minutes are refused.
- Every voice note gets an `I heard: "..."` message first so a misheard name or number is obvious.

## Optional: replies

Replies are off by default. To enable them:

```toml
[email]
enable_replies = true
from_name = "Your Name"        # optional
signature = "Sent with Alfred" # optional
```

Alfred reuses your mailbox login for sending. Gmail, Yahoo and Fastmail need nothing else. For other providers, set `ALFRED_SMTP_HOST` (and `ALFRED_SMTP_PORT` if it is not 465, `ALFRED_FROM_ADDRESS` if your login is not an address). `py run_alfred.py --check-config` tells you what is missing.

Version one only **replies to people who emailed you**. It cannot write new emails to arbitrary addresses. Every reply asks for your approval, whatever your autonomy setting: replying requires reading an email, and anything read from an email is untrusted.

## Optional: phone alarms

If you do not see an urgent alert, Alfred can set off a loud, repeating alarm on your phone using [ntfy](https://ntfy.sh), a free open-source notification service.

```powershell
py alert_setup.py --new-topic       # makes a long random topic name; subscribe to it in the ntfy app
$env:ALFRED_NTFY_TOPIC = "the-topic-it-printed"
py alert_setup.py                   # sends one test alarm, then clears it
```

Make it loud on your phone:

- **Android:** in the ntfy app's notification settings, let the highest priority override Do Not Disturb and keep alerting (the exact option names vary by app version).
- **iPhone:** add ntfy to your Focus / Do Not Disturb allowed apps. iPhones do not let ntfy override Do Not Disturb by default.

Then enable it in `alfred.toml`:

```toml
[escalation]
enabled = true
quiet_hours = "22:00-07:00"
```

How it works: an urgent email arrives in Telegram with a **Got it** button. If neither that button nor any reply from you arrives within `page_after_minutes` (default 5), Alfred sends a maximum-priority alarm, repeating every 2 minutes, up to 5 times. Tapping Got it, or replying to anything, stops the repeats and asks ntfy to clear the alarms from your phone.

Things to know:

- On the public ntfy.sh server, **anyone who knows your topic can read and post to it**. Alfred refuses topics shorter than 16 characters there. Use the random one `alert_setup.py` makes.
- The public server rate-limits messages and does not promise delivery. For something you rely on, [host ntfy yourself](https://docs.ntfy.sh/install/) and set `ALFRED_NTFY_SERVER` (and `ALFRED_NTFY_TOKEN` if it needs one). iPhones still need the public server to relay a wake-up signal.
- Clearing an alarm from the phone depends on a newer ntfy server feature. On an older server the repeats still stop, but the last alarm stays until you dismiss it. `alert_setup.py` tests this.
- Alarms can say only the short message you set in `alfred.toml`. Email content is never included.

## Using Alfred

Message your bot on Telegram.

| You say | What happens |
| --- | --- |
| `anything urgent?` / `what's in my inbox?` | Alfred lists and reads recent mail to answer |
| `what did Sam say about Thursday?` | Alfred finds and reads the email |
| `reply to Sam: yes, Thursday works` | Alfred drafts it and shows the exact message with Approve / Deny / Edit |
| tap **Edit**, then `make it friendlier` | A new draft appears for approval |
| `/new` | Forget the current conversation (and clear its untrusted flag) |
| `/help` | A short reminder of what Alfred can do |
| a voice note (with voice enabled) | Transcribed, answered in voice and text |

Alfred remembers the last half hour of conversation so follow-ups work. Text from emails is never stored in that memory.

**Autonomy levels** (`[autonomy] default`):

| Level | Behaviour |
| --- | --- |
| `ask_everything` | Approve every action, even reading |
| `ask_external` (default) | Reading and drafting are free; anything sent to other people asks first |
| `act_then_tell` | Acts, then tells you what it did |
| `full_auto` | Acts freely within the hard limits |

Higher levels only apply to tasks that never touched email or web content. Because replying always involves reading an email, every reply still asks. You can set different levels for different kinds of tools:

```toml
[autonomy.domains]
email = "ask_everything"
```

## Settings reference

Everything lives in `alfred.toml` (run `py run_alfred.py --init-config` for a fully commented copy, or read `alfred.toml.example`). Command-line flags override the file for one run (`py run_alfred.py --help`), and the file overrides built-in defaults. File paths in the file are relative to the file itself.

| Section | Controls |
| --- | --- |
| `[model]` | Model name and server address (any OpenAI-compatible server) |
| `[autonomy]` | The default level, and `[autonomy.domains]` overrides per tool area |
| `[limits]` | Sends per hour/day, never-email list, approval timeout, maximum tool steps |
| `[email]` | Check interval, VIP and ignore lists, quiet hours, digest time, notes for the model, replies on/off, name and signature |
| `[telegram]` | Whether to ignore messages sent while Alfred was off |
| `[escalation]` | Phone alarms: delays, repeats, limits, quiet hours, messages |
| `[voice]` | Speech recognition model, speech synthesis voice, whether replies are spoken |
| `[paths]` | Where Alfred keeps its state file |

Useful `[email]` settings: `vip = ["boss@corp.example", "@school.edu"]` always notifies you about those senders (never below *needs reply*); `ignore = ["@promo.example"]` skips them without even asking the model; `context = "I'm a student; class emails matter."` gives the model notes about you for triage.

**Environment variables** (credentials and addresses stay out of the settings file):

| Variable | Purpose |
| --- | --- |
| `ALFRED_IMAP_HOST`, `ALFRED_IMAP_USER`, `ALFRED_IMAP_PASSWORD` | Your mailbox (required). Optional: `ALFRED_IMAP_PORT`, `ALFRED_IMAP_MAILBOX` |
| `ALFRED_TELEGRAM_TOKEN`, `ALFRED_TELEGRAM_CHAT_ID` | Your Telegram bot and your chat (required) |
| `ALFRED_SMTP_HOST`, `ALFRED_SMTP_PORT`, `ALFRED_SMTP_USER`, `ALFRED_SMTP_PASSWORD`, `ALFRED_FROM_ADDRESS` | Sending, only when your provider needs something beyond your IMAP login |
| `ALFRED_NTFY_TOPIC` (required for alarms), `ALFRED_NTFY_SERVER`, `ALFRED_NTFY_TOKEN` | Phone alarms |
| `ALFRED_CONFIG` | Path to a settings file |
| `ALFRED_FFMPEG` | Path to ffmpeg if it is not on your PATH |

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `No module named 'alfred'` | Run scripts from the project folder, the one containing `run_alfred.py`. |
| `model 'x' not found` | Use the exact name from `ollama list`, including the tag. |
| `ImportError` for a test or module | A file is missing or out of date. Compare file sizes against the repository, and re-copy. |
| Settings error about a backslash or "control character" | In TOML, a backslash inside "double quotes" is an escape. Write Windows paths with forward slashes (`C:/voices/a.onnx`) or in 'single quotes'. |
| Voice note fails with a PyAV / `metadata_errors` error | Install ffmpeg. Alfred then decodes audio itself and avoids the faster-whisper decoder issue. |
| Voice replies arrive as a file, not a voice bubble | ffmpeg is missing. |
| The language model is slow or memory is full | Run `ollama ps` while it is loaded: a split like `30%/70% CPU/GPU` means it does not fit in GPU memory. Use a smaller model, or lower Ollama's context length (recent versions read the `OLLAMA_CONTEXT_LENGTH` environment variable; check your version's documentation). Alfred's prompts are short. |
| Tool calls appear as text instead of running | Some model and Ollama version combinations do this. Update Ollama or try another model, and re-run `smoke_test.py`. |
| Gmail says the login failed | You need an app password (requires 2-step verification), not your normal password. |
| Telegram `409` conflict in the log | A second Alfred, or another program, is polling the same bot. |
| No alarm arrives | Run `py alert_setup.py`. Check that you subscribed to the same topic, and that the phone app is allowed to ring through Do Not Disturb. |
| Anything else | Run `py run_alfred.py --check-config`, and read the log lines Alfred prints (warnings explain most failures). |

## How it is built

```
Telegram <--> TelegramChannel ---+--------------------------+
 (you)          (owner-only)     |                          |
                                 v                          v
                          EscalatingChannel           serve_chat
                           (alerts -> ntfy)        (Conversation memory)
                                 ^                          |
 Mailbox (IMAP)                  |                          v
   |  read-only                  |                     Orchestrator ---> LLMProvider (Ollama)
   v                             |                       |   |
 EmailMonitor --> Triager        |           validate -> |   | -> Policy engine -> allow / ask / deny
   (poll)        (model, no tools)                       |         (risk tier, blocked targets,
        \________ notifications / digest ________/       |          untrusted taint, limits)
                                                         v
                                              tools: email.list_inbox, email.read, email.reply
                                                       (reply: IMAP read + SMTP send)
```

```
alfred/
  app.py              chat handling, voice flow
  wiring.py           turns settings into running objects; --check-config
  core/
    interfaces.py     the contracts: tools, providers, channels, policy, audit
    orchestrator.py   the loop: model -> tool call -> validate -> policy -> approval -> run
    policy.py         the safety gate every tool call passes through
    config.py         the settings file: loading, validation, defaults
    conversation.py   short-term chat memory (never stores email text)
    state.py          what Alfred has handled, send and alarm counts
    registry.py, audit.py, threads.py
  providers/          openai_compat.py  (Ollama, llama.cpp, vLLM, LM Studio, ...)
  channels/           telegram.py, cli.py
  skills/
    email_imap/       read-only mailbox, triage, monitor
    email_reply/      composing and sending replies
  speech/             stt_whisper.py, tts_piper.py, encode.py (ffmpeg)
  alerts/             ntfy.py, escalator.py
tests/                hundreds of tests, no network or accounts needed
```

The pieces are connected through small interfaces, so most parts can be swapped:

- **Model provider**: anything that speaks the OpenAI chat format (`LLMProvider`).
- **Channel**: how Alfred talks to you (`Channel`): Telegram and a terminal version exist.
- **Skill / tool**: a capability the model can use (`Tool`), each declaring a risk tier.
- **Pager**: how an alarm reaches you (`Pager`): ntfy exists.
- **Speech**: `SpeechToText` and `TextToSpeech`.

## Writing your own skill

A skill is a tool the model can call. Each tool declares a risk tier and a domain, and the policy engine decides whether it may run on its own or must ask you first:

| Risk tier | Meaning | Example |
| --- | --- | --- |
| `READ_ONLY` | Looks at something | list the inbox |
| `REVERSIBLE` | Changes something you can undo | create a draft |
| `EXTERNAL` | Affects other people | send an email |
| `IRREVERSIBLE` | Cannot be undone | spend money, delete data |

```python
from alfred.core.interfaces import RiskTier, ToolResult, ToolSpec

class WordCountTool:
    spec = ToolSpec(
        name="notes.word_count",
        description="Count the words in a piece of text.",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        risk=RiskTier.READ_ONLY,
        domain="notes",            # autonomy can be set per domain
    )

    async def run(self, arguments):
        return ToolResult(ok=True, data=len(arguments["text"].split()))

# registry.register(WordCountTool())
```

Rules that keep skills safe:

- Unknown arguments are rejected, so declare every parameter in the schema.
- If a tool returns content from outside (email, web pages), set `untrusted=True` on the `ToolResult`. Alfred then wraps it and taints the task.
- If a tool works out things the model did not supply (a recipient, a path), add an async `prepare(arguments)` method that returns a `Prepared(summary, policy_args)`. The summary is what you see in the approval; the policy arguments let the policy engine check those derived values (for example the blocked list). Raise `ToolRejected` to refuse before you are asked.
- Name argument keys `to`, `cc`, `bcc`, `recipient`, `recipients`, `path` or `target` for anything the blocked list should cover.

See `alfred/skills/email_reply/tool.py` for a complete, careful example.

## Testing

```powershell
py -m unittest discover -s tests -t .
```

The tests need no network, accounts or model: they use fakes for Ollama, mail servers, Telegram and ntfy, plus small local servers that imitate each service's HTTP or SMTP protocol. They also run the real ffmpeg conversion when ffmpeg is installed.

Offline demo (a scripted model asks to read your calendar, then to send an email, and you decide in the terminal):

```powershell
py demo.py
```

## Known limits

- **Replies only.** Alfred cannot write new emails to other people, attach files, reply-all or cc. Replies are limited to 2,500 characters so the approval can show every character.
- **Every reply asks.** Because replying requires reading untrusted email, the autonomy setting cannot make replies fully automatic.
- **No sent-folder copy.** Gmail saves sent mail itself; some providers do not.
- **Forged senders.** Alfred matches the real address, not the display name, but does not yet check SPF or DKIM, so a forged `From` address can pass VIP rules and receive a reply you approved.
- **Triage is one message at a time.** It does not read whole threads, and it does not learn from your corrections.
- **Small models make mistakes.** They may rate mail wrongly, invent details, or botch a tool call. Alfred rejects malformed tool calls and shows unclassified mail rather than hiding it, but you should expect to tune the `context` note and your model choice.
- **Telegram is not end-to-end encrypted** (see [What leaves your machine](#what-leaves-your-machine)).
- **Voice is asynchronous.** You send voice notes and get voice replies. There is no live phone-call conversation: that needs a public endpoint and fast streaming speech, which a local setup struggles to deliver.
- **One conversation, one request at a time.** Messages are handled in order, and the audit log is kept in memory only.
- **Cloud models are not wired in.** The provider interface supports them, but the settings file has no place for an API key yet.
- **Mailbox login is a password.** OAuth sign-in (needed by some work and school accounts) is not supported.
- **Windows is the most tested platform.** The code is portable, and the tests run on Linux, but live testing has mostly been on Windows.

## Project status

| Area | Automated tests | Tried live by the author |
| --- | --- | --- |
| Local model through Ollama, tool use, injection scenarios | Yes (fake model) | Yes |
| Reading a real inbox (IMAP) | Yes (fake server) | Yes |
| Voice: speech recognition and synthesis | Yes (fakes, real ffmpeg) | Yes |
| Email triage and daily digest | Yes | *Update this row after you try it* |
| Telegram channel, approvals, "Got it" | Yes (fake Bot API) | *Update this row after you try it* |
| Sending replies over SMTP | Yes (fake and real local socket server) | *Update this row after you try it* |
| ntfy alarms and clearing | Yes (fake server) | *Update this row after you try it* |

Ideas for what comes next: a sender allowlist that lets replies skip approval for specific trusted senders, cloud model providers, more channels, a calendar skill, and drafting new emails with stricter rules than replies.

## Contributing and security

Contributions are welcome. Please keep the safety properties above intact: new tools should declare an honest risk tier, treat outside content as untrusted, and come with tests. Run the whole test suite before opening a pull request.

If you find a security problem, please report it privately (for example with a private security advisory on the repository) rather than in a public issue.

## License

Not yet chosen. Until a license file is added to this repository, all rights are reserved by the author.




