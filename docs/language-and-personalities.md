# Reply language, the five characters, and the model

## Reply language (switchable in the panel, remembered)
| Setting | The bot writes | Notes |
|---|---|---|
| `english` | English | the default in the code |
| `hinglish` | Hindi in English letters mixed with English, the way Indian chats talk | never Devanagari |
| `hindi` | everyday Hindi in Devanagari | names may stay in English letters |
| `auto` | in the language each viewer wrote in (English gets English, Hinglish gets Hinglish, Devanagari gets Devanagari; nothing to answer to = Hinglish) | any other language falls back to simple English |

`STEALTHBOT_REPLY_LANGUAGE` is only the starting value: the admin page's "Reply language" menu (or `POST /api/language`) changes it for
the very next reply and the choice is saved and wins over `.env` after a restart. Code-owned rules in `prompt_manager.py`, so an edited
personality prompt can never drop them. The prepared messages used when the AI is down exist in English and Hinglish (Hindi and auto use
the Hinglish ones).

**Safety in every language.** The abuse word lists now cover English, Hinglish and Devanagari Hindi, both ways (a viewer message with
such a word is ignored and never reaches the model; the bot may never say one). Because the lists cannot cover every language, a reply
may only contain **Latin and Devanagari letters**: a reply with Bengali, Arabic, Chinese or Cyrillic letters is not sent (one real test
reply came out half Bengali), and Devanagari is only sent when the setting is `hindi` or `auto`. The bot retries once, then falls back to
a prepared message. Tested with deliberate-break checks.

## The five characters: one at a time, per message, with conversation memory
ChatBuddy, HypeBot, RoastBot, QuizBot and StreamBuddy are five **prompts on one shared model**, never all at once and never several
for one message. For every message the bot:
1. works out what kind of message it is (greeting, question, joke, gameplay suggestion, general chat);
2. takes the enabled characters that handle that kind (greeting and question: only ChatBuddy; joke: ChatBuddy, HypeBot, RoastBot;
   gameplay suggestion: HypeBot, RoastBot; general chat: ChatBuddy, StreamBuddy), drops those still on their cooldown, and picks one by
   weight (frequency). A greeting or question is always answered, even if the only fitting character spoke recently;
3. **keeps the conversation in one voice (new):** a viewer the bot answered within the last 2 minutes
   (`STEALTHBOT_CONVERSATION_STICKY_S`) keeps getting the same character if it handles the new message too, so a chat with the bot does not
   flip between characters; and **the streamer's own words (voice or typed) always go to ChatBuddy**
   (`STEALTHBOT_CONVERSATION_PERSONALITY`), unless it is switched off.
Unprompted messages (the proactive scheduler) use QuizBot (a question about the show, every 25 minutes at most), StreamBuddy (when chat is
quiet) and HypeBot (hype). The panel shows who wrote each reply and lists the characters; their prompts stay on this PC.

## The model: gemma3:4b
Compared on this PC with the bot's real prompts (9 messages: Hinglish, Devanagari, English, match-the-viewer; both models fully on the
RTX 3050; output guard on):

| | qwen3:4b-instruct-2507 (before) | gemma3:4b (now) |
|---|---|---|
| speed | 48.9 tokens/s, 1.5 s per reply | 52.5 tokens/s, 1.0 s per reply |
| Hinglish | passable, sometimes nonsense ("koi saal chahiye?") | natural and short |
| Hindi (Devanagari) | broken words ("अरजुन बhai … बेस्ट डेट लाइव में") | clean ("अरे अर्जुन, स्वागत है!") |
| habits | invents mash-ups of headline words | starts everything with "Arre", sometimes slips into another script (now blocked by the guard) |
| download | 2.3 GB | 3.1 GB (2.3 GB model + 0.8 GB vision part the bot does not use) |

Why Gemma: on a published Hindi instruction-following benchmark Gemma-3-4B scored 75.1 against 66.4 for Qwen3-4B (IndicIFEval, arXiv
2602.22125), which matches what was seen here. Qwen3.5 was not chosen because its small models think at length before answering unless
told not to. qwen3:4b-instruct stays installed as the backup model.

## Sounding like a viewer, and not repeating itself
A live chat of about 190 replies read like a presenter: nearly every line began "Arre yaar, dekho!" or "Bhai,", said the streamer's full handle, ended "what do you think?" or "Let's discuss!", praised in stock phrases ("great question", "seriously amazing"), kept returning to the same character and the same news item (the soundtrack's Billboard rank four times in eight minutes), once printed the "(voice)" label as if it were a name, and once repeated a headline about a sex scene. What changed (all tested in `tests/test_casual_chat.py`, each rule break-checked):
* **The prompt** (`ai/prompt_manager.py`) asks for a regular viewer's register: casual, one or two short sentences (now **6 to 26 words**, was 10 to 35), one specific detail instead of general praise, a question in at most one message out of three, no greeting/filler opener ("Hey", "Wow", "Arre", "Bhai"), the streamer's name rarely, never say where something came from ("Mastodon says"). The Hinglish rule no longer contains sample sentences: the model copied them word for word. The model also sees its **last six messages** and **the words it has been opening with**, and the personality prompts (`personalities/prompts/*.md`) lost "cheerful", "encouraging" and "inclusive".
* **The guard** (`chat/output_guard.py`) enforces it, because a small model ignores prompts now and then: sentences made of stock phrases are cut out (a message of only those is asked for again); an opening filler is dropped when either of the last two messages began with one; a closing question is dropped when the last two messages also ended with one; the streamer's name is dropped when it was in the last three; "(voice)" never appears. A message GUY starts itself (not a reply to a viewer) is also refused if it opens with the same word as one of its last two messages or talks about the same things as one of the last eight, and is then written again with a hint saying exactly what was wrong.
* **One angle, no background soup** (`chat/angles.py`, `chat/context.py`): an unprompted message gets only who/what/when, the recent chat and its ONE angle, not the About note, headlines, posts and notes all at once (mixing them is what made every message mention Lucia and the same headline). Each kind of angle has a cool-down (a scene 10 min, news and posts 1 h) and a candidate that shares most of its content words with a recent one of the same kind is skipped, so the same news in other words does not come back. Nothing fresh to say means saying nothing.
* **What is never said** (`chat/sensitive.py`): sex, self-harm, abuse and real-world atrocity. A headline or post about them is never offered as an angle or shown in the context, and a reply about them is refused.
Change `STEALTHBOT_REPLY_MAX_WORDS` / the prompt text to taste; the persona prompts can still be edited in the dashboard.
