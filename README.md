# Hotel Bot

This single-file Python bot runs the pretend hotel through its HTTP API. It uses Python 3.9+ and `requests`.

## Run

Install the dependency with `pip install -r requirements.txt`. Set `HOTEL_KEY` in your environment or in a local `.env` file, then start a practice day and run:

```text
python hotel_bot.py
```

The bot writes run logs to `logs/` and appends notices to `notices.txt`. Existing manual commands are also available:

```text
python hotel_bot.py rooms
python hotel_bot.py assign <booking_id> <room>
python hotel_bot.py clean <room>
python hotel_bot.py repair <room>
python hotel_bot.py call GET /status
```

## Decisions

- **Rooms:** A guest gets a room large enough for their booking. Step-free guests are only assigned to floor 1. Floor requests and quiet/noise preferences are strongly preferred; comments and pre-arrival messages also inform the choice. Clean rooms win, while a dirty room is considered only when it can be cleaned before arrival. The bot reconciles assignments when booking details change.
- **Cleaning:** Two cleaners can work at once, and occupied rooms are never cleaned. Hold/notice rooms come first, then rooms for waiting or soon-arriving guests, rooms dirty for over three hours, and other rooms.
- **Messages and repairs:** Messages are classified into the allowed topics. Safety and refund requests are escalated; replies describe the reported issue and do not promise refunds. Repairs are queued only for broken or unsafe issues, with safety first.
- **Notices:** Notices are recorded and converted to a validated plan for room holds, blocks, cleaning, repairs, or reservations. Hold rooms are evacuated immediately, cleaned, and kept unavailable until their deadline. If `ANTHROPIC_API_KEY` is set, the bot first asks Anthropic to read the notice; otherwise, or if that fails, it uses the built-in regex parser. `ANTHROPIC_MODEL` is optional and defaults to `claude-sonnet-5-5`.

## Test notices offline

This command parses a notice with fake hotel time and rooms; it does not call the hotel API:

```text
python hotel_bot.py notice "Rooms 205 and 405 must be empty and clean at 17:16 and stay that way for one hour."
```

If `ANTHROPIC_API_KEY` is set, the command uses the optional notice reader; otherwise it uses the regex fallback. Eight sample notices and expected plans are listed in the `NOTICE_TESTS` comment in `hotel_bot.py`.
