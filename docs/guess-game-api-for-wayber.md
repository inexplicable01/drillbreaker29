# Guess the Price: connecting wayber.ai/guess to the game backend

The game backend at drillbreaker29.com picks new homes every Monday, watches for each sale and scores the guesses automatically. To join that up, wayber.ai/guess needs two changes:

1. **Load the homes from the API** instead of typing them into the page each week.
2. **Send each guess to the API**, so it's stored with the round and scored when the sale records.

Base URL: `https://www.drillbreaker29.com`

---

## 1. Get the open homes

`GET /api/game/open`

Returns every home currently taking guesses, newest first:

```json
{
  "games": [
    {
      "id": 21,
      "address": "3824 161st Place SE, Bothell, WA 98012",
      "list_price": 1095000,
      "beds": 4.0, "baths": 3.0, "sqft": 2600,
      "pending_date": "2026-11-09",
      "days_pending": 31,
      "listing_history": [ { "date": "...", "event": "...", "price": 1095000, ... } ],
      "photos": ["https://...", "..."],
      "listed_by": { "agent_name": "...", "brokerage": "...", "mls_name": "...", "mls_id": "..." },
      "listing_credit": "Listing courtesy of ...",
      "wayber_guess": 1080000,
      "guess_count": 0,
      "accepting_guesses": true,
      "closes_at": "2026-12-14T23:59:59-08:00",
      "created_at": "2026-12-07T20:06:29Z"
    }
  ]
}
```

- **`id` is the round id.** Use it when submitting a guess. It replaces your own ids like `2026-11-09-edmonds`.
- **`listing_credit` must be shown** on the page wherever the home appears (MLS rule).
- `listing_history` is the price history, newest first. It's what your "The story so far" clues are built from.
- `wayber_guess` is the Wayber model's estimate, the number players try to beat. It may be `null`.
- `closes_at` is the guessing deadline: 11:59 PM Pacific, 7 days after the round starts. Show this date instead of typing one in. A home that sells sooner closes early, so check `accepting_guesses` too.
- A home leaves this list at `closes_at`, or sooner if it sells. After the deadline `status` stays `open` with `accepting_guesses: false` until the sale records. To show a finished round, use `GET /api/game/<id>`. It returns the same fields, plus `final_price`, `sold_date` and `zillow_guess` once the home has sold.

## 2. Submit a guess

`POST /api/game/<id>/guess` with `Content-Type: application/json`

```json
{
  "first_name": "Nicole",
  "email": "nicole@example.com",
  "guess": 615000,
  "intent": "playing",
  "marketing_optin": false,
  "utm_source": "instagram",
  "utm_medium": "social",
  "utm_campaign": "guess-2026-12-07",
  "utm_content": "reel-bothell",
  "country": "US",
  "region": "WA"
}
```

| Field | Required | Notes |
|---|---|---|
| `first_name` (or `name`) | yes | Up to 120 characters |
| `email` | yes | One guess per email per home |
| `guess` | yes | A number, or a string like `"615,000"` or `"$615k"`. Must be between $10,000 and $100,000,000 |
| `intent` | no | `selling`, `buying`, `both` or `playing`. Anything else is ignored |
| `marketing_optin` | no | `true` only if they ticked "send me next week's houses". Defaults to `false` |
| `utm_source`, `utm_medium`, `utm_campaign`, `utm_content` | no | Pass through from the page URL |
| `country`, `region` | no | e.g. from Vercel's geo headers |
| `instagram` | no | Handle, with or without `@` |

**Responses**

| Status | Meaning | Body |
|---|---|---|
| `201` | Saved | `{"ok": true, "guess": 615000, "message": "Your guess of $615,000 is locked in. Good luck!"}` |
| `400` | Bad input | `{"ok": false, "error": "...", "fields": {"email": "...", "guess": "..."}}` (show next to each field) |
| `404` | No such round | `{"ok": false, "error": "Game not found."}` |
| `409` | Already guessed, or guessing closed | `{"ok": false, "error": "..."}` |

**Calling it from the browser or the server.** Both work. Browser calls from `https://www.wayber.ai` and `https://wayber.ai` are allowed. If you keep your own `/guess/api/guess` endpoint, have it forward the body here and pass the response back. That way you can keep any logging you already do.

## What happens after

- New homes appear in `/api/game/open` every Monday. The page can simply show whatever is open, with no weekly edit.
- When a sale records, the round is scored automatically. Winners and results are emailed to Waichak, and every player is emailed the sale price, how close they got and their rank. If a home hasn't sold after 90 days the round ends and its players are told there's no result.
- A copy of the weekly "game package" email (photos, Reel script, listing credit) will come to you too, for the Instagram posts.

Questions: Waichak Luk, waichak.luk@wayber.net
