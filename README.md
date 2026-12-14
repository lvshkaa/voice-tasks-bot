# Voice tasks bot

Telegram bot for a business owner who gives tasks on the go. The owner sends a voice message, and the bot turns it
into structured tasks (who, what, start date, deadline) and saves them to Google Sheets.

## The problem

The owner of several companies gave tasks by voice, on the go. Tasks got lost and deadlines were forgotten.

## How it works

1. The owner sends a voice message (in Russian), for example:
   *"Erlan, prepare the report by Friday; Asel, start calling clients on Monday"*.
2. **Speech to text:** OpenAI Whisper. The prompt includes the employee names from the sheet, so names are recognised correctly.
   Files Whisper can't take (for example some m4a recordings) are converted with ffmpeg and retried.
3. **Text to tasks:** GPT in JSON mode extracts `employee`, `task`, `start`, `deadline` for every task.
4. **Dates are fixed in code, not trusted to the model:**
   - words like "tomorrow" or "on Friday" get the real date written next to them before the model sees the text;
   - wrong years are corrected;
   - a deadline earlier than the start is moved to the next week or asked again;
   - the model is not allowed to silently put "today" as the start date.
5. The bot shows a preview with buttons: choose the company, save or cancel. If a name, task or date is missing, it asks a follow-up question.
6. Tasks are appended to the company's sheet in Google Sheets.

The bot answers only its owner and ignores everyone else. Audio files are deleted right after transcription.

## Stack

Python · aiogram 3 · OpenAI API (Whisper + GPT, JSON mode) · gspread (Google Sheets) · ffmpeg · systemd on a VPS

## Run

```bash
pip install -r requirements.txt
cp .env.example .env   # bot token, owner id, sheet id, OpenAI key
python bot.py
```

It also needs `creds.json` from a Google service account (not in the repository).
`tasks-bot.service` is the systemd unit used on the server.
