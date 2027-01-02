# Restore Drill

Every night, Restore Drill restores the newest backup of a notes app on a wiped computer with no internet, checks that the notes really came back, and says how much would be lost.

**The page:** https://drill-agent-canvb.sprites.app

## What happens each night

1. At 02:00 UTC the notes app's own backup job ([Memos](https://github.com/usememos/memos) 26.11.3 on Postgres 17) dumps the database, packs the photos, and sends both to Box, with a manifest last.
2. At 05:00 UTC a second computer downloads the newest backup, wipes a third computer, proves that the wipe happened and that the third computer has no internet, and restores the backup there.
3. Code checks that every table has as many rows as when the backup was made, compares every photo file byte for byte, opens the app on the restored copy and checks that it lists every note it should, by our own count in the restored database, and decides the verdict: Recoverable, Restores but looks wrong, Broken, No backup arrived, or Not tested. It doesn't compare every table's contents; the check for Restores but looks wrong compares the data with the last good backup for signs such as blank note text or a large drop. If the owner made such a change on purpose, they can press "This is expected" on the private page, and later backups are compared with that backup. An AI model hosted by NVIDIA only explains a bad night in plain words.
4. If the newest backup is bad, older ones are tried until one works. The page says how many hours of notes would be lost, and the owner can press Restore to put that backup back into the live app. The restored copy is checked before it replaces the live one.
5. If the 05:00 drill didn't run or ended as Not tested, a second try runs at 06:07 UTC.

## Nights nobody started

| Night (UTC) | Backup | Verdict | Getting the data back | Whole drill |
|---|---|---|---|---|
| 1 January 2027, 05:00 | 02:00 UTC | Recoverable | 2.1 s | 13 s |
| 2 January 2027, 05:00 | 02:00 UTC | Recoverable | 2.2 s | 19 s |

## What we tried by hand

Drills started by hand on real backups, 1 and 2 January 2027 (UTC). Without a date, it is 1 January:

| Started | Verdict | Planted? |
|---|---|---|
| 06:52:28 | Broken; the backup of 06:51:53 works. 21 s in all | Yes: dump cut to 80% |
| 11:37:27 | Restores, but looks wrong; the one from 11:20 stays the good one | Yes: we deleted all notes in the live app, then the normal backup job ran. The page doesn't label this drill as planted, because the backup itself wasn't tampered with |
| 12:05:15 | Broken; the backup of 11:44 works | Yes: dump cut off |
| 13:11:40 | Restores, but looks wrong: "Note text: 0% blank before, 92% now." | Yes: note text blanked in a copy |
| 18:25:11 | Restores, but looks wrong, the same way. Pressing "This is expected" was refused: "We broke this backup on purpose, so it can't be accepted." | Yes: note text blanked in a copy |
| 2 January, 06:19:00 | Restores, but looks wrong: "Notes and comments: 240 in the last good backup, 390 now." Then accepted with "This is expected" | No: we really added 150 sample notes to the live app |
| 2 January, 06:23:12 | Recoverable, 390 of 390 notes, compared with the accepted backup | No |

- The app holds 390 notes and 20 photos: a dump of 43,040 bytes and photos of 5,025 bytes. Until 2 January it held 240 notes. The notes are sample notes written by `ops/demo.py seed`.
- A whole drill takes 10 to 17 seconds when the newest backup is good, about 5 of them for the wipe.
- On 1 January 2027 at 16:51:56 UTC a drill opened the app itself on the offline computer for the first time. It showed 240 of 240 notes. Getting the data back took 1.9 s, starting the app included.
- Without touching Box, we also rehearsed: no backup arrived, Box down, a test computer with open internet, and a wipe that didn't happen. Each gave the right words.
- The owner pressed Restore on the live app twice: once after we deleted every note and photo on purpose, once after we deleted the whole database on purpose. Both times 240 of 240 notes and 20 of 20 photo files came back identical, in 6.8 s and 6.7 s, with the app down for 4.1 s of it. A note written after the backup was gone, as the page had said. A backup file with a wrong hash, sent on purpose, was refused, and the live app wasn't touched.
- One drill used 20.5 CPU seconds and 0.008 GiB-hours, about $0.0004 at Fly's list prices, not counting storage and the backup job.

## What was planted

The table above has one drill for each bad backup we made. The 150 notes added on 2 January were a real change, not a planted fault. The backup in the 12:05:15 drill was drilled four times in all (at 12:05, 12:06, 12:07 and 12:07) to test the AI explanation with and without the model. The rehearsals and the two deletions before the Restore tests were also on purpose; they are in the list under the table. The page shows "Planted by us" for a drill on a backup we damaged. The 11:37 drill is the exception: the backup was a normal one, made after we emptied the live app, so the page shows no label for it.

## What isn't proven

- Nobody has opened a photo in the restored app on the test computer. Only the photo files are compared, byte for byte.
- The number of notes the app shows is compared with the same restored copy, not with the live app.
- There have been two unattended nights so far.
- The drill tests the backups, not the live app. From 1 January, 18:25 UTC, to 2 January, 06:17 UTC, the notes app was offline because its services had disappeared from its computer, and the drill that night rightly said Recoverable without noticing. We don't know why they disappeared.
- It is one small app with sample data, so nothing is known about large databases.
- A loss of a few percent a night is caught against the highest count since the owner last accepted a change, but only the tests have tried it so far.
- Whoever owns the Box account can still delete backups there.
- The model's text can be wrong in ways that our number and word checks don't catch.

## What we learned

- A cut-off dump passes `pg_restore --list`.
- A connection test says the offline computer is online, because the connection is accepted and then cut.
- The first answer after a wipe can come from the old machine, so we ask for a new process ID and a missing marker.
- A service command's exit code says nothing, so we look at the process.
- A stopped service still answers for a moment.
- Memos's sign-in clashes with Fly's, because both use the `Authorization` header.
- zstd dumps hid 23 of 60 single-bit faults; gzip found all 60.

## Why it needs Sprites

- A whole machine goes back to a clean state in about 5 seconds.
- A network rule cuts it off from the internet, while the agent can still reach it privately.
- Box and the model are reached through Fly's connections, so no key for Box or the model is on any machine.
- The machines sleep between drills, and a schedule wakes them.

## Credits

- [Memos](https://github.com/usememos/memos), the notes app we back up.

## Running the tests

You need Python 3.11 or later, Postgres 17, Memos 26.11.3 at `.tools/memos`, and Chrome or Chromium. Then:

```
tests/run.sh
```

It starts a throwaway Postgres for each test module and removes it afterwards. It finds Postgres in the usual Homebrew and Debian places, or in `RD_TEST_PG_BIN`, and Chrome in the usual Mac and Linux places, or in `RD_TEST_CHROME`. A full run starts with [ruff](https://docs.astral.sh/ruff/), through `uvx`, so it also needs [uv](https://docs.astral.sh/uv/). All 962 tests take about 3 minutes. To run some: `tests/run.sh tests.test_web`.

## Licence

MIT. See [LICENSE](LICENSE).
