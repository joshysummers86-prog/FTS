# F.T.S. Public Database

Crowd-sourced map of **surveillance hardware** — devices that were flagged as watching people,
not every access point in a city.

## What this is

One person seeing "Police Surveillance Van 2" on their street is an anecdote. Five hundred people
seeing it across a city is a map. That is the point of this repo.

## How to add something — pick whichever is easier

**No token, no setup (recommended)**

1. [Open a sighting issue](../../issues/new?template=submit-sighting.yml)
2. Paste the block the app gives you: **FTS → DATA tab → SHARE A SIGHTING → COPY**
3. Submit. A workflow imports it, replies with the new totals, and closes the issue.

That is it. All you need is the GitHub account you already have.

**From the app, with a token**

The DATA tab can also send sightings directly. That path needs a fine-grained token you create
yourself (Actions: write, Contents: read, on this repo only). It is faster, and it is optional.

## Privacy

- **Opt-in, per submission.** Nothing uploads unless you choose to share it.
- **Coordinates are rounded to ~100 m** before they leave the app.
- **Contributors are hashed.** Issue submissions are keyed to a SHA-256 of the GitHub login, so the
  public data never shows who submitted what.
- **Only flagged devices are accepted** — this is not a wardrive dump.

## Data files

| File | Contents |
|---|---|
| `data/sightings.jsonl` | append-only log, one sighting per line |
| `data/devices.json` | every device, with counts and first/last seen |
| `data/sites.json` | every (device, place) pair, with corroboration |
| `data/stats.json` | honest totals |

## Reading it

No token needed:

```
curl https://raw.githubusercontent.com/joshysummers86-prog/FTS/main/data/stats.json
curl https://raw.githubusercontent.com/joshysummers86-prog/FTS/main/data/sites.json
```

`confirmed: true` on a site means at least 3 **independent contributors** reported it near the same
place. One report is a claim; three is evidence.

## Honest limits

- A public map of where police equipment has been seen is readable by the police too.
- Three colluding accounts can defeat corroboration. It raises the bar; it does not remove the risk.
- An issue submission is attributed to a GitHub account, so one person with several accounts
  counts as several contributors. The app's token path uses a device-held key instead.
- If you are the only contributor in your suburb, 100 m is still quite close to your house.

## Licence

The **data** in `data/` is released under ODbL.
